"""Tests for the grading page of course teams."""
import json
from unittest import mock

import ddt
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TestCase
from django.urls import reverse
from edx_sga.utils import get_file_storage_path
from opaque_keys.edx.keys import CourseKey, UsageKey
from submissions import api as submissions_api
from submissions.models import ScoreAnnotation

from common.djangoapps.student.models import AnonymousUserId
from common.djangoapps.student.roles import CourseInstructorRole, CourseStaffRole
from common.djangoapps.student.tests.factories import UserFactory
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.ektu_audit import grading as reader

PASSWORD = "Password1234"
COURSE = "course-v1:EKTU+SGA101+2026"
TASK = "block-v1:EKTU+SGA101+2026+type@edx_sga+block@task1"
OTHER_COURSE = "course-v1:EKTU+SGA202+2026"
OTHER_TASK = "block-v1:EKTU+SGA202+2026+type@edx_sga+block@task2"
BLOCK = reader.Block(exists=True, name="Essay 1", path=["Topic 1", "1.5. Task"], points=100)


@ddt.ddt
class GradingPageTest(TestCase):

    def setUp(self):
        super().setUp()
        for target, value in (
            ("lms.djangoapps.ektu_audit.grading.blocks", lambda keys: {key: BLOCK for key in keys}),
            ("lms.djangoapps.ektu_audit.grading.read_block", lambda store, key: BLOCK),
            # The LMS would recalculate grades of a course this test does not have.
            ("submissions.api.score_set", mock.Mock()),
        ):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.admin = self.teacher("course_admin", "instructor")
        self.assistant = self.teacher("assistant", "staff")
        self.stranger = self.teacher("stranger", "instructor", course=OTHER_COURSE)

    def teacher(self, username, role, course=COURSE):
        user = UserFactory(username=username)
        {"instructor": CourseInstructorRole, "staff": CourseStaffRole}[role](CourseKey.from_string(course)).add_users(user)
        return user

    def submit(self, username, filename="work.pdf", item=TASK, course=COURSE, finalized=True, content=b"%PDF-1.4"):
        user = UserFactory(username=username)
        anonymous_id = f"anon-{username}"
        AnonymousUserId.objects.create(user=user, anonymous_user_id=anonymous_id, course_id=CourseKey.from_string(course))
        sha1 = f"{abs(hash(username)):040x}"[:40]
        path = get_file_storage_path(UsageKey.from_string(item), sha1, filename)
        default_storage.save(path, ContentFile(content))
        self.addCleanup(default_storage.delete, path)
        submission = submissions_api.create_submission(
            {"student_id": anonymous_id, "course_id": course, "item_id": item, "item_type": "sga"},
            {"sha1": sha1, "filename": filename, "mimetype": "text/html", "finalized": finalized},
        )
        return user, submission

    def login(self, user):
        self.client.login(username=user.username, password=PASSWORD)

    def page(self, user, query=""):
        self.login(user)
        return self.client.get(reverse("ektu_grading:queue") + query)

    def post(self, user, submission, grade, comment="", version="not_graded:"):
        if user:
            self.login(user)
        return self.client.post(
            reverse("ektu_grading:grade", args=[submission["uuid"]]),
            {"grade": grade, "comment": comment, "version": version},
        )

    def score(self, submission):
        score = submissions_api.get_latest_score_for_submission(submission["uuid"])
        return score and score["points_earned"]

    def state(self, user):
        return json.loads(StudentModule.objects.get(student=user, module_state_key=UsageKey.from_string(TASK)).state)

    def test_learners_have_no_page_and_no_menu_item(self):
        learner, _submission = self.submit("learner")
        assert self.page(learner).status_code == 403
        assert self.client.get(reverse("ektu_grading:menu")).json() == {"teacher": False}
        self.client.logout()
        assert self.client.get(reverse("ektu_grading:menu")).json() == {"teacher": False}

    def test_teachers_see_the_work_of_their_own_courses(self):
        self.submit("mine", "mine.pdf")
        self.submit("theirs", "theirs.pdf", item=OTHER_TASK, course=OTHER_COURSE)
        self.submit("draft", "draft.pdf", finalized=False)
        page = self.page(self.assistant).content.decode()
        assert "mine.pdf" in page
        assert "theirs.pdf" not in page and "draft.pdf" not in page
        assert self.client.get(reverse("ektu_grading:menu")).json() == {"teacher": True}
        everything = self.page(UserFactory(username="platform", is_staff=True)).content.decode()
        assert "mine.pdf" in everything and "theirs.pdf" in everything

    def test_names_cannot_break_out_of_the_page(self):
        self.submit("evil", "</script><script>alert(1)</script>.pdf")
        assert "<script>alert(1)" not in self.page(self.admin).content.decode()

    def test_a_course_admin_grade_counts_at_once(self):
        learner, submission = self.submit("learner")
        answer = self.post(self.admin, submission, "85", "Good work")
        assert answer.status_code == 200
        assert answer.json() == {
            "state": "graded", "state_label": "graded: 85 of 100", "score": 85, "comment": "Good work", "version": "graded:85",
        }
        assert self.score(submission) == 85
        assert self.state(learner) == {"comment": "Good work"}
        assert ScoreAnnotation.objects.get().creator == str(self.admin.id)
        assert "work.pdf" not in self.page(self.admin).content.decode()

    def test_a_staff_grade_waits_for_an_admin(self):
        learner, submission = self.submit("learner")
        answer = self.post(self.assistant, submission, "70", "Fine")
        assert answer.json()["state"] == "needs_approval"
        assert self.score(submission) is None
        assert self.state(learner) == {"staff_score": 70, "comment": "Fine"}
        assert "Fine" in self.page(self.admin).content.decode()
        assert self.post(self.admin, submission, "70", "Fine", version="needs_approval:70").json()["state"] == "graded"
        assert self.score(submission) == 70
        # Once an admin has confirmed the grade, course staff cannot change it, as in the block.
        assert self.post(self.assistant, submission, "10", version="graded:70").status_code == 403
        assert self.score(submission) == 70

    def test_an_admin_can_correct_a_grade(self):
        _learner, submission = self.submit("learner")
        self.post(self.admin, submission, "8")
        assert self.post(self.admin, submission, "80", version="graded:8").status_code == 200
        assert self.score(submission) == 80

    def test_a_grade_given_by_somebody_else_is_not_overwritten(self):
        _learner, submission = self.submit("learner")
        self.post(self.admin, submission, "85")
        answer = self.post(self.teacher("second_admin", "instructor"), submission, "20")
        assert answer.status_code == 409 and "85" in answer.json()["error"]
        assert self.score(submission) == 85

    @ddt.data("", "abc", "-1", "101", "85.5", "٨٥")
    def test_wrong_grades_are_refused(self, grade):
        _learner, submission = self.submit("learner")
        answer = self.post(self.admin, submission, grade)
        assert answer.status_code == 400 and "0 to 100" in answer.json()["error"]
        assert self.score(submission) is None

    @ddt.data("0", "100")
    def test_the_ends_of_the_scale_are_grades(self, grade):
        _learner, submission = self.submit("learner")
        assert self.post(self.admin, submission, grade).status_code == 200
        assert self.score(submission) == int(grade)

    def test_other_courses_are_out_of_reach(self):
        learner, submission = self.submit("learner")
        file_url = reverse("ektu_grading:file", args=[submission["uuid"]])
        for user in (self.stranger, learner):
            assert self.post(user, submission, "100").status_code == 404
            assert self.client.get(file_url).status_code == 404
        self.client.logout()
        assert self.post(None, submission, "100").status_code == 401
        assert self.client.get(file_url).status_code == 302
        assert self.score(submission) is None

    def test_a_pdf_can_be_shown_and_downloaded(self):
        _learner, submission = self.submit("learner", "Отчёт.pdf")
        self.login(self.assistant)
        url = reverse("ektu_grading:file", args=[submission["uuid"]])
        shown, saved = self.client.get(url + "?view=1"), self.client.get(url)
        assert b"".join(shown.streaming_content) == b"%PDF-1.4"
        assert shown["Content-Type"] == "application/pdf" and shown["Content-Disposition"].startswith("inline")
        assert shown["X-Frame-Options"] == "SAMEORIGIN" and shown["X-Content-Type-Options"] == "nosniff"
        assert saved["Content-Disposition"].startswith("attachment")

    @ddt.data("page.html", "drawing.svg", "essay.docx")
    def test_other_files_are_only_downloaded(self, filename):
        _learner, submission = self.submit("learner", filename, content=b"<script>alert(1)</script>")
        self.login(self.admin)
        answer = self.client.get(reverse("ektu_grading:file", args=[submission["uuid"]]) + "?view=1")
        assert answer["Content-Disposition"].startswith("attachment")

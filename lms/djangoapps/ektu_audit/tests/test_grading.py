"""Tests for the "awaiting grading" tab of the staff log."""
import json
from datetime import datetime, timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone
from opaque_keys.edx.keys import CourseKey, UsageKey
from submissions import api as submissions_api
from submissions.models import Score, Submission

from common.djangoapps.student.models import AnonymousUserId, CourseAccessRole
from common.djangoapps.student.tests.factories import UserFactory
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.ektu_audit import grading, views
from openedx.core.djangoapps.content.course_overviews.tests.factories import CourseOverviewFactory

PASSWORD = "Password1234"
COURSE = "course-v1:EKTU+SGA101+2026"
TASK = "block-v1:EKTU+SGA101+2026+type@edx_sga+block@task1"
GONE = "block-v1:EKTU+SGA101+2026+type@edx_sga+block@gone"
NEXT_COURSE = "course-v1:EKTU+SGA101+2027"
NEXT_TASK = "block-v1:EKTU+SGA101+2027+type@edx_sga+block@task1"


def grade(submission, points=80):
    # Straight into the model, as set_score does, without the signal that makes the LMS
    # recalculate grades for a course this test does not have.
    found = Submission.objects.get(uuid=submission["uuid"])
    Score.objects.create(student_item=found.student_item, submission=found, points_earned=points, points_possible=100)


def reset(submission):
    Score.create_reset_score(Submission.objects.get(uuid=submission["uuid"]).student_item)


def fake_blocks(keys):
    known = {
        TASK: grading.Block(exists=True, name="Essay 1", path=["Topic 1", "1.5. Task", "Task page"], points=100),
        GONE: grading.Block(exists=False, name="", path=[], points=None),
        NEXT_TASK: grading.Block(exists=True, name="Essay 1", path=["Topic 1"], points=100),
    }
    return {key: known[key] for key in keys}


@mock.patch("lms.djangoapps.ektu_audit.grading.blocks", side_effect=fake_blocks)
class GradingTabTest(TestCase):

    def setUp(self):
        super().setUp()
        self.course_key = CourseKey.from_string(COURSE)
        self.teacher = UserFactory(username="teacher", profile__name="Teacher Name")
        CourseAccessRole.objects.create(user=self.teacher, course_id=self.course_key, role="instructor")

    def submit(self, username, filename, item=TASK, course=COURSE, finalized=True, days_ago=0):
        user = UserFactory(username=username)
        anonymous_id = f"anon-{username}"
        AnonymousUserId.objects.create(
            user=user, anonymous_user_id=anonymous_id, course_id=CourseKey.from_string(course))
        submission = submissions_api.create_submission(
            {"student_id": anonymous_id, "course_id": course, "item_id": item, "item_type": "sga"},
            {"sha1": "0" * 40, "filename": filename, "mimetype": "application/pdf", "finalized": finalized},
        )
        if days_ago:
            Submission.objects.filter(uuid=submission["uuid"]).update(
                submitted_at=timezone.now() - timedelta(days=days_ago))
        return user, submission

    def get(self, url, user=None):
        user = user or UserFactory(is_staff=True)
        self.client.login(username=user.username, password=PASSWORD)
        return self.client.get(url)

    def test_learners_are_refused(self, _blocks):
        learner, _submission = self.submit("learner", "work.pdf")
        assert self.get("/course-log/grading/", learner).status_code == 403

    def test_lists_only_work_that_waits_for_a_grade(self, _blocks):
        self.submit("waiting", "waiting.pdf")
        _user, graded = self.submit("graded", "graded.pdf")
        grade(graded)
        self.submit("draft", "draft.pdf", finalized=False)
        page = self.get("/course-log/grading/").content.decode()
        assert "waiting.pdf" in page
        assert "graded.pdf" not in page
        assert "draft.pdf" not in page
        assert "Essay 1" in page and "Topic 1 › 1.5. Task › Task page" in page
        assert f"/courses/{COURSE}/jump_to/{TASK}" in page
        assert "Teacher Name" in page

    def test_a_removed_grade_puts_the_work_back(self, _blocks):
        _user, submission = self.submit("again", "again.pdf")
        grade(submission)
        reset(submission)
        assert "again.pdf" in self.get("/course-log/grading/").content.decode()

    def test_staff_grade_awaiting_approval(self, _blocks):
        user, _submission = self.submit("assisted", "assisted.pdf")
        StudentModule.objects.create(
            student=user, course_id=self.course_key, module_state_key=UsageKey.from_string(TASK),
            module_type="edx_sga", state=json.dumps({"staff_score": 70}),
        )
        page = self.get("/course-log/grading/?state=needs_approval").content.decode()
        assert "assisted.pdf" in page and "grade 70 of 100, a course admin has to approve it" in page

    def test_deleted_assignments_are_counted_not_listed(self, _blocks):
        self.submit("orphan", "orphan.pdf", item=GONE)
        page = self.get("/course-log/grading/").content.decode()
        assert "orphan.pdf" not in page
        assert "Not shown: 1 in assignments deleted from their courses." in page

    def test_filters(self, _blocks):
        self.submit("fresh", "fresh.pdf")
        self.submit("stale", "stale.pdf", days_ago=10)
        page = self.get("/course-log/grading/?older=7").content.decode()
        assert "stale.pdf" in page and "fresh.pdf" not in page
        page = self.get("/course-log/grading/?q=fresh").content.decode()
        assert "fresh.pdf" in page and "stale.pdf" not in page
        page = self.get("/course-log/grading/?course=course-v1:EKTU+OTHER+2026").content.decode()
        assert "fresh.pdf" not in page and "stale.pdf" not in page

    def test_courses_that_share_a_name_are_told_apart(self, _blocks):
        for key in (COURSE, NEXT_COURSE):
            CourseOverviewFactory(id=CourseKey.from_string(key), display_name="Same name")
        self.submit("this", "this.pdf")
        page = self.get("/course-log/grading/").content.decode()
        assert f"Same name ({COURSE})" not in page
        self.submit("next", "next.pdf", item=NEXT_TASK, course=NEXT_COURSE)
        page = self.get("/course-log/grading/").content.decode()
        assert f"Same name ({COURSE})" in page and f"Same name ({NEXT_COURSE})" in page

    def test_waiting_is_counted_in_calendar_days(self, _blocks):
        def moment(day, hour, minute):
            return datetime(2026, 12, day, hour, minute, tzinfo=views.LOCAL_TIME)
        assert views.waited_days(moment(2, 15, 18), moment(3, 8, 35)) == 1
        assert views.waited_days(moment(2, 23, 50), moment(3, 0, 10)) == 1
        assert views.waited_days(moment(3, 0, 10), moment(3, 23, 50)) == 0

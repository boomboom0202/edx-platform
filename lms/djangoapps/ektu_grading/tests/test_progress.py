"""Tests for the learners' progress pages of course teams."""
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from opaque_keys.edx.keys import CourseKey, UsageKey

from common.djangoapps.student.roles import CourseInstructorRole, CourseStaffRole
from common.djangoapps.student.tests.factories import CourseEnrollmentFactory, UserFactory
from lms.djangoapps.certificates.tests.factories import GeneratedCertificateFactory
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.ektu_audit import grading as reader
from lms.djangoapps.ektu_grading import progress
from lms.djangoapps.grades.models import (
    BlockRecordList, PersistentCourseGrade, PersistentSubsectionGrade, PersistentSubsectionGradeOverride,
)
from openedx.core.djangoapps.content.course_overviews.tests.factories import CourseOverviewFactory
from openedx.core.djangoapps.course_groups.models import CohortMembership, CourseUserGroup, CourseUserGroupPartitionGroup
from xmodule.graders import grader_from_conf

PASSWORD = "Password1234"
COURSE = "course-v1:EKTU+PRG101+2026"
OTHER_COURSE = "course-v1:EKTU+PRG202+2026"
KEY = CourseKey.from_string(COURSE)
NOW = datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc)


def block(kind, name):
    return UsageKey.from_string(f"block-v1:EKTU+PRG101+2026+type@{kind}+block@{name}")


def policy(tests=2, tasks=2):
    return grader_from_conf([
        {"type": "Test", "min_count": tests, "drop_count": 0, "weight": 0.4},
        {"type": "Task", "min_count": tasks, "drop_count": 0, "weight": 0.6},
    ])


def plan(grader, names=("test1", "test2", "task1", "task2")):
    """The plan that progress.py would read from the course structure."""
    assignments = [
        progress.Assignment(
            key=block("sequential", name), name=f"Assignment {name}", chapter="Topic 1",
            kind="Test" if name.startswith("test") else "Task", possible=10,
            blocks=frozenset([str(block("edx_sga" if name.startswith("task") else "problem", name))]),
        )
        for name in names
    ]
    kinds = [
        progress.Kind(
            name=name, weight=weight, grader=each, planned=each.min_count, dropped=each.drop_count,
            count=sum(assignment.kind == name for assignment in assignments),
        )
        for each, name, weight in grader.subgraders
    ]
    full = [progress.Mark(10, 10, progress.DONE)] * len(assignments)
    # pylint: disable=protected-access
    highest = progress._total(kinds, [progress._kind_percent(kind, assignments, full) for kind in kinds])
    return progress.Plan(assignments=assignments, kinds=kinds, highest=highest)


class ProgressPagesTest(TestCase):

    def setUp(self):
        super().setUp()
        self.work = []
        self.set_course(plan(policy()))
        for target, value in (
            ("lms.djangoapps.ektu_grading.views.reader.pending_work", lambda keys: [
                entry for entry in self.work if entry.course_key in keys
            ]),
            ("lms.djangoapps.ektu_grading.views.reader.blocks", lambda keys: {
                key: reader.Block(exists=True, name="Task", path=[], points=10) for key in keys
            }),
            ("lms.djangoapps.ektu_grading.views.modulestore", lambda: SimpleNamespace(get_course=lambda key: self.course)),
            ("lms.djangoapps.ektu_grading.progress._plan", lambda course, user: self.plan_for(user)),
            ("lms.djangoapps.ektu_grading.progress._graded_subsections", lambda key: {"test1", "test2", "task1", "task2"}),
        ):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        CourseOverviewFactory(id=KEY, display_name="Programming")
        CourseOverviewFactory(id=CourseKey.from_string(OTHER_COURSE), display_name="Chemistry")
        self.teacher = UserFactory(username="teacher")
        CourseInstructorRole(KEY).add_users(self.teacher)

    def set_course(self, course_plan, passing=0.7):
        self.plan_for = lambda user: course_plan
        self.course = SimpleNamespace(id=KEY, grade_cutoffs={"Pass": passing, "F": 0})

    def learner(self, username, percent=None, letter="", course=COURSE, **user):
        user = UserFactory(username=username, **user)
        key = CourseKey.from_string(course)
        CourseEnrollmentFactory(user=user, course_id=key)
        if percent is not None:
            PersistentCourseGrade.update_or_create(
                user_id=user.id, course_id=key, course_edited_timestamp=NOW, percent_grade=percent,
                letter_grade=letter, passed=bool(letter),
            )
        return user

    def score(self, user, name, earned, attempted=NOW):
        return PersistentSubsectionGrade.update_or_create_grade(
            user_id=user.id, usage_key=block("sequential", name), course_version="1", subtree_edited_timestamp=NOW,
            earned_all=earned, possible_all=10, earned_graded=earned, possible_graded=10,
            visible_blocks=BlockRecordList([], KEY), first_attempted=attempted,
        )

    def send(self, user, name, course=COURSE, when=NOW):
        self.work.append(reader.Work(
            submission=None, user_id=user.id, course_key=course, usage_key=str(block("edx_sga", name)),
            submitted_at=when, filename="work.pdf", state=reader.NOT_GRADED, staff_score=None,
        ))

    def open(self, user=None, course=COURSE):
        self.client.login(username=(user or self.teacher).username, password=PASSWORD)
        return self.client.get(reverse("ektu_grading:course_progress", args=[course]))

    def shown(self, response):
        """{username: what the page says about the learner}"""
        found = re.search(r'id="ektu-progress-window">(.*?)</script>', response.content.decode(), re.DOTALL)
        return {learner["username"]: learner for learner in json.loads(found.group(1))["learners"]}

    def test_only_the_course_team_gets_in(self):
        learner = self.learner("learner", 0.5)
        stranger = UserFactory(username="stranger")
        CourseStaffRole(CourseKey.from_string(OTHER_COURSE)).add_users(stranger)
        assert self.open(learner).status_code == 404
        assert self.client.get(reverse("ektu_grading:progress")).status_code == 403
        assert self.open(stranger).status_code == 404
        self.client.logout()
        assert self.client.get(reverse("ektu_grading:progress")).status_code == 302
        assert self.open(UserFactory(username="platform", is_staff=True)).status_code == 200
        assert self.open(self.teacher).status_code == 200

    def test_the_only_course_opens_at_once_and_several_are_listed(self):
        self.learner("one", 0.8, "Pass")
        self.score(self.learner("two", 0.2), "test1", 5)
        self.learner("three")
        self.learner("chemist", 0.9, "Pass", course=OTHER_COURSE)
        self.client.login(username="teacher", password=PASSWORD)
        answer = self.client.get(reverse("ektu_grading:progress"))
        assert answer.status_code == 302 and answer["Location"] == reverse("ektu_grading:course_progress", args=[COURSE])

        CourseInstructorRole(CourseKey.from_string(OTHER_COURSE)).add_users(self.teacher)
        page = self.client.get(reverse("ektu_grading:progress")).content.decode()
        assert page.index("Chemistry") < page.index("Programming")
        summary = progress.overview([COURSE, OTHER_COURSE], [])[COURSE]
        assert summary.learners == 3 and summary.passed == 1
        assert round(summary.average, 4) == round((0.8 + 0.2) / 3, 4)
        # Whoever passed is not among those who did nothing, even without stored attempts.
        assert summary.not_started == 1

    def test_results_and_their_parts(self):
        user = self.learner("learner", 0.46)
        self.score(user, "test1", 10)
        self.score(user, "test2", 5)
        self.score(user, "task1", 7.5)
        self.score(user, "task2", 0, attempted=None)
        self.send(user, "task2")
        learner = self.shown(self.open())["learner"]
        assert learner["percent"] == 46 and learner["status"] == "learning"
        assert learner["kinds"] == [{"percent": 75, "done": 2, "count": 2}, {"percent": 38, "done": 2, "count": 2}]
        assert learner["marks"] == [[10, 10, "done"], [5, 10, "done"], [7.5, 10, "done"], [0, 10, "waiting"]]
        assert learner["waiting"] == 1

    def test_a_result_that_is_not_stored_yet_is_put_together(self):
        user = self.learner("learner")
        self.score(user, "test1", 10)
        self.score(user, "task1", 10)
        assert self.shown(self.open())["learner"]["percent"] == 50

    def test_an_overridden_grade_replaces_the_earned_one(self):
        user = self.learner("learner", 0.2)
        PersistentSubsectionGradeOverride.objects.create(
            grade=self.score(user, "test1", 0, attempted=None), earned_graded_override=9, possible_graded_override=10,
        )
        learner = self.shown(self.open())["learner"]
        assert learner["marks"][0] == [9, 10, "done"] and learner["status"] == "learning"

    def test_statuses(self):
        GeneratedCertificateFactory(user=self.learner("graduate", 0.75, "Pass"), course_id=KEY, status="downloadable")
        self.send(self.learner("sender"), "task1")
        self.score(self.learner("answered", 0.1), "test1", 2)
        self.learner("absent", 0.0)
        self.score(self.learner("outdated", 0.0), "no_longer_graded", 5)
        learners = self.shown(self.open())
        assert {name: learner["status"] for name, learner in learners.items()} == {
            "graduate": "passed", "sender": "learning", "answered": "learning",
            "absent": "not_started", "outdated": "not_started",
        }
        summary = progress.overview([COURSE], self.work)[COURSE]
        assert (summary.learners, summary.passed, summary.not_started) == (5, 1, 2)
        assert learners["graduate"]["certificate"] and not learners["sender"]["certificate"]

    def test_the_team_is_not_among_the_learners(self):
        self.learner("learner", 0.5)
        CourseEnrollmentFactory(user=self.teacher, course_id=KEY)
        self.learner("platform", 0.5, is_staff=True)
        gone = self.learner("gone", 0.5)
        gone.courseenrollment_set.update(is_active=False)
        assert list(self.shown(self.open())) == ["learner"]

    def test_grading_an_upload_is_not_a_visit_of_the_learner(self):
        user = self.learner("learner", 0.5)
        for kind, days_ago in (("sequential", 9), ("edx_sga", 1)):
            StudentModule.objects.create(student=user, course_id=KEY, module_state_key=block(kind, "x"), module_type=kind)
            StudentModule.objects.filter(module_type=kind).update(modified=NOW - timedelta(days=days_ago))
        assert self.shown(self.open())["learner"]["seen"] == "11.12.2026"
        self.send(user, "task1", when=NOW - timedelta(days=5))
        assert self.shown(self.open())["learner"]["seen"] == "15.12.2026"

    def test_a_course_that_cannot_be_passed_says_so(self):
        self.learner("learner", 0.1)
        warning = "Nobody can pass this course now"
        assert warning not in self.open().content.decode()
        self.set_course(plan(policy(tasks=10)))
        page = self.open().content.decode()
        assert warning in page and "give 52%, while 70% is needed" in page
        assert "the settings expect 10" in page
        self.set_course(plan(policy(tasks=4)), passing=0.7)
        assert warning not in self.open().content.decode()

    def test_a_course_without_graded_assignments_or_learners(self):
        assert "Nobody is enrolled in this course yet" in self.open().content.decode()
        self.learner("learner")
        self.set_course(plan(policy(), names=()))
        page = self.open()
        assert "no graded assignments" in page.content.decode()
        assert self.shown(page)["learner"]["percent"] == 0

    def test_cohorts_with_their_own_content_have_their_own_assignments(self):
        plans = {"basic": plan(policy(), names=("test1",)), "advanced": plan(policy())}
        self.plan_for = lambda user: plans["basic" if user.username == "junior" else "advanced"]
        junior, senior = self.learner("junior", 0.1), self.learner("senior", 0.1)
        for number, user in enumerate((junior, senior)):
            cohort = CourseUserGroup.objects.create(name=user.username, course_id=KEY, group_type=CourseUserGroup.COHORT)
            CourseUserGroupPartitionGroup.objects.create(course_user_group=cohort, partition_id=1, group_id=number)
            CohortMembership.objects.create(course_user_group=cohort, user=user, course_id=KEY)
        learners = self.shown(self.open())
        assert len(learners["junior"]["marks"]) == 1 and len(learners["senior"]["marks"]) == 4

    def test_names_cannot_break_out_of_the_page(self):
        user = self.learner("evil", 0.5)
        user.profile.name = "</script><script>alert(1)</script>"
        user.profile.save()
        assert "<script>alert(1)" not in self.open().content.decode()

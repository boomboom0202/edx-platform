"""
How the learners of a course are doing, for the people who teach it. Read only.

The numbers are the platform's own. The final result is the stored course grade, the one learners see
on their Progress page and certificates are given for. Its parts come from the stored subsection
grades, put together by the graders of the course's grading policy, so weights, dropped scores and
planned but missing assignments count here as they do there. What the platform does by reading the
course once per learner is done here by reading it once per course: a zero grade of one learner gives
the list of assignments, and the stored scores of everybody else are laid over it.
"""
import hashlib
from collections import OrderedDict, defaultdict, namedtuple

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Max, Q
from opaque_keys.edx.keys import CourseKey

from common.djangoapps.student.models import CourseAccessRole, CourseEnrollment
from lms.djangoapps.certificates.data import CertificateStatuses
from lms.djangoapps.certificates.models import GeneratedCertificate
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.grades.course_data import CourseData
from lms.djangoapps.grades.course_grade import ZeroCourseGrade
from lms.djangoapps.grades.models import PersistentCourseGrade, PersistentSubsectionGrade
from lms.djangoapps.grades.scores import compute_percent
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.djangoapps.course_groups.models import CohortMembership, CourseUserGroupPartitionGroup
from xmodule.modulestore.django import modulestore

from . import grades

PASSED = "passed"
LEARNING = "learning"
NOT_STARTED = "not_started"
STATUSES = (PASSED, LEARNING, NOT_STARTED)

# How an assignment stands for a learner.
DONE = "done"
WAITING = "waiting"
NOT_DONE = "not_done"

# What is graded in a course changes rarely, and the list of courses needs it for every course at once.
GRADED_CACHE_SECONDS = 10 * 60

CourseSummary = namedtuple("CourseSummary", "learners average passed not_started")

# An assignment is a graded subsection; blocks are the ids of the problems inside it.
Assignment = namedtuple("Assignment", "key name chapter kind possible blocks")
# A kind is an assignment type of the grading policy; planned is the number the policy counts on.
Kind = namedtuple("Kind", "name weight grader planned dropped count")
# highest is the result of a learner with full marks for everything the course has.
Plan = namedtuple("Plan", "assignments kinds highest")

Mark = namedtuple("Mark", "earned possible state")
KindResult = namedtuple("KindResult", "percent done")
Learner = namedtuple("Learner", "user_id plan percent status kinds marks waiting last_seen has_certificate")


def courses_of(user):
    """Ids (strings) of the courses where the user has staff access."""
    keys = CourseOverview.objects.values_list("id", flat=True)
    return [str(key) for key in keys if grades.may_grade(user, str(key))]


def learners(course_keys):
    """{course id: {user id, ...}} of those enrolled, without the course's team and platform administrators."""
    team = {
        (str(course_key), user_id) for course_key, user_id in
        CourseAccessRole.objects.filter(course_id__in=course_keys).values_list("course_id", "user_id")
    }
    found = defaultdict(set)
    enrolled = CourseEnrollment.objects.filter(
        course_id__in=course_keys, is_active=True, user__is_staff=False, user__is_superuser=False,
    ).values_list("course_id", "user_id")
    for course_key, user_id in enrolled:
        if (str(course_key), user_id) not in team:
            found[str(course_key)].add(user_id)
    return dict(found)


def overview(course_keys, work):
    """{course id: CourseSummary} for the courses that have learners. work is what waits for a grade there."""
    by_course = learners(course_keys)
    started = _started(by_course, work)
    percents = defaultdict(float)
    passed = defaultdict(set)
    stored = PersistentCourseGrade.objects.filter(
        course_id__in=course_keys,
    ).values_list("course_id", "user_id", "percent_grade", "letter_grade")
    for course_key, user_id, percent, letter in stored:
        if user_id in by_course.get(str(course_key), ()):
            percents[str(course_key)] += percent
            if letter:
                passed[str(course_key)].add(user_id)
    return {
        key: CourseSummary(
            learners=len(ids),
            average=percents[key] / len(ids),
            passed=len(passed[key]),
            not_started=sum((key, user_id) not in started for user_id in ids - passed[key]),
        )
        for key, ids in by_course.items()
    }


def report(course, work):
    """[Learner, ...] of one course, in no particular order."""
    users = get_user_model().objects.in_bulk(learners([course.id]).get(str(course.id), ()))
    if not users:
        return []
    plans = _plans(course, users)
    key = str(course.id)
    of_course = {"course_id": course.id, "user_id__in": list(users)}

    totals = {grade.user_id: grade for grade in PersistentCourseGrade.objects.filter(**of_course)}
    stored = defaultdict(dict)
    rows = PersistentSubsectionGrade.objects.filter(**of_course).select_related("override").defer("visible_blocks")
    for row in rows:
        stored[row.user_id][row.full_usage_key] = row
    waiting = defaultdict(set)
    for entry in work:
        if entry.course_key == key:
            waiting[entry.user_id].add(entry.usage_key)
    started = _started([key], work)
    last_seen = _last_seen(course.id, users, work)
    certified = set(GeneratedCertificate.objects.filter(
        status=CertificateStatuses.downloadable, **of_course,
    ).values_list("user_id", flat=True))

    result = []
    for user_id in users:
        plan = plans[user_id]
        marks = [_mark(assignment, stored[user_id].get(assignment.key), waiting[user_id]) for assignment in plan.assignments]
        kinds = [
            KindResult(
                percent=_kind_percent(kind, plan.assignments, marks),
                done=sum(
                    mark.state != NOT_DONE
                    for assignment, mark in zip(plan.assignments, marks) if assignment.kind == kind.name
                ),
            )
            for kind in plan.kinds
        ]
        total = totals.get(user_id)
        if total is not None and total.letter_grade:
            status = PASSED
        else:
            status = LEARNING if (key, user_id) in started else NOT_STARTED
        result.append(Learner(
            user_id=user_id,
            plan=plan,
            percent=total.percent_grade if total is not None else _total(plan.kinds, [kind.percent for kind in kinds]),
            status=status,
            kinds=kinds,
            marks=marks,
            waiting=len(waiting[user_id]),
            last_seen=last_seen.get(user_id),
            has_certificate=user_id in certified,
        ))
    return result


def passing_percent(course):
    """The lowest result that passes the course, as in the grades app: cutoffs of zero do not count."""
    return min((cutoff for cutoff in course.grade_cutoffs.values() if cutoff > 0), default=None)


def _started(course_keys, work):
    """
    {(course id, user id), ...} of those who answered something that is graded now or sent in work that
    waits for a grade. Attempts at what a teacher has since removed or stopped grading do not count.
    A grade set by hand or by proctoring (a rejected exam is overridden with zero) does.
    """
    graded = {key: _graded_subsections(key) for key in course_keys}
    attempted = PersistentSubsectionGrade.objects.filter(
        Q(first_attempted__isnull=False) | Q(override__isnull=False),
        course_id__in=list(course_keys), possible_graded__gt=0,
    ).values_list("course_id", "user_id", "usage_key")
    started = {
        (str(course_key), user_id) for course_key, user_id, usage_key in attempted
        if usage_key.block_id in graded[str(course_key)]
    }
    started.update((entry.course_key, entry.user_id) for entry in work)
    return started


def _graded_subsections(course_key):
    """Block ids of the subsections that are graded in the course (a string id)."""
    cache_key = "ektu_grading.graded." + hashlib.sha1(course_key.encode("utf-8")).hexdigest()
    graded = cache.get(cache_key)
    if graded is None:
        subsections = modulestore().get_items(
            CourseKey.from_string(course_key), qualifiers={"category": "sequential"}, settings={"graded": True},
        )
        graded = {subsection.location.block_id for subsection in subsections}
        cache.set(cache_key, graded, GRADED_CACHE_SECONDS)
    return graded


def _last_seen(course_key, users, work):
    """
    {user id: moment} of the learner's latest trace in the course. The state of an uploaded assignment
    also changes when a teacher grades it, so it says nothing about the learner.
    """
    seen = dict(
        StudentModule.objects.filter(course_id=course_key, student_id__in=list(users))
        .exclude(module_type="edx_sga")
        .values_list("student_id").annotate(Max("modified")).order_by()
    )
    for entry in work:
        if entry.course_key == str(course_key) and entry.user_id in users:
            seen[entry.user_id] = max(entry.submitted_at, seen.get(entry.user_id, entry.submitted_at))
    return seen


def _plans(course, users):
    """{user id: Plan}. One plan serves the whole course unless content groups show cohorts different things."""
    cohorts = {}
    if CourseUserGroupPartitionGroup.objects.filter(course_user_group__course_id=course.id).exists():
        cohorts = dict(CohortMembership.objects.filter(
            course_id=course.id, user_id__in=list(users),
        ).values_list("user_id", "course_user_group_id"))
    plans = {}
    for user_id, user in users.items():
        cohort = cohorts.get(user_id)
        if cohort not in plans:
            plans[cohort] = _plan(course, user)
    return {user_id: plans[cohorts.get(user_id)] for user_id in users}


def _plan(course, learner):
    """What counts towards the grade in the course as this learner sees it."""
    policy = course.grader.subgraders
    kind_names = {name for _grader, name, _weight in policy}
    chapters = ZeroCourseGrade(learner, CourseData(learner, course=course)).chapter_grades.values()
    assignments = [
        Assignment(
            key=section.location,
            name=section.display_name,
            chapter=chapter["display_name"],
            kind=section.format,
            possible=section.graded_total.possible,
            blocks=frozenset(str(block_key) for block_key in section.problem_scores),
        )
        for chapter in chapters for section in chapter["sections"]
        if section.graded and section.format in kind_names and section.graded_total.possible > 0
    ]
    kinds = [
        Kind(
            name=name, weight=weight, grader=grader, planned=int(float(grader.min_count)), dropped=grader.drop_count,
            count=sum(assignment.kind == name for assignment in assignments),
        )
        for grader, name, weight in policy
    ]
    full = [Mark(assignment.possible, assignment.possible, DONE) for assignment in assignments]
    highest = _total(kinds, [_kind_percent(kind, assignments, full) for kind in kinds])
    return Plan(assignments=assignments, kinds=kinds, highest=highest)


def _mark(assignment, row, waiting):
    """How one learner did one assignment. row is the stored subsection grade, waiting the ids of work to grade."""
    earned, possible, state = 0, assignment.possible, NOT_DONE
    if row is not None:
        earned, possible = row.earned_graded, row.possible_graded
        state = DONE if row.first_attempted else NOT_DONE
        override = getattr(row, "override", None)
        if override is not None:
            state = DONE
            if override.earned_graded_override is not None:
                earned = override.earned_graded_override
            if override.possible_graded_override is not None:
                possible = override.possible_graded_override
    if assignment.blocks & waiting:
        state = WAITING
    return Mark(earned, possible, state)


_Total = namedtuple("_Total", "earned possible")


class _Score:
    """What a grader of the grading policy reads from a subsection grade."""

    def __init__(self, name, mark):
        self.display_name = name
        self.graded_total = _Total(mark.earned, mark.possible)
        self.percent_graded = compute_percent(mark.earned, mark.possible)


def _kind_percent(kind, assignments, marks):
    sheet = OrderedDict(
        (assignment.key, _Score(assignment.name, mark))
        for assignment, mark in zip(assignments, marks) if assignment.kind == kind.name
    )
    return kind.grader.grade({kind.name: sheet})["percent"]


def _total(kinds, percents):
    return sum(kind.weight * percent for kind, percent in zip(kinds, percents))

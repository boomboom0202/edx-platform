"""
Work that learners have sent in for a teacher to grade and nobody has graded yet: submissions to
Staff Graded Assignment blocks (edx-sga), read the way the block itself reads them.

edx-sga keeps every upload as a submission of the edx-submissions app (item type "sga"). The newest
one counts. It is sent for grading once its answer is marked finalized; uploads from before that flag
existed count as sent, as they do in the block. A grade from someone with the course's instructor
role is a score in edx-submissions. A grade from other course staff stays in the block's state as
staff_score until an instructor approves it. Removing a grade leaves a score with no points possible,
which the submissions API treats as no score at all.
"""
import hashlib
import json
from collections import namedtuple

from django.core.cache import cache
from django.utils.translation import gettext as _
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import UsageKey
from submissions.models import ACTIVE, ScoreSummary, Submission

from common.djangoapps.student.models import AnonymousUserId, CourseAccessRole
from lms.djangoapps.courseware.models import StudentModule
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.exceptions import ItemNotFoundError

ITEM_TYPE = "sga"

NOT_GRADED = "not_graded"
NEEDS_APPROVAL = "needs_approval"
STATES = (NOT_GRADED, NEEDS_APPROVAL)

# Block names change rarely, and looking them up costs a modulestore read per block.
BLOCK_CACHE_SECONDS = 10 * 60

Work = namedtuple("Work", "submission user_id course_key usage_key submitted_at filename state staff_score")
Block = namedtuple("Block", "exists name path points")


def state_label(state):
    return {
        NOT_GRADED: _("Not graded"),
        NEEDS_APPROVAL: _("Awaiting approval"),
    }[state]


def pending_work(course_keys=None):
    """
    Every submission that was sent for grading and has no grade, newest first; only from the courses
    in course_keys (strings) when they are given.
    """
    newest = {}
    submissions = (
        Submission.objects.filter(student_item__item_type=ITEM_TYPE, status=ACTIVE)
        .select_related("student_item")
        .order_by("student_item_id", "-submitted_at", "-id")
    )
    if course_keys is not None:
        submissions = submissions.filter(student_item__course_id__in=list(course_keys))
    for submission in submissions:
        newest.setdefault(submission.student_item_id, submission)

    graded = {
        summary.student_item_id
        for summary in ScoreSummary.objects.filter(student_item_id__in=newest).select_related("latest")
        if summary.latest is not None and not summary.latest.is_hidden()
    }
    waiting = [
        submission for item_id, submission in newest.items()
        if item_id not in graded and is_finalized(submission)
    ]

    anonymous = dict(
        AnonymousUserId.objects.filter(
            anonymous_user_id__in={submission.student_item.student_id for submission in waiting}
        ).values_list("anonymous_user_id", "user_id")
    )
    staff_scores = _staff_scores(waiting, anonymous)

    work = []
    for submission in waiting:
        item = submission.student_item
        user_id = anonymous.get(item.student_id)
        if user_id is None:
            continue
        staff_score = staff_scores.get((user_id, item.item_id))
        answer = submission.answer if isinstance(submission.answer, dict) else {}
        work.append(Work(
            submission=submission,
            user_id=user_id,
            course_key=item.course_id,
            usage_key=item.item_id,
            submitted_at=submission.submitted_at or submission.created_at,
            filename=answer.get("filename") or "",
            state=NOT_GRADED if staff_score is None else NEEDS_APPROVAL,
            staff_score=staff_score,
        ))
    work.sort(key=lambda entry: entry.submitted_at, reverse=True)
    return work


def is_finalized(submission):
    answer = submission.answer if isinstance(submission.answer, dict) else {}
    return bool(answer.get("finalized", True))


def _staff_scores(submissions, anonymous):
    """{(user id, block id): staff_score} for grades entered by staff and not approved yet."""
    keys = set()
    for submission in submissions:
        try:
            keys.add(UsageKey.from_string(submission.student_item.item_id))
        except InvalidKeyError:
            continue
    modules = StudentModule.objects.filter(
        module_state_key__in=keys, student_id__in=set(anonymous.values()),
    ).values_list("student_id", "module_state_key", "state")
    scores = {}
    for user_id, block_key, state in modules:
        try:
            score = json.loads(state or "{}").get("staff_score")
        except (ValueError, AttributeError):
            continue
        if score is not None:
            scores[(user_id, str(block_key))] = score
    return scores


def blocks(usage_keys):
    """{usage key: Block} with the assignment's name and where it sits in the course."""
    found = {}
    missing = []
    for key in usage_keys:
        cached = cache.get(_cache_key(key))
        if cached is None:
            missing.append(key)
        else:
            found[key] = Block(*cached)
    by_course = {}
    for key in missing:
        try:
            usage_key = UsageKey.from_string(key)
        except InvalidKeyError:
            found[key] = Block(exists=False, name="", path=[], points=None)
            continue
        by_course.setdefault(usage_key.course_key, []).append((key, usage_key))
    store = modulestore()
    for course_key, keys in by_course.items():
        # One read of the course structure for all of its assignments.
        with store.bulk_operations(course_key):
            for key, usage_key in keys:
                block = read_block(store, usage_key)
                cache.set(_cache_key(key), tuple(block), BLOCK_CACHE_SECONDS)
                found[key] = block
    return found


def _cache_key(usage_key):
    return "ektu_audit.sga_block." + hashlib.sha1(usage_key.encode("utf-8")).hexdigest()


def read_block(store, usage_key):
    try:
        block = store.get_item(usage_key)
    except ItemNotFoundError:
        return Block(exists=False, name="", path=[], points=None)
    path = []
    parent = block.get_parent()
    while parent is not None and parent.category != "course":
        path.insert(0, parent.display_name or "")
        parent = parent.get_parent()
    return Block(exists=True, name=block.display_name or "", path=path, points=getattr(block, "points", None))


def course_teams(course_keys):
    """{course key: [user id, ...]}: the course's instructors first, then its staff."""
    roles = CourseAccessRole.objects.filter(
        course_id__in=list(course_keys), role__in=("instructor", "staff"),
    ).order_by("role", "user_id").values_list("course_id", "user_id")
    teams = {}
    for course_key, user_id in roles:
        members = teams.setdefault(str(course_key), [])
        if user_id not in members:
            members.append(user_id)
    return teams

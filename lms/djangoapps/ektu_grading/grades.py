"""
Who may grade a submission, how it stands now, and saving a grade.

The page is another door to the grading screen of Staff Graded Assignment (edx-sga), so it follows
the block's rules instead of having its own: anybody with staff access to the course may grade, a
grade from the course's Admin (the instructor role) or a platform administrator counts at once, and
a grade from other course staff is kept as staff_score until an Admin approves it. save() writes the
same things as the block's enter_grade handler, so the two can be used side by side.
"""
import json
import logging
from collections import namedtuple

from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey, UsageKey
from submissions import api as submissions_api
from submissions.models import ACTIVE, StudentItem, Submission

from common.djangoapps.student.models import AnonymousUserId, CourseAccessRole
from lms.djangoapps.courseware.access import get_user_role, has_access
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.ektu_audit import grading as reader

log = logging.getLogger(__name__)

GRADED = "graded"
TEACHING_ROLES = ("instructor", "staff", "limited_staff")

# Marks grades given here in edx-submissions, next to the id of the person who gave them.
ANNOTATION_TYPE = "ektu_grading_page"

Standing = namedtuple("Standing", "state score comment")


def teaches(user):
    """Whether to offer this page to the user at all. What they may grade is decided per course."""
    if not user.is_authenticated:
        return False
    if user.is_staff or user.is_superuser:
        return True
    return CourseAccessRole.objects.filter(user=user, role__in=TEACHING_ROLES).exists()


def may_grade(user, course_key):
    try:
        return bool(has_access(user, "staff", CourseKey.from_string(course_key)))
    except InvalidKeyError:
        return False


def counts_at_once(user, course_key):
    """Whether this person's grade is final, or waits for the course's Admin."""
    return get_user_role(user, CourseKey.from_string(course_key)) == "instructor"


def courses_to_grade(user):
    """The courses with uploaded assignments where the user may grade."""
    keys = StudentItem.objects.filter(item_type=reader.ITEM_TYPE).values_list("course_id", flat=True).distinct()
    return [key for key in keys if may_grade(user, key)]


def find(submission_uuid):
    """(submission, learner id) for work that was sent for grading, or None. An older upload is no work."""
    submission = Submission.objects.filter(
        uuid=submission_uuid, student_item__item_type=reader.ITEM_TYPE, status=ACTIVE,
    ).select_related("student_item").first()
    if submission is None or not reader.is_finalized(submission):
        return None
    newest = Submission.objects.filter(
        student_item=submission.student_item, status=ACTIVE,
    ).order_by("-submitted_at", "-id").values_list("id", flat=True).first()
    if newest != submission.id:
        return None
    learner_id = AnonymousUserId.objects.filter(
        anonymous_user_id=submission.student_item.student_id,
    ).values_list("user_id", flat=True).first()
    return (submission, learner_id) if learner_id else None


def standing(submission, learner_id):
    """The grade and comment as they are now."""
    item = submission.student_item
    module = StudentModule.objects.filter(
        student_id=learner_id, course_id=CourseKey.from_string(item.course_id),
        module_state_key=UsageKey.from_string(item.item_id),
    ).first()
    state = _state(module)
    comment = state.get("comment") or ""
    score = submissions_api.get_score(item.student_item_dict)
    if score is not None:
        return Standing(GRADED, score["points_earned"], comment)
    if state.get("staff_score") is not None:
        return Standing(reader.NEEDS_APPROVAL, state["staff_score"], comment)
    return Standing(reader.NOT_GRADED, None, comment)


def comments(work):
    """{(learner id, block id): comment} left with staff grades that wait for approval."""
    waiting = [entry for entry in work if entry.state == reader.NEEDS_APPROVAL]
    modules = StudentModule.objects.filter(
        module_state_key__in={UsageKey.from_string(entry.usage_key) for entry in waiting},
        student_id__in={entry.user_id for entry in waiting},
    )
    return {(module.student_id, str(module.module_state_key)): _state(module).get("comment") or "" for module in modules}


def version(state, score):
    """What the page saw when it was opened. It differs once somebody else has graded the work."""
    return f"{state}:{'' if score is None else score}"


def save(teacher, submission, learner_id, score, points, comment):
    """Save the grade as the block does for this person's role, and return how the work stands now."""
    item = submission.student_item
    usage_key = UsageKey.from_string(item.item_id)
    module, _created = StudentModule.objects.get_or_create(
        student_id=learner_id, course_id=CourseKey.from_string(item.course_id), module_state_key=usage_key,
        defaults={"state": "{}", "module_type": usage_key.block_type},
    )
    state = _state(module)
    if counts_at_once(teacher, item.course_id):
        submissions_api.set_score(
            str(submission.uuid), score, points,
            annotation_creator=str(teacher.id), annotation_type=ANNOTATION_TYPE, annotation_reason="",
        )
        result = Standing(GRADED, score, comment)
    else:
        state["staff_score"] = score
        result = Standing(reader.NEEDS_APPROVAL, score, comment)
    state["comment"] = comment
    module.state = json.dumps(state)
    module.save()
    log.info(
        "ektu_grading: user %s graded submission %s in %s, state %s", teacher.id, submission.uuid, item.item_id, result.state,
    )
    return result


def _state(module):
    try:
        state = json.loads(module.state or "{}") if module else {}
    except ValueError:
        return {}
    return state if isinstance(state, dict) else {}

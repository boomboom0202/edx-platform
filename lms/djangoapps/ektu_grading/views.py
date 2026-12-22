"""
The grading pages for course teams: the work their learners sent in, graded without opening each
assignment (rules in grades.py), and how the learners of their courses are doing (progress.py).
"""
import logging
import mimetypes
import os
from collections import Counter
from datetime import datetime, timezone

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.files.storage import default_storage
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST
from edx_sga.utils import get_file_storage_path
from opaque_keys.edx.keys import CourseKey, UsageKey

from common.djangoapps.edxmako.shortcuts import render_to_response
from lms.djangoapps.ektu_audit import grading as reader
from lms.djangoapps.ektu_audit import views as log_views
from openedx.core.djangoapps.site_configuration import helpers as configuration_helpers
from xmodule.modulestore.django import modulestore

from . import grades, progress

log = logging.getLogger(__name__)

# No pages: graded work leaves the list, so page two would skip what moved up to page one.
LIST_SIZE = 100
COMMENT_LENGTH = 5000

# What the browser may show inside the window. The type comes from this table, never from the
# learner's upload, so a page or a script sent as an "assignment" can only be downloaded.
SHOWN_IN_BROWSER = {
    ".pdf": ("pdf", "application/pdf"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".png": ("image", "image/png"),
    ".gif": ("image", "image/gif"),
    ".webp": ("image", "image/webp"),
}


@login_required
@require_GET
@never_cache
def queue(request):
    """Work from the user's courses that waits for a grade, the longest waiting first."""
    if not grades.teaches(request.user):
        raise PermissionDenied
    work, blocks = _work_to_grade(grades.courses_to_grade(request.user))
    learners = log_views.people_by_id({entry.user_id for entry in work})
    titles = _course_titles({entry.course_key for entry in work})
    now = datetime.now(timezone.utc)

    course = request.GET.get("course") or ""
    text = (request.GET.get("q") or "").strip().lower()

    def matches(entry):
        if course and entry.course_key != course:
            return False
        learner = learners.get(entry.user_id, {})
        haystack = " ".join([
            learner.get("name", ""), learner.get("username", ""), blocks[entry.usage_key].name, entry.filename,
        ]).lower()
        return text in haystack

    final = {key: grades.counts_at_once(request.user, key) for key in {entry.course_key for entry in work}}
    # A grade that already waits for the course's Admin is nothing to do for the person who gave it.
    found = sorted(
        (entry for entry in work if matches(entry)),
        key=lambda entry: (entry.state == reader.NEEDS_APPROVAL and not final[entry.course_key], entry.submitted_at),
    )
    shown = found[:LIST_SIZE]
    comments = grades.comments(shown)

    rows = []
    for entry in shown:
        block = blocks[entry.usage_key]
        waited = log_views.waited_days(entry.submitted_at, now)
        learner = learners.get(entry.user_id, {"name": _("User {id}").format(id=entry.user_id), "username": ""})
        uuid = entry.submission.uuid
        rows.append({
            "id": str(uuid),
            "learner": learner["name"],
            "username": learner["username"],
            "course": titles[entry.course_key],
            "assignment": block.name or _("Untitled assignment"),
            "path": " › ".join(part for part in block.path if part),
            "when": log_views.local(entry.submitted_at),
            "waited": log_views.waited_label(waited),
            "late": waited >= 7,
            "filename": entry.filename or "—",
            "shown_as": SHOWN_IN_BROWSER.get(_extension(entry.filename), ("", ""))[0],
            "file_url": reverse("ektu_grading:file", args=[uuid]),
            "grade_url": reverse("ektu_grading:grade", args=[uuid]),
            "assignment_url": log_views.assignment_url(entry.course_key, entry.usage_key),
            "points": block.points,
            "score": entry.staff_score,
            "comment": comments.get((entry.user_id, entry.usage_key), ""),
            "version": grades.version(entry.state, entry.staff_score),
            "state": entry.state,
            "state_label": _state_label(entry.state, entry.staff_score, block.points),
            "button": _button_label(entry.state, final[entry.course_key]),
            "final": final[entry.course_key],
        })

    return render_to_response("ektu/grading.html", {
        "rows": rows,
        "total": len(found),
        "any_work": bool(work),
        "courses": _by_title(titles),
        "params": request.GET,
        "comment_length": COMMENT_LENGTH,
        "window": {
            "works": {row["id"]: row for row in rows},
            "text": {
                "points": _("out of {points}"),
                "change": _("Change the grade"),
                "suggested": _("Course staff suggested {score}. Keep it or enter another grade."),
                "save": _("Save the grade"),
                "send": _("Send for approval"),
                "saving": _("Saving…"),
                "failed": _("The grade was not saved. Reload the page and try again."),
            },
        },
    }, request=request)


@login_required
@require_GET
@never_cache
def progress_overview(request):
    """The user's courses, each with a summary of how its learners are doing."""
    if not grades.teaches(request.user):
        raise PermissionDenied
    keys = progress.courses_of(request.user)
    work, _blocks = _work_to_grade(keys)
    summaries = progress.overview(keys, work)
    if len(summaries) == 1:
        return redirect(_progress_url(next(iter(summaries))))
    waiting = Counter(entry.course_key for entry in work)
    return render_to_response("ektu/progress_courses.html", {
        "rows": [
            {
                "title": title,
                "url": _progress_url(key),
                "learners": summaries[key].learners,
                "average": _percent(summaries[key].average),
                "passed": summaries[key].passed,
                "not_started": summaries[key].not_started,
                "waiting": waiting[key],
                "waiting_url": _queue_url(course=key),
            }
            for key, title in _by_title(_course_titles(summaries))
        ],
    }, request=request)


@login_required
@require_GET
@never_cache
def course_progress(request, course_id):
    """The learners of one course: results, parts of the grade and every graded assignment."""
    course_key = CourseKey.from_string(course_id)
    # The same answer for a course that is not there and for somebody else's.
    course = modulestore().get_course(course_key) if grades.may_grade(request.user, course_id) else None
    if course is None:
        raise Http404("No such course")
    work, _blocks = _work_to_grade([course_id])
    learners = progress.report(course, work)
    people = log_views.people_by_id({learner.user_id for learner in learners})
    learners.sort(key=lambda learner: people[learner.user_id]["name"].lower())
    # Learners of one course may have different plans (see progress.py): the page describes the fullest one.
    plan = max((learner.plan for learner in learners), key=lambda plan: len(plan.assignments), default=None)
    plans = list({id(learner.plan): learner.plan for learner in learners}.values())
    plan_index = {id(each): index for index, each in enumerate(plans)}
    passing = progress.passing_percent(course)
    now = datetime.now(timezone.utc)

    rows = []
    for learner in learners:
        person = people[learner.user_id]
        rows.append({
            "name": person["name"],
            "username": person["username"],
            "plan": plan_index[id(learner.plan)],
            "percent": _percent(learner.percent),
            "status": learner.status,
            "status_label": _status_label(learner.status),
            "certificate": learner.has_certificate,
            "kinds": [
                {"percent": _percent(result.percent), "done": result.done, "count": kind.count}
                for kind, result in zip(learner.plan.kinds, learner.kinds)
            ],
            "marks": [[_points(mark.earned), _points(mark.possible), mark.state] for mark in learner.marks],
            "waiting": learner.waiting,
            "waiting_url": _queue_url(course=course_id, q=person["username"]),
            "seen": log_views.local(learner.last_seen)[:10],
            "seen_order": int(learner.last_seen.timestamp()) if learner.last_seen else 0,
            "seen_ago": _seen_ago(learner.last_seen, now),
            "course_url": reverse("student_progress", args=[course_id, learner.user_id]),
        })

    others = {key for key in progress.learners(progress.courses_of(request.user))} | {course_id}
    titles = _course_titles(others)
    statuses = Counter(row["status"] for row in rows)
    return render_to_response("ektu/progress.html", {
        "title": titles[course_id],
        "courses": [(_progress_url(key), title, key == course_id) for key, title in _by_title(titles)],
        "rows": rows,
        "kinds": plan.kinds if plan else [],
        "statuses": [(status, _status_label(status), statuses[status]) for status in progress.STATUSES],
        "average": _percent(sum(learner.percent for learner in learners) / len(learners)) if learners else 0,
        "waiting": len(work),
        "waiting_url": _queue_url(course=course_id),
        "passing": _percent(passing) if passing else None,
        "highest": _percent(plan.highest) if plan else 0,
        # Compared the way the platform does it: the result is rounded to a whole percent first.
        "out_of_reach": bool(plan and plan.assignments and passing and _percent(plan.highest) / 100 < passing),
        "no_assignments": bool(plan and not plan.assignments),
        "grading_url": "//{}/settings/grading/{}".format(
            configuration_helpers.get_value("CMS_BASE", settings.CMS_BASE), course_id,
        ),
        "window": {
            "learners": rows,
            "passing": _percent(passing) if passing else None,
            "plans": [
                {
                    "kinds": [{"name": kind.name, "weight": _percent(kind.weight)} for kind in each.kinds],
                    "assignments": [
                        {
                            "name": assignment.name, "chapter": assignment.chapter,
                            "kind": [kind.name for kind in each.kinds].index(assignment.kind),
                        }
                        for assignment in each.assignments
                    ],
                }
                for each in plans
            ],
            "text": {
                "weight": _("{percent}% of the result"),
                "done": _("{done} of {count} done"),
                "points": _("{earned} out of {possible}"),
                "waiting": _("Waiting for a grade"),
                "not_done": _("Not done"),
                "grade": _("Grade the work"),
                "found": _("Shown: {count}"),
            },
        },
    }, request=request)


@login_required
@require_GET
@never_cache
@xframe_options_sameorigin
def submitted_file(request, submission_uuid):
    """The learner's file: a download, or with ?view=1 shown in the browser when its kind is safe to show."""
    submission, _learner_id = _work_or_404(request.user, submission_uuid)
    answer = submission.answer
    filename = answer.get("filename") or "file"
    path = get_file_storage_path(UsageKey.from_string(submission.student_item.item_id), answer.get("sha1"), filename)
    if not default_storage.exists(path):
        raise Http404("The submitted file is missing")
    _kind, shown_type = SHOWN_IN_BROWSER.get(_extension(filename), ("", ""))
    show = bool(shown_type) and request.GET.get("view") == "1"
    content_type = shown_type if show else (mimetypes.guess_type(filename)[0] or "application/octet-stream")
    response = FileResponse(
        default_storage.open(path), as_attachment=not show, filename=filename, content_type=content_type,
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_POST
def grade(request, submission_uuid):
    """Save a grade from the window. Answers in JSON."""
    if not request.user.is_authenticated:
        return _refusal(_("You are signed out. Sign in again in another tab and save the grade once more."), 401)
    submission, learner_id = _work_or_404(request.user, submission_uuid)
    item = submission.student_item
    block = reader.read_block(modulestore(), UsageKey.from_string(item.item_id))
    if not block.exists:
        raise Http404("The assignment was deleted")

    now = grades.standing(submission, learner_id)
    if request.POST.get("version") != grades.version(now.state, now.score):
        return _refusal(
            _("The grade of this work has changed meanwhile ({grade}). Reload the page to see it.").format(
                grade=_state_label(now.state, now.score, block.points)),
            409,
        )
    if now.state == grades.GRADED and not grades.counts_at_once(request.user, item.course_id):
        return _refusal(_("A course admin has already confirmed this grade, so only an admin can change it."), 403)

    entered = (request.POST.get("grade") or "").strip()
    if not (entered.isascii() and entered.isdigit() and int(entered) <= block.points):
        return _refusal(_("Enter a whole number from 0 to {points}.").format(points=block.points), 400)
    comment = (request.POST.get("comment") or "").strip()
    if len(comment) > COMMENT_LENGTH:
        return _refusal(_("The comment is too long: {limit} characters at most.").format(limit=COMMENT_LENGTH), 400)

    result = grades.save(request.user, submission, learner_id, int(entered), block.points, comment)
    return JsonResponse({
        "state": result.state,
        "state_label": _state_label(result.state, result.score, block.points),
        "score": result.score,
        "comment": result.comment,
        "version": grades.version(result.state, result.score),
    })


@require_GET
@never_cache
def menu(request):
    """Asked by the header of the microfrontends, which cannot tell by themselves who teaches a course."""
    return JsonResponse({"teacher": grades.teaches(request.user)})


def _work_or_404(user, submission_uuid):
    found = grades.find(submission_uuid)
    # The same answer for work that is not there and for somebody else's course.
    if found is None or not grades.may_grade(user, found[0].student_item.course_id):
        raise Http404("No such work")
    return found


def _work_to_grade(course_keys):
    """(work, blocks): what waits for a grade in these courses, without assignments that were deleted."""
    work = reader.pending_work(course_keys)
    blocks = reader.blocks({entry.usage_key for entry in work})
    return [entry for entry in work if blocks[entry.usage_key].exists], blocks


def _course_titles(course_keys):
    """{course id: name}, with the id added to names that several of the courses share."""
    names = log_views.course_names(course_keys)
    same_name = Counter(names.get(key, key) for key in course_keys)
    titles = {}
    for key in course_keys:
        name = names.get(key, key)
        titles[key] = f"{name} ({key})" if same_name[name] > 1 else name
    return titles


def _by_title(titles):
    return sorted(titles.items(), key=lambda item: item[1].lower())


def _progress_url(course_key):
    return reverse("ektu_grading:course_progress", args=[course_key])


def _queue_url(**filters):
    return reverse("ektu_grading:queue") + "?" + urlencode(filters)


def _percent(part):
    """A whole percent, halves up, as the platform rounds course grades."""
    return int(part * 100 + 0.5 + 1e-9)


def _points(value):
    """Points without needless decimals: 7, 7.5, 7.33."""
    value = round(float(value), 2)
    return int(value) if value.is_integer() else value


def _seen_ago(moment, now):
    if moment is None:
        return _("never opened")
    days = log_views.waited_days(moment, now)
    if days < 1:
        return _("today")
    return ngettext("{count} day ago", "{count} days ago", days).format(count=days)


def _status_label(status):
    return {
        progress.PASSED: _("Passed the course"),
        progress.LEARNING: _("Still learning"),
        progress.NOT_STARTED: _("Nothing done yet"),
    }[status]


def _refusal(message, status):
    return JsonResponse({"error": message}, status=status)


def _extension(filename):
    return os.path.splitext(filename or "")[1].lower()


def _button_label(state, final):
    if state == reader.NEEDS_APPROVAL:
        return _("Approve the grade") if final else _("Change the grade")
    return _("Grade the work")


def _state_label(state, score, points):
    if state == grades.GRADED:
        return _("graded: {score} of {points}").format(score=score, points=points)
    if state == reader.NEEDS_APPROVAL:
        return log_views.staff_score_label(score, points)
    return reader.state_label(state)

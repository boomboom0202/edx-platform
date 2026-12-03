"""
The course log pages. Staff only: they show who edited what across all courses.
"""
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from functools import wraps

from bson import ObjectId
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.urls import NoReverseMatch, reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext, pgettext
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey

from common.djangoapps.edxmako.shortcuts import render_to_response
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview

from . import grading as grading_reader, history, payments as payments_reader, uploads as uploads_reader

# Times are shown in Kazakhstan time (UTC+5 since 2024), where the staff are.
LOCAL_TIME = timezone(timedelta(hours=5), "UTC+5")
PAGE_SIZE = 30


def staff_only(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not (request.user.is_staff or request.user.is_superuser):
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return wrapped


def block_type_label(block_type):
    labels = {
        "course": _("Course settings"),
        "chapter": _("Section"),
        "sequential": _("Subsection"),
        "vertical": _("Unit"),
        "html": _("Text"),
        "video": _("Video"),
        "problem": _("Problem"),
        "discussion": _("Discussion"),
        "about": _("About page"),
        "static_tab": _("Custom page"),
        "course_info": _("Course updates"),
        "pdf": _("PDF"),
        "bigbluebutton": _("Online session"),
        "openassessment": _("Open response assessment"),
        "library_content": _("Library content"),
        "drag-and-drop-v2": _("Drag and drop"),
    }
    return labels.get(block_type, block_type)


def kind_label(kind, branch):
    # Translators: what happened to a block of a course, shown in the staff course log.
    if branch == history.PUBLISHED:
        return {history.CREATED: pgettext("course log", "published (new)"),
                history.CHANGED: pgettext("course log", "published"),
                history.DELETED: pgettext("course log", "published removal")}[kind]
    return {history.CREATED: pgettext("course log", "created"),
            history.CHANGED: pgettext("course log", "changed"),
            history.DELETED: pgettext("course log", "deleted")}[kind]


def local(moment):
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(LOCAL_TIME).strftime("%d.%m.%Y %H:%M")


def people_by_id(user_ids):
    ids = {user_id for user_id in user_ids if user_id is not None and user_id > 0}
    users = get_user_model().objects.filter(id__in=ids).select_related("profile")
    people = {}
    for user in users:
        name = getattr(getattr(user, "profile", None), "name", "") or ""
        people[user.id] = {"name": name or user.username, "username": user.username, "email": user.email}
    return people


def person(people, user_id):
    if user_id is None or user_id in history.SYSTEM_USER_IDS:
        return {"name": _("System"), "username": "", "system": True}
    return people.get(user_id, {"name": _("User {id}").format(id=user_id), "username": ""})


def course_names(course_keys):
    keys = [key for key in course_keys if key and key.startswith("course-v1:")]
    return dict(
        (str(course_id), name) for course_id, name in
        CourseOverview.objects.filter(id__in=keys).values_list("id", "display_name")
    )


def parse_day(value, end=False):
    try:
        day = datetime.strptime(value or "", "%Y-%m-%d").date()
    except ValueError:
        return None
    moment = datetime.combine(day + timedelta(days=1) if end else day, time.min, LOCAL_TIME)
    return moment.astimezone(timezone.utc)


def page_number(request):
    try:
        return max(1, int(request.GET.get("page", 1)))
    except ValueError:
        return 1


def page_links(request, page, has_next):
    params = request.GET.copy()
    links = {}
    if page > 1:
        params["page"] = page - 1
        links["newer"] = "?" + params.urlencode()
    if has_next:
        params["page"] = page + 1
        links["older"] = "?" + params.urlencode()
    return links


def course_choices(versions):
    keys = {version.course_key for version in versions if version.course_key}
    names = course_names(keys)
    choices = [(key, names.get(key, key)) for key in keys if key.startswith("course-v1:")]
    return sorted(choices, key=lambda choice: choice[1].lower())


@staff_only
def feed(request):
    versions = history.all_versions()
    course = request.GET.get("course") or ""
    try:
        editor = int(request.GET.get("user") or 0) or None
    except ValueError:
        editor = None
    branch = request.GET.get("branch") or ""
    hide_system = request.GET.get("system") != "1"
    date_from = parse_day(request.GET.get("from"))
    date_to = parse_day(request.GET.get("to"), end=True)

    def wanted(version):
        if version.branch == history.LIBRARY:
            return False
        if course and version.course_key != course:
            return False
        if editor and version.edited_by != editor:
            return False
        if branch and version.branch != branch:
            return False
        if hide_system and version.is_system:
            return False
        if date_from and version.edited_on.replace(tzinfo=timezone.utc) < date_from:
            return False
        if date_to and version.edited_on.replace(tzinfo=timezone.utc) >= date_to:
            return False
        return True

    matching = [version for version in versions if wanted(version)]
    page = page_number(request)
    shown = matching[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]

    editors = people_by_id({version.edited_by for version in versions})
    names = course_names({version.course_key for version in shown})
    rows = []
    for version in shown:
        changes = history.summarize(version)
        rows.append({
            "version": version,
            "when": local(version.edited_on),
            "who": person(editors, version.edited_by),
            "course": names.get(version.course_key, version.course_key or _("Unknown course")),
            "course_key": version.course_key,
            "changes": [
                {"kind": kind_label(change.kind, version.branch), "kind_code": change.kind,
                 "type": block_type_label(change.block_type), "name": change.name}
                for change in changes
            ],
        })

    editor_choices = sorted(
        ((user_id, info["name"]) for user_id, info in editors.items()),
        key=lambda choice: choice[1].lower(),
    )
    return render_to_response("ektu/course_log.html", {
        "tab": "feed",
        "rows": rows,
        "total": len(matching),
        "page": page,
        "links": page_links(request, page, page * PAGE_SIZE < len(matching)),
        "courses": course_choices(versions),
        "editors": editor_choices,
        "params": request.GET,
        "branch_labels": {history.DRAFT: _("Draft"), history.PUBLISHED: _("Published")},
    }, request=request)


@staff_only
def change(request, version_id):
    version = history.get_version(ObjectId(version_id))
    if version is None:
        raise Http404
    blocks = history.detail(version)
    editors = people_by_id({version.edited_by})
    names = course_names({version.course_key})
    return render_to_response("ektu/course_log.html", {
        "tab": "change",
        "version": version,
        "when": local(version.edited_on),
        "who": person(editors, version.edited_by),
        "course_name": names.get(version.course_key, version.course_key or _("Unknown course")),
        "course_key": version.course_key,
        "blocks": [
            {"kind": kind_label(change.kind, version.branch), "kind_code": change.kind,
             "type": block_type_label(change.block_type), "name": change.name,
             "block_id": change.block_id, "fields": fields}
            for change, fields in blocks
        ],
        "branch_labels": {history.DRAFT: _("Draft"), history.PUBLISHED: _("Published")},
    }, request=request)


@staff_only
def uploads(request):
    course = request.GET.get("course") or ""
    page = page_number(request)
    items, total = uploads_reader.list_uploads(
        course_key=course or None,
        date_from=parse_day(request.GET.get("from")),
        date_to=parse_day(request.GET.get("to"), end=True),
        offset=(page - 1) * PAGE_SIZE,
        limit=PAGE_SIZE,
    )
    uploaders = people_by_id({item.uploader_id for item in items})
    names = course_names({item.course_key for item in items})
    rows = [{
        "upload": item,
        "when": local(item.uploaded_at),
        "who": uploaders.get(item.uploader_id) if item.uploader_id else None,
        "course": names.get(item.course_key, item.course_key or ""),
        "size": size_label(item.size),
    } for item in items]
    return render_to_response("ektu/course_log.html", {
        "tab": "uploads",
        "rows": rows,
        "total": total,
        "page": page,
        "links": page_links(request, page, page * PAGE_SIZE < total),
        "courses": course_choices(history.all_versions()),
        "params": request.GET,
    }, request=request)


@staff_only
def people(request):
    versions = [version for version in history.all_versions()
                if not version.is_system and version.branch in (history.DRAFT, history.PUBLISHED)]
    since = parse_day(request.GET.get("from"))
    if since:
        versions = [version for version in versions if version.edited_on.replace(tzinfo=timezone.utc) >= since]
    stats = {}
    for version in versions:
        entry = stats.setdefault(version.edited_by, {
            "saves": 0, "publishes": 0, "courses": set(), "last": version.edited_on,
        })
        if version.branch == history.PUBLISHED:
            entry["publishes"] += 1
        else:
            entry["saves"] += 1
        if version.course_key:
            entry["courses"].add(version.course_key)
        entry["last"] = max(entry["last"], version.edited_on)
    editors = people_by_id(stats)
    names = course_names({key for entry in stats.values() for key in entry["courses"]})
    rows = sorted(({
        "user_id": user_id,
        "who": person(editors, user_id),
        "saves": entry["saves"],
        "publishes": entry["publishes"],
        "courses": sorted(names.get(key, key) for key in entry["courses"]),
        "last": local(entry["last"]),
        "last_sort": entry["last"],
    } for user_id, entry in stats.items()), key=lambda row: row["last_sort"], reverse=True)
    return render_to_response("ektu/course_log.html", {
        "tab": "people",
        "rows": rows,
        "params": request.GET,
    }, request=request)


@staff_only
def payments(request):
    Payment, _statuses = payments_reader.models()
    found = Payment.objects.exclude(invoice_id=None).select_related("user", "user__profile")
    course = request.GET.get("course") or ""
    if course:
        try:
            found = found.filter(course_id=CourseKey.from_string(course))
        except InvalidKeyError:
            pass
    date_from = parse_day(request.GET.get("from"))
    date_to = parse_day(request.GET.get("to"), end=True)
    if date_from:
        found = found.filter(created__gte=date_from)
    if date_to:
        found = found.filter(created__lt=date_to)
    text = (request.GET.get("q") or "").strip()
    if text:
        found = found.filter(payments_reader.search_filter(text)).distinct()

    # The totals cover every state for these filters; the list below them may leave some out.
    totals, refunds = payments_reader.summary(found)
    state = request.GET.get("state") or ""
    if state in payments_reader.STATES:
        listed = found.filter(payments_reader.state_filter(state))
    elif request.GET.get("unfinished") == "1":
        listed = found
    else:
        listed = found.exclude(payments_reader.state_filter(payments_reader.UNFINISHED))
    listed = listed.order_by("-created")
    total = listed.count()
    page = page_number(request)
    shown = list(listed[(page - 1) * PAGE_SIZE: page * PAGE_SIZE])

    names = course_names({str(payment.course_id) for payment in shown})
    rows = [{
        "payment": payment,
        "when": local(payment.created),
        "paid": local(payment.paid_at),
        "who": payer(payment.user),
        "course": names.get(str(payment.course_id), str(payment.course_id)),
        "state": payments_reader.state_of(payment),
        "state_label": payments_reader.state_label(payments_reader.state_of(payment)),
    } for payment in shown]

    keys = {str(key) for key in Payment.objects.values_list("course_id", flat=True).distinct()}
    all_names = course_names(keys)
    return render_to_response("ektu/course_log.html", {
        "tab": "payments",
        "rows": rows,
        "total": total,
        "page": page,
        "links": page_links(request, page, page * PAGE_SIZE < total),
        "courses": sorted(((key, all_names.get(key, key)) for key in keys), key=lambda choice: choice[1].lower()),
        "states": [(name, payments_reader.state_label(name)) for name in payments_reader.STATES],
        "totals": [{
            "state": name,
            "label": payments_reader.state_label(name),
            "count": totals[name]["count"],
            "money": payments_reader.money(totals[name]["money"]) if totals[name]["money"] else "",
            "url": state_link(request, name),
            "active": state == name,
        } for name in payments_reader.STATES],
        "refunds": {"count": refunds["count"], "money": payments_reader.money(refunds["money"])},
        "params": request.GET,
    }, request=request)


@staff_only
def payment(request, payment_id):
    Payment, _statuses = payments_reader.models()
    found = Payment.objects.select_related("user", "user__profile").filter(pk=payment_id).first()
    if found is None:
        raise Http404
    state = payments_reader.state_of(found)
    admin_url = ""
    if request.user.is_superuser:
        try:
            admin_url = reverse("admin:halyk_payments_payment_change", args=[found.pk])
        except NoReverseMatch:
            pass
    names = course_names({str(found.course_id)})
    return render_to_response("ektu/course_log.html", {
        "tab": "payment",
        "payment": found,
        "who": payer(found.user),
        "course_name": names.get(str(found.course_id), str(found.course_id)),
        "state": state,
        "state_label": payments_reader.state_label(state),
        "created": local(found.created),
        "paid": local(found.paid_at),
        "modified": local(found.modified),
        "events": payments_reader.timeline(found, local),
        "bank": payments_reader.bank_answer(found.callback_payload),
        "admin_url": admin_url,
    }, request=request)


@staff_only
def grading(request):
    """Submissions to Staff Graded Assignment blocks that wait for a grade."""
    work = grading_reader.pending_work()
    blocks = grading_reader.blocks({entry.usage_key for entry in work})
    # A deleted assignment cannot be graded any more, so its submissions are only counted.
    gone = sum(1 for entry in work if not blocks[entry.usage_key].exists)
    work = [entry for entry in work if blocks[entry.usage_key].exists]
    learners = people_by_id({entry.user_id for entry in work})
    names = course_names({entry.course_key for entry in work})
    now = datetime.now(timezone.utc)

    course = request.GET.get("course") or ""
    text = (request.GET.get("q") or "").strip().lower()
    date_from = parse_day(request.GET.get("from"))
    date_to = parse_day(request.GET.get("to"), end=True)

    def matches(entry):
        if course and entry.course_key != course:
            return False
        if date_from and entry.submitted_at < date_from:
            return False
        if date_to and entry.submitted_at >= date_to:
            return False
        if text:
            learner = learners.get(entry.user_id, {})
            block = blocks[entry.usage_key]
            haystack = " ".join([
                learner.get("name", ""), learner.get("username", ""), learner.get("email", ""),
                block.name, entry.filename,
            ]).lower()
            if text not in haystack:
                return False
        return True

    found = [entry for entry in work if matches(entry)]

    # The tiles count everything these filters found; the list below them may be narrowed further.
    state = request.GET.get("state") or ""
    try:
        older = max(0, int(request.GET.get("older") or 0))
    except ValueError:
        older = 0
    listed = found
    if state in grading_reader.STATES:
        listed = [entry for entry in listed if entry.state == state]
    if older:
        listed = [entry for entry in listed if waited_days(entry.submitted_at, now) >= older]

    # Two runs of a course often share a name, so a repeated name is shown with the course's key.
    all_courses = {entry.course_key for entry in work}
    same_name = Counter(names.get(key, key) for key in all_courses)

    page = page_number(request)
    shown = listed[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
    rows = []
    for entry in shown:
        block = blocks[entry.usage_key]
        waited = waited_days(entry.submitted_at, now)
        course_name = names.get(entry.course_key, entry.course_key)
        rows.append({
            "work": entry,
            "when": local(entry.submitted_at),
            "waited": waited_label(waited),
            "late": waited >= 7,
            "who": learners.get(entry.user_id, {"name": _("User {id}").format(id=entry.user_id),
                                                "username": "", "email": ""}),
            "course": course_name,
            "course_key": entry.course_key if same_name[course_name] > 1 else "",
            "assignment": block.name or _("Untitled assignment"),
            "path": " › ".join(part for part in block.path if part),
            "state_label": grading_reader.state_label(entry.state),
            "staff_score": staff_score_label(entry.staff_score, block.points),
            "url": assignment_url(entry.course_key, entry.usage_key),
        })

    teams = grading_reader.course_teams({entry.course_key for entry in listed})
    team_people = people_by_id({user_id for members in teams.values() for user_id in members})
    by_course = {}
    for entry in listed:
        summary = by_course.setdefault(entry.course_key, {"count": 0, "oldest": entry.submitted_at})
        summary["count"] += 1
        summary["oldest"] = min(summary["oldest"], entry.submitted_at)
    course_rows = sorted(({
        "course": names.get(key, key),
        "course_key": key,
        "count": summary["count"],
        "oldest": local(summary["oldest"]),
        "waited": waited_label(waited_days(summary["oldest"], now)),
        "team": [team_people[user_id]["name"] for user_id in teams.get(key, []) if user_id in team_people],
        "url": course_link(request, key),
    } for key, summary in by_course.items()), key=lambda row: (-row["count"], row["course"].lower()))

    return render_to_response("ektu/course_log.html", {
        "tab": "grading",
        "rows": rows,
        "course_rows": course_rows,
        "total": len(listed),
        "gone": gone,
        "page": page,
        "links": page_links(request, page, page * PAGE_SIZE < len(listed)),
        "courses": sorted(
            ((key, f"{name} ({key})" if same_name[name] > 1 else name)
             for key, name in ((key, names.get(key, key)) for key in all_courses)),
            key=lambda choice: choice[1].lower(),
        ),
        "states": [(name, grading_reader.state_label(name)) for name in grading_reader.STATES],
        "waiting_choices": [("7", _("Over a week")), ("30", _("Over a month"))],
        "totals": [{
            "state": name,
            "label": grading_reader.state_label(name),
            "count": sum(1 for entry in found if entry.state == name),
            "url": filter_link(request, state=name, older=None),
            "active": state == name and not older,
        } for name in grading_reader.STATES] + [{
            "state": "late",
            "label": _("Waiting over a week"),
            "count": sum(1 for entry in found if waited_days(entry.submitted_at, now) >= 7),
            "url": filter_link(request, state=None, older="7"),
            "active": older == 7 and not state,
        }],
        "params": request.GET,
    }, request=request)


def waited_days(moment, now):
    """Calendar days in Kazakhstan: work sent yesterday evening has waited a day this morning."""
    return (now.astimezone(LOCAL_TIME).date() - moment.astimezone(LOCAL_TIME).date()).days


def waited_label(days):
    if days < 1:
        return _("sent today")
    return ngettext("waiting {count} day", "waiting {count} days", days).format(count=days)


def staff_score_label(score, points):
    """A grade that only counts once somebody with the course's Admin role approves it."""
    if score is None:
        return ""
    if points:
        return _("grade {score} of {points}, a course admin has to approve it").format(score=score, points=points)
    return _("grade {score}, a course admin has to approve it").format(score=score)


def assignment_url(course_key, usage_key):
    """The assignment in the course, where staff open the grading screen."""
    try:
        return reverse("jump_to", kwargs={"course_id": course_key, "location": usage_key})
    except NoReverseMatch:
        return ""


def filter_link(request, **changes):
    """This page with the same filters, some of them changed (None removes one)."""
    params = request.GET.copy()
    for name, value in changes.items():
        if value is None:
            params.pop(name, None)
        else:
            params[name] = value
    params.pop("page", None)
    return "?" + params.urlencode()


def course_link(request, course_key):
    return filter_link(request, course=course_key)


def state_link(request, state):
    """This page with the same filters, narrowed to one state."""
    params = request.GET.copy()
    params["state"] = state
    params.pop("page", None)
    return "?" + params.urlencode()


def payer(user):
    name = getattr(getattr(user, "profile", None), "name", "") or ""
    return {"name": name or user.username, "username": user.username, "email": user.email}


def size_label(size):
    if size >= 1024 * 1024:
        return _("{size} MB").format(size=f"{size / 1024 / 1024:.1f}")
    return _("{size} KB").format(size=max(1, round(size / 1024)))

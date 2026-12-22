"""URLs for the course team's grading pages, mounted under /grading/."""
from django.conf import settings
from django.urls import path, re_path

from . import views

app_name = "ektu_grading"

urlpatterns = [
    path("", views.queue, name="queue"),
    path("menu/", views.menu, name="menu"),
    path("progress/", views.progress_overview, name="progress"),
    re_path(fr"^progress/{settings.COURSE_ID_PATTERN}/$", views.course_progress, name="course_progress"),
    path("<uuid:submission_uuid>/file/", views.submitted_file, name="file"),
    path("<uuid:submission_uuid>/grade/", views.grade, name="grade"),
]

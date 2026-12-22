"""URLs for the course team's grading page, mounted under /grading/."""
from django.urls import path

from . import views

app_name = "ektu_grading"

urlpatterns = [
    path("", views.queue, name="queue"),
    path("menu/", views.menu, name="menu"),
    path("<uuid:submission_uuid>/file/", views.submitted_file, name="file"),
    path("<uuid:submission_uuid>/grade/", views.grade, name="grade"),
]

"""
App configuration.

Registered through the ``lms.djangoapp`` entry point in setup.py, so the LMS
mounts the URLs by itself.
"""
from django.apps import AppConfig


class EktuGradingConfig(AppConfig):
    name = "lms.djangoapps.ektu_grading"
    label = "ektu_grading"
    verbose_name = "EKTU grading for course teams"

    plugin_app = {
        "url_config": {
            "lms.djangoapp": {
                "namespace": "ektu_grading",
                "regex": r"^grading/",
                "relative_path": "urls",
            },
        },
    }

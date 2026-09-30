"""Celery application for HeartAnchor."""

from __future__ import annotations

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "heart_anchor.settings")

app = Celery("heart_anchor")

# Every CELERY_* setting in heart_anchor.settings configures this app.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Finds a tasks.py in each installed app.
app.autodiscover_tasks()

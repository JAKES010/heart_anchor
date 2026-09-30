"""WSGI entry point for HeartAnchor."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Keep `gunicorn heart_anchor.wsgi:application` working from the repo root
# without requiring PYTHONPATH to be set by hand.
SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "heart_anchor.settings")

from django.core.wsgi import get_wsgi_application  # noqa: E402

application = get_wsgi_application()

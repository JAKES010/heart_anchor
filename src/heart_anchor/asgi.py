"""ASGI entry point for HeartAnchor."""

from __future__ import annotations

import os
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "heart_anchor.settings")

from django.core.asgi import get_asgi_application  # noqa: E402

application = get_asgi_application()

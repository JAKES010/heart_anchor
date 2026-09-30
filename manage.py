#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> None:
    # The Django project lives at src/heart_anchor, with apps as siblings in src/.
    src_dir = Path(__file__).resolve().parent / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "heart_anchor.settings")

    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:  # pragma: no cover - environment problem, not logic
        raise ImportError(
            "Couldn't import Django. Is it installed and is your virtualenv active? "
            "Try: uv sync"
        ) from exc

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()

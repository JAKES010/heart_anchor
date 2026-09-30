"""
Test discovery for a `src/`-layout project.

Django's default runner discovers from the working directory, which is the
repository root - and there are no tests there, because every app lives under
`src/`. `manage.py test` therefore exits reporting "0 tests" and a green run
that proves nothing.

Pointing the runner at `src/` makes the bare command find the suite. The
top-level directory has to be `src/` as well, so that `accounts`, `aid` and
`notifications` are importable as top-level packages the way `manage.py`
already imports them.
"""

from __future__ import annotations

from pathlib import Path

from django.test.runner import DiscoverRunner

SRC_DIR = Path(__file__).resolve().parents[1]


class HeartAnchorTestRunner(DiscoverRunner):
    def __init__(self, *args, **kwargs):
        # `top_level`, not `top_level_dir` - the latter is only passed through
        # to unittest's discovery inside `build_suite`.
        kwargs.setdefault("top_level", str(SRC_DIR))
        super().__init__(*args, **kwargs)

    def build_suite(self, test_labels=None, **kwargs):
        # The default label is ".", i.e. the repository root. Point it at src/
        # instead, while still honouring labels the caller names explicitly
        # (e.g. `manage.py test aid`).
        return super().build_suite(test_labels or [str(SRC_DIR)], **kwargs)

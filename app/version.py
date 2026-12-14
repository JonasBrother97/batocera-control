"""Single source of truth for the app version (CI can override)."""

from __future__ import annotations

import os

VERSION = os.environ.get("APP_VERSION", "0.1.0")

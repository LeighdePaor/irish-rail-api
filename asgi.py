"""Azure App Service / gunicorn entrypoint: exposes `app` from irish_rail_api.app."""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from irish_rail_api.app import app  # noqa: E402

__all__ = ["app"]

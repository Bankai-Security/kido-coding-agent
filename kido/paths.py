"""Where Kido keeps local state. ``KIDO_STATE_DIR`` moves all of it, which
lets a service or container give each deployment its own isolated store."""

import os
import tempfile
from pathlib import Path


def state_dir(kind):
    override = os.getenv("KIDO_STATE_DIR")
    if override:
        path = Path(override) / kind
    elif kind == "repository-index":
        path = Path(tempfile.gettempdir()) / "kido-repository-index"
    else:
        path = Path(os.getenv("LOCALAPPDATA", Path.home())) / "Kido" / ("" if kind == "sessions" else kind)
    path.mkdir(parents=True, exist_ok=True)
    return path

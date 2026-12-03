# SPDX-License-Identifier: Apache-2.0
"""Read translate.env into os.environ without overwriting a real variable.

The same file is sourced by the start scripts, so it has to stay plain
`KEY=value` shell. Anything a shell would reject here would break those.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

DEFAULT_NAME = "translate.env"


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def load(path: Optional[str] = None) -> Optional[Path]:
    """Load ``translate.env`` if it exists. Returns the file actually read.

    An exported variable wins: the file is a convenience for the common case,
    never an override of what the operator typed on the command line.
    """
    target = Path(path) if path else repo_root() / DEFAULT_NAME
    if not target.is_file():
        return None
    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)
    return target

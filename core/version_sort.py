"""Shared SemVer-aware ordering for release tags and bundle filenames.

Used by the Gitea/Forgejo release fetcher (and, through it, artifact
sync) to pick the newest release/asset. Note this intentionally
differs from ``auto_update_config._parse_version_key``: that helper
orders patches-list *targets* for config pinning, where a plain
release must outrank the same version carrying a build suffix,
while release selection here treats a suffixed build as newer than
the bare version.
"""

from __future__ import annotations

import re
from typing import Any

VERSION_HEAD_RE = re.compile(r"^(\d+(?:\.\d+)*)(.*)$")
VERSION_SPLIT_RE = re.compile(r"[._+-]+")
PRE_STAGE_RANKS = {
    "dev": 0,
    "alpha": 1,
    "pre": 2,
    "preview": 2,
    "beta": 3,
    "experimental": 3,
    "exp": 3,
    "rc": 4,
}


def version_key(value: str) -> tuple[Any, ...]:
    """Return a SemVer-aware sortable key for tags such as v2.13.0-experimental.6."""
    cleaned = value.strip().lstrip("vV").split("+", 1)[0]
    match = VERSION_HEAD_RE.match(cleaned)
    if match:
        base_str, suffix = match.group(1), match.group(2)
        base_nums = tuple(int(part) for part in base_str.split("."))
    else:
        base_nums = ()
        suffix = cleaned

    suffix_clean = suffix.lstrip("._-")
    if not suffix_clean:
        return (base_nums, 1, ())

    tokens: list[tuple[int, int, str]] = []
    has_prerelease_stage = False
    for part in VERSION_SPLIT_RE.split(suffix_clean):
        if not part:
            continue
        if part.isdigit():
            tokens.append((0, int(part), ""))
            continue
        lower = part.lower()
        if lower in PRE_STAGE_RANKS:
            has_prerelease_stage = True
            tokens.append((1, PRE_STAGE_RANKS[lower], lower))
        else:
            tokens.append((1, 5, lower))

    is_stable = 0 if has_prerelease_stage else 1
    return (base_nums, is_stable, tuple(tokens))

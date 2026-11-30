"""Centralized HuggingFace source-vault defaults and environment overrides."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

DEFAULT_HF_SOURCE_USER = "chihafuyu"
DEFAULT_HF_SOURCE_ARCHIVE = "ZeNiX"
DEFAULT_HF_SOURCE_DATASET_ENV = "HF_SOURCE_DATASET_ID"
DEFAULT_HF_SOURCE_USER_ENV = "HF_SOURCE_USER"
DEFAULT_HF_SOURCE_ARCHIVE_ENV = "HF_SOURCE_ARCHIVE_ID"

HF_REPO_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*\Z"
)


def _split_valid_dataset_id(value: str) -> tuple[str, str] | None:
    """Splits a validated ``owner/dataset`` repository ID, or returns ``None``."""
    cleaned = value.strip()
    if not HF_REPO_RE.fullmatch(cleaned):
        return None
    owner, repo = cleaned.split("/", 1)
    return owner, repo


def default_hf_user(env: Mapping[str, str] | None = None) -> str:
    """Returns the default HuggingFace namespace/owner for source vaults."""
    source_env = os.environ if env is None else env
    parts = _split_valid_dataset_id(
        source_env.get(DEFAULT_HF_SOURCE_DATASET_ENV) or ""
    )
    if parts is not None:
        return parts[0]
    explicit_user = (source_env.get(DEFAULT_HF_SOURCE_USER_ENV) or "").strip()
    return explicit_user or DEFAULT_HF_SOURCE_USER


def default_hf_archive_id(env: Mapping[str, str] | None = None) -> str:
    """Returns the default HuggingFace dataset/archive name for source vaults."""
    source_env = os.environ if env is None else env
    parts = _split_valid_dataset_id(
        source_env.get(DEFAULT_HF_SOURCE_DATASET_ENV) or ""
    )
    if parts is not None:
        return parts[1]
    explicit_archive = (
        source_env.get(DEFAULT_HF_SOURCE_ARCHIVE_ENV) or ""
    ).strip()
    return explicit_archive or DEFAULT_HF_SOURCE_ARCHIVE


def default_hf_dataset(env: Mapping[str, str] | None = None) -> str:
    """Returns the default ``owner/dataset`` repository ID for the source vault."""
    source_env = os.environ if env is None else env
    return (
        f"{default_hf_user(source_env)}/{default_hf_archive_id(source_env)}"
    )


def resolve_source_dataset_id(
    app_data: Mapping[str, Any] | None = None,
    *,
    override: str = "",
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolves the source-vault ``owner/dataset`` ID for an app or override."""
    explicit_override = override.strip()
    if explicit_override:
        return explicit_override

    data = app_data or {}
    explicit_repo = str(data.get("hf_repo") or "").strip()
    if explicit_repo:
        return explicit_repo

    archive_id = str(data.get("archive_id") or "").strip()
    if not archive_id:
        return None

    source_env = os.environ if env is None else env
    env_dataset = (source_env.get(DEFAULT_HF_SOURCE_DATASET_ENV) or "").strip()
    if env_dataset:
        return env_dataset

    hf_user = str(data.get("hf_user") or "").strip() or default_hf_user(
        source_env
    )
    return f"{hf_user}/{archive_id}"

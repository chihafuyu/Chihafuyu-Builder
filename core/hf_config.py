"""Centralized HuggingFace source-vault defaults and environment overrides."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

DEFAULT_HF_SOURCE_USER = "chihafuyu"
DEFAULT_HF_SOURCE_ARCHIVE = "ZeNiX"
DEFAULT_HF_SOURCE_DATASET_ENV = "HF_SOURCE_DATASET_ID"
DEFAULT_HF_SOURCE_USER_ENV = "HF_SOURCE_USER"
DEFAULT_HF_SOURCE_ARCHIVE_ENV = "HF_SOURCE_ARCHIVE_ID"


def default_hf_user(env: Mapping[str, str] | None = None) -> str:
    """Returns the default HuggingFace namespace/owner for source vaults."""
    source_env = os.environ if env is None else env
    explicit_dataset = (
        source_env.get(DEFAULT_HF_SOURCE_DATASET_ENV) or ""
    ).strip()
    if "/" in explicit_dataset:
        owner = explicit_dataset.split("/", 1)[0].strip()
        if owner:
            return owner
    explicit_user = (source_env.get(DEFAULT_HF_SOURCE_USER_ENV) or "").strip()
    return explicit_user or DEFAULT_HF_SOURCE_USER


def default_hf_archive_id(env: Mapping[str, str] | None = None) -> str:
    """Returns the default HuggingFace dataset/archive name for source vaults."""
    source_env = os.environ if env is None else env
    explicit_dataset = (
        source_env.get(DEFAULT_HF_SOURCE_DATASET_ENV) or ""
    ).strip()
    if "/" in explicit_dataset:
        repo = explicit_dataset.split("/", 1)[1].strip()
        if repo:
            return repo
    explicit_archive = (
        source_env.get(DEFAULT_HF_SOURCE_ARCHIVE_ENV) or ""
    ).strip()
    return explicit_archive or DEFAULT_HF_SOURCE_ARCHIVE


def default_hf_dataset(env: Mapping[str, str] | None = None) -> str:
    """Returns the default ``owner/dataset`` repository ID for the source vault."""
    source_env = os.environ if env is None else env
    explicit_dataset = (
        source_env.get(DEFAULT_HF_SOURCE_DATASET_ENV) or ""
    ).strip()
    if explicit_dataset:
        return explicit_dataset
    return f"{default_hf_user(source_env)}/{default_hf_archive_id(source_env)}"


def resolve_source_dataset_id(
    app_data: Mapping[str, Any] | None = None,
    *,
    override: str = "",
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolves the source-vault ``owner/dataset`` ID for an app or override."""
    source_env = os.environ if env is None else env
    explicit_override = (
        override.strip()
        or (source_env.get(DEFAULT_HF_SOURCE_DATASET_ENV) or "").strip()
    )
    if explicit_override:
        return explicit_override

    data = app_data or {}
    explicit_repo = str(data.get("hf_repo") or "").strip()
    if explicit_repo:
        return explicit_repo
    archive_id = str(data.get("archive_id") or "").strip()
    if not archive_id:
        return None
    hf_user = str(data.get("hf_user") or "").strip() or default_hf_user(
        source_env
    )
    return f"{hf_user}/{archive_id}"

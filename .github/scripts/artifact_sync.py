"""Fetch ecosystem patch bundles (.mpp), morphe-desktop, and MicroG-RE to HuggingFace.

Reads ecosystem repositories from ``repo_map.json`` (supporting GitHub,
Gitea/Forgejo, and repo-level fallback mirrors) alongside ``MorpheApp/morphe-desktop``
and ``MorpheApp/MicroG-RE``. Resolves both the latest published stable release
and the latest published dev/experimental pre-release for each source, verifies
downloaded archives, uploads them under ``Patches/<name>/`` in the configured
HuggingFace dataset (env ``HF_SOURCE_DATASET_ID``), and prunes older versions
of the same source/track only after replacement uploads succeed.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
try:
    from core.hf_config import (
        DEFAULT_HF_SOURCE_DATASET_ENV as DEFAULT_HF_DATASET_ENV,
        HF_REPO_RE,
        default_hf_dataset,
    )
    from core.repo_url import RepoRef, parse_repo_url
    from core.utils import _safe_filename
except ModuleNotFoundError:  # pragma: no cover - direct script execution fallback
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from core.hf_config import (
        DEFAULT_HF_SOURCE_DATASET_ENV as DEFAULT_HF_DATASET_ENV,
        HF_REPO_RE,
        default_hf_dataset,
    )
    from core.repo_url import RepoRef, parse_repo_url
    from core.utils import _safe_filename

try:
    from huggingface_hub import (
        CommitOperationAdd as _CommitOperationAdd,
        CommitOperationDelete as _CommitOperationDelete,
        HfApi as _HfApi,
        hf_hub_download as _hf_hub_download,
    )
    HF_AVAILABLE = True
except ImportError:  # pragma: no cover - local download-only installs
    _CommitOperationAdd = None
    _CommitOperationDelete = None
    _HfApi = None
    _hf_hub_download = None
    HF_AVAILABLE = False


REPO_MAP_PATH = REPO_ROOT / "repo_map.json"
ROOT_PREFIX = "Patches"
MANIFEST_PATH = f"{ROOT_PREFIX}/artifacts_manifest.json"

ECOSYSTEM_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
TRACKS = ("stable", "dev")
MAX_GITHUB_PAGES = 5
REQUEST_TIMEOUT = 30
UPLOAD_BATCH_FILES = 20
UPLOAD_BATCH_BYTES = 1536 * 1024 * 1024
DEFAULT_MAX_RUNTIME_SECONDS = 3600

COMPANION_TOOLS: dict[str, dict[str, str]] = {
    "morphe-desktop": {
        "name": "morphe-desktop",
        "repo_url": "MorpheApp/morphe-desktop",
        "asset_mode": "jar",
    },
    "MicroG-RE": {
        "name": "MicroG-RE",
        "repo_url": "MorpheApp/MicroG-RE",
        "asset_mode": "apk_all",
    },
}


class ConfigError(RuntimeError):
    """Raised when configuration or credentials cannot be used safely."""


@dataclass(frozen=True)
class SourceTarget:
    """One ecosystem or companion tool whose releases should be synced."""

    group: str
    kind: str
    name: str
    folder: str
    repos: tuple[RepoRef, ...]
    asset_mode: str
    is_aggregate: bool = False


@dataclass(frozen=True)
class SelectedAsset:
    """Metadata for a downloadable release asset."""

    name: str
    download_url: str
    size: int = 0
    sha256: str = ""


@dataclass(frozen=True)
class TrackRelease:
    """Resolved release for one source and track."""

    track: str
    tag: str
    repo_url: str
    forge: str
    published_at: str
    assets: tuple[SelectedAsset, ...]
    body: str = ""


@dataclass(frozen=True)
class PlannedFile:
    """One asset mapped to its destination path inside the HuggingFace dataset."""

    asset: SelectedAsset
    path_in_repo: str
    resolved_filename: str


@dataclass(frozen=True)
class PendingArtifact:
    """Staged verified artifact queued for HuggingFace upload."""

    group: str
    track: str
    tag: str
    path_in_repo: str
    local_path: str
    size: int
    metadata: dict[str, Any]


@dataclass
class TrackOutcome:
    """Execution record for one (target, track) pair."""

    track: str
    status: str
    tag: str = ""
    repo_url: str = ""
    files: list[str] = field(default_factory=list)
    uploaded: int = 0
    skipped: int = 0
    pruned: int = 0
    error: str = ""


def _load_gitea_helper() -> Any:
    """Dynamically loads `.github/scripts/fetch_gitea_release.py` helpers."""
    helper_path = REPO_ROOT / ".github" / "scripts" / "fetch_gitea_release.py"
    spec = importlib.util.spec_from_file_location(
        "builder_fetch_gitea_release", helper_path
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load release helper from {helper_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_GITEA_FETCH = _load_gitea_helper()


def _utc_now() -> str:
    """Returns an ISO-8601 UTC timestamp with second precision."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_csv(raw_value: str) -> list[str]:
    """Splits a comma- or whitespace-delimited selector list cleanly."""
    if not raw_value:
        return []
    return [
        token.strip()
        for token in re.split(r"[\s,]+", raw_value.strip())
        if token.strip()
    ]


def resolve_hf_dataset(cli_value: str = "") -> str:
    """Resolves and validates the target HuggingFace dataset repository."""
    candidate = (
        cli_value.strip()
        or (os.environ.get(DEFAULT_HF_DATASET_ENV) or "").strip()
        or default_hf_dataset()
    )
    if not HF_REPO_RE.fullmatch(candidate):
        raise ConfigError(
            f"Invalid HuggingFace dataset ID {candidate!r}; "
            "expected 'owner/dataset'."
        )
    return candidate


def resolve_hf_token(cli_value: str = "") -> str:
    """Returns the configured HuggingFace token, preferring source credentials."""
    return (
        cli_value.strip()
        or os.environ.get("HF_SOURCE_TOKEN", "").strip()
        or os.environ.get("HF_TOKEN", "").strip()
    )


def _is_raw_file_url(raw_url: str) -> bool:
    """True when a URL points directly to a raw file rather than a repository."""
    lowered = raw_url.strip().casefold()
    parsed = urlparse(lowered)
    path = parsed.path
    if "/-/raw/" in path or "/raw/" in path:
        return True
    return path.endswith((".json", ".toml", ".mpp", ".txt", ".yml", ".yaml"))


def _parse_repo_candidates(
    primary_url: str, fallback_urls: Any
) -> tuple[RepoRef, ...]:
    """Parses primary and repository-level fallback URLs into RepoRef entries."""
    refs: list[RepoRef] = []
    seen_urls: set[str] = set()

    raw_candidates: list[str] = []
    if primary_url:
        raw_candidates.append(primary_url)
    if isinstance(fallback_urls, str):
        raw_candidates.append(fallback_urls)
    elif isinstance(fallback_urls, list):
        raw_candidates.extend(
            item for item in fallback_urls if isinstance(item, str)
        )

    for raw in raw_candidates:
        cleaned = raw.strip()
        if not cleaned or _is_raw_file_url(cleaned):
            continue
        try:
            ref = parse_repo_url(cleaned)
        except ValueError as err:
            print(f"[WARN] Ignoring invalid fallback repository {cleaned!r}: {err}")
            continue
        key = ref.url.casefold()
        if key not in seen_urls:
            seen_urls.add(key)
            refs.append(ref)

    return tuple(refs)


def _build_single_ecosystem_target(
    name: str, info: Any, repo_map_name: str
) -> SourceTarget:
    """Validates and constructs one non-aggregate SourceTarget entry."""
    if not isinstance(info, dict):
        raise ConfigError(
            f"Invalid {repo_map_name} entry for ecosystem {name!r}."
        )
    if not ECOSYSTEM_NAME_RE.fullmatch(name):
        raise ConfigError(f"Unsafe ecosystem folder name {name!r}.")
    repo_url = str(info.get("repo_url") or "").strip()
    if not repo_url:
        raise ConfigError(f"Ecosystem {name!r} is missing 'repo_url'.")
    repos = _parse_repo_candidates(repo_url, info.get("fallback_urls"))
    if not repos:
        raise ConfigError(
            f"Ecosystem {name!r} resolved no valid repository URLs."
        )
    return SourceTarget(
        group=f"ecosystem:{name}",
        kind="ecosystem",
        name=name,
        folder=f"{ROOT_PREFIX}/{name}",
        repos=repos,
        asset_mode="mpp",
        is_aggregate=bool(info.get("aggregate_repos")),
    )


def _expand_aggregate_targets(
    parent_name: str,
    info: dict[str, Any],
    repo_map: dict[str, Any],
    by_primary_repo: dict[str, str],
    repo_map_name: str,
) -> list[SourceTarget]:
    """Expands an `aggregate_repos` meta-entry into concrete child targets."""
    if not ECOSYSTEM_NAME_RE.fullmatch(parent_name):
        raise ConfigError(f"Unsafe ecosystem folder name {parent_name!r}.")
    raw_children = info.get("aggregate_repos") or []
    if not isinstance(raw_children, list):
        raise ConfigError(
            f"Invalid 'aggregate_repos' list for ecosystem {parent_name!r}."
        )

    children: list[SourceTarget] = []
    for raw_child in raw_children:
        if not isinstance(raw_child, str) or not raw_child.strip():
            continue
        try:
            child_ref = parse_repo_url(raw_child)
        except ValueError as err:
            print(
                f"[WARN] {parent_name}: ignoring invalid aggregate repo "
                f"{raw_child!r}: {err}"
            )
            continue
        matched_key = by_primary_repo.get(child_ref.url.casefold())
        if matched_key is not None:
            children.append(
                _build_single_ecosystem_target(
                    matched_key, repo_map[matched_key], repo_map_name
                )
            )
        else:
            child_slug = _safe_filename(child_ref.repo)
            children.append(
                SourceTarget(
                    group=f"ecosystem:{parent_name}/{child_slug}",
                    kind="ecosystem",
                    name=child_slug,
                    folder=f"{ROOT_PREFIX}/{parent_name}/{child_slug}",
                    repos=(child_ref,),
                    asset_mode="mpp",
                    is_aggregate=False,
                )
            )
    return children


def build_ecosystem_targets(
    repo_map_path: Path = REPO_MAP_PATH,
    ecosystems_raw: str = "all",
) -> list[SourceTarget]:
    """Builds SourceTarget definitions from repo_map.json."""
    try:
        with open(repo_map_path, "r", encoding="utf-8") as handle:
            repo_map = json.load(handle)
    except (OSError, json.JSONDecodeError) as err:
        raise ConfigError(f"Failed to read {repo_map_path}: {err}") from err

    if not isinstance(repo_map, dict):
        raise ConfigError(f"{repo_map_path} must contain a JSON object.")

    tokens = _parse_csv(ecosystems_raw or "all")
    all_selected = not tokens or any(tok.casefold() == "all" for tok in tokens)
    if not tokens or any(tok.casefold() in ("none", "false", "skip") for tok in tokens):
        if tokens and not all_selected:
            return []

    by_casefold = {str(name).casefold(): str(name) for name in repo_map}
    by_primary_repo: dict[str, str] = {}
    for entry_name, entry_info in repo_map.items():
        if not isinstance(entry_info, dict) or entry_info.get("aggregate_repos"):
            continue
        raw_url = str(entry_info.get("repo_url") or "").strip()
        if not raw_url:
            continue
        try:
            by_primary_repo[parse_repo_url(raw_url).url.casefold()] = str(
                entry_name
            )
        except ValueError:
            continue

    if all_selected:
        selected_names = list(repo_map.keys())
    else:
        selected_names = []
        seen: set[str] = set()
        for token in tokens:
            canonical = by_casefold.get(token.casefold())
            if canonical is None:
                raise ConfigError(
                    f"Unknown ecosystem {token!r} (not present in {repo_map_path.name})."
                )
            if canonical not in seen:
                seen.add(canonical)
                selected_names.append(canonical)

    targets: list[SourceTarget] = []
    seen_groups: set[str] = set()

    def _append_unique(target: SourceTarget) -> None:
        if target.group not in seen_groups:
            seen_groups.add(target.group)
            targets.append(target)

    for name in selected_names:
        info = repo_map.get(name)
        if not isinstance(info, dict):
            raise ConfigError(f"Invalid repo_map entry for ecosystem {name!r}.")
        if info.get("aggregate_repos"):
            expanded = _expand_aggregate_targets(
                name, info, repo_map, by_primary_repo, repo_map_path.name
            )
            if expanded:
                for child_target in expanded:
                    _append_unique(child_target)
                continue
        _append_unique(
            _build_single_ecosystem_target(name, info, repo_map_path.name)
        )
    return targets


def build_tool_targets(tools_raw: str = "all") -> list[SourceTarget]:
    """Builds SourceTarget definitions for Morphe companion tools."""
    tokens = _parse_csv(tools_raw or "all")
    if tokens and any(tok.casefold() in ("none", "false", "skip") for tok in tokens):
        return []

    all_selected = not tokens or any(tok.casefold() == "all" for tok in tokens)
    by_casefold = {key.casefold(): key for key in COMPANION_TOOLS}

    if all_selected:
        selected_keys = list(COMPANION_TOOLS.keys())
    else:
        selected_keys = []
        seen: set[str] = set()
        for token in tokens:
            canonical = by_casefold.get(token.casefold())
            if canonical is None:
                raise ConfigError(
                    f"Unknown tool {token!r}; expected one of: "
                    f"{', '.join(COMPANION_TOOLS)}."
                )
            if canonical not in seen:
                seen.add(canonical)
                selected_keys.append(canonical)

    targets: list[SourceTarget] = []
    for key in selected_keys:
        cfg = COMPANION_TOOLS[key]
        ref = parse_repo_url(cfg["repo_url"])
        targets.append(
            SourceTarget(
                group=f"tool:{key}",
                kind="tool",
                name=key,
                folder=f"{ROOT_PREFIX}/{key}",
                repos=(ref,),
                asset_mode=cfg["asset_mode"],
            )
        )
    return targets


def _extract_sha256_digest(asset: dict[str, Any]) -> str:
    """Extracts a lowercase SHA-256 hex digest when provided by the forge API."""
    digest = str(asset.get("digest") or "").strip()
    if digest.lower().startswith("sha256:"):
        candidate = digest.split(":", 1)[1].strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", candidate):
            return candidate
    return ""


def _valid_asset_url(url: str) -> str:
    """Validates an HTTPS release asset URL."""
    cleaned = str(url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return ""
    return cleaned


def _to_selected_asset(asset: dict[str, Any]) -> SelectedAsset | None:
    """Converts a release asset dict into a validated SelectedAsset."""
    name = _safe_filename(str(asset.get("name") or "").strip())
    url = _valid_asset_url(str(asset.get("browser_download_url") or ""))
    if not name or not url:
        return None
    try:
        size = int(asset.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return SelectedAsset(
        name=name,
        download_url=url,
        size=max(size, 0),
        sha256=_extract_sha256_digest(asset),
    )


def select_matching_assets(
    release: dict[str, Any], asset_mode: str
) -> list[SelectedAsset]:
    """Selects normalized release assets for the given target asset mode."""
    raw_assets = release.get("assets")
    if not isinstance(raw_assets, list):
        return []

    if asset_mode == "mpp":
        try:
            picked = _GITEA_FETCH.select_asset(release)
        except RuntimeError:
            return []
        converted = _to_selected_asset(picked)
        return [converted] if converted else []

    if asset_mode == "jar":
        jars: list[SelectedAsset] = []
        for raw in raw_assets:
            if not isinstance(raw, dict):
                continue
            item = _to_selected_asset(raw)
            if not item:
                continue
            lowered = item.name.casefold()
            if not lowered.endswith(".jar"):
                continue
            if lowered.endswith(("-sources.jar", "-javadoc.jar", "-plain.jar")):
                continue
            jars.append(item)
        if not jars:
            return []
        all_jars = [j for j in jars if j.name.casefold().endswith("-all.jar")]
        pool = all_jars if all_jars else jars
        best = max(
            pool,
            key=lambda item: (
                _GITEA_FETCH.version_key(item.name),
                item.size,
                item.name,
            ),
        )
        return [best]

    if asset_mode == "apk_all":
        apks: list[SelectedAsset] = []
        seen_names: set[str] = set()
        for raw in raw_assets:
            if not isinstance(raw, dict):
                continue
            item = _to_selected_asset(raw)
            if not item or not item.name.casefold().endswith(".apk"):
                continue
            key = item.name.casefold()
            if key not in seen_names:
                seen_names.add(key)
                apks.append(item)
        return sorted(apks, key=lambda item: item.name.casefold())

    raise ConfigError(f"Unsupported asset mode: {asset_mode!r}")


def pick_track_release(
    releases: list[dict[str, Any]],
    track: str,
    ref: RepoRef,
    asset_mode: str,
) -> TrackRelease | None:
    """Selects the latest published release for one track (`stable` or `dev`)."""
    if track not in TRACKS:
        raise ValueError(f"Unsupported track: {track!r}")

    want_prerelease = track == "dev"
    candidates: list[tuple[dict[str, Any], list[SelectedAsset]]] = []

    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        if bool(rel.get("prerelease")) != want_prerelease:
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if not tag:
            continue
        assets = select_matching_assets(rel, asset_mode)
        if assets:
            candidates.append((rel, assets))

    if not candidates:
        return None

    best_rel, best_assets = max(
        candidates,
        key=lambda entry: (
            _GITEA_FETCH.version_key(
                str(entry[0].get("tag_name") or "")
            ),
            str(
                entry[0].get("published_at")
                or entry[0].get("created_at")
                or ""
            ),
        ),
    )
    return TrackRelease(
        track=track,
        tag=str(best_rel["tag_name"]).strip(),
        repo_url=ref.url,
        forge=ref.forge,
        published_at=str(
            best_rel.get("published_at")
            or best_rel.get("created_at")
            or ""
        ),
        assets=tuple(best_assets),
        body=str(best_rel.get("body") or ""),
    )


def _github_headers(github_token: str = "") -> dict[str, str]:
    """Builds GitHub REST API request headers without leaking tokens offsite."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Chihafuyu-Builder/1.0",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    return headers


def _fetch_github_releases(
    session: requests.Session,
    ref: RepoRef,
    github_token: str = "",
) -> list[dict[str, Any]]:
    """Fetches GitHub releases plus `/releases/latest` for deep prerelease repos."""
    headers = _github_headers(github_token)
    base_url = f"https://api.github.com/repos/{ref.repo_path}/releases"
    releases: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    has_stable = False
    has_dev = False

    for page in range(1, MAX_GITHUB_PAGES + 1):
        resp = session.get(
            base_url,
            headers=headers,
            params={"per_page": 100, "page": page},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code == 403:
            remaining = resp.headers.get("X-RateLimit-Remaining", "")
            raise RuntimeError(
                f"GitHub API returned 403 for {ref.repo_path} "
                f"(rate_remaining={remaining!r}): {resp.text[:200]}"
            )
        if resp.status_code in (404, 451):
            raise RuntimeError(
                f"GitHub repository {ref.repo_path} unavailable ({resp.status_code})"
            )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list) or not payload:
            break

        for rel in payload:
            if not isinstance(rel, dict):
                continue
            rel_key = rel.get("id") or rel.get("tag_name")
            if rel_key not in seen_ids:
                seen_ids.add(rel_key)
                releases.append(rel)
            if not rel.get("draft"):
                if rel.get("prerelease"):
                    has_dev = True
                else:
                    has_stable = True

        if len(payload) < 100 or (has_stable and has_dev):
            break

    if not has_stable:
        latest_resp = session.get(
            f"{base_url}/latest", headers=headers, timeout=REQUEST_TIMEOUT
        )
        if latest_resp.status_code == 200:
            latest = latest_resp.json()
            if isinstance(latest, dict):
                rel_key = latest.get("id") or latest.get("tag_name")
                if rel_key not in seen_ids:
                    releases.append(latest)

    return releases


def _fetch_gitea_releases(
    session: requests.Session, ref: RepoRef
) -> list[dict[str, Any]]:
    """Fetches Gitea/Forgejo releases via `.github/scripts/fetch_gitea_release.py`."""
    api_base = f"https://{ref.host}/api/v1/repos/{ref.repo_path}"
    return _GITEA_FETCH.list_releases(session, api_base)


def fetch_repo_releases(
    session: requests.Session,
    ref: RepoRef,
    github_token: str = "",
) -> list[dict[str, Any]]:
    """Fetches release metadata from GitHub or Gitea/Forgejo."""
    if ref.forge == "github":
        return _fetch_github_releases(session, ref, github_token=github_token)
    return _fetch_gitea_releases(session, ref)


def resolve_target_tracks(
    session: requests.Session,
    target: SourceTarget,
    github_token: str = "",
) -> tuple[dict[str, TrackRelease], list[str]]:
    """Resolves `stable` and `dev` TrackReleases across primary + fallback repos."""
    errors: list[str] = []
    for ref in target.repos:
        try:
            releases = fetch_repo_releases(
                session, ref, github_token=github_token
            )
        except Exception as err:
            errors.append(f"{ref.url}: {err}")
            continue

        resolved: dict[str, TrackRelease] = {}
        for track in TRACKS:
            picked = pick_track_release(
                releases, track, ref, target.asset_mode
            )
            if picked is not None:
                resolved[track] = picked

        if resolved:
            return resolved, errors

        errors.append(
            f"{ref.url}: no matching {target.asset_mode} release assets found"
        )

    return {}, errors


def _inject_track_suffix(filename: str, track: str) -> str:
    """Appends `-<track>` cleanly before the file extension when names collide."""
    stem, ext = os.path.splitext(filename)
    if re.search(rf"(?:^|[-_.]){re.escape(track)}$", stem, re.IGNORECASE):
        return filename
    return f"{stem}-{track}{ext}"


def plan_target_files(
    target: SourceTarget,
    resolved: dict[str, TrackRelease],
) -> dict[str, list[PlannedFile]]:
    """Maps resolved track assets to collision-free destination paths in Patches/."""
    stable_names = {
        asset.name.casefold()
        for asset in (resolved.get("stable").assets if "stable" in resolved else ())
    }
    dev_names = {
        asset.name.casefold()
        for asset in (resolved.get("dev").assets if "dev" in resolved else ())
    }
    colliding = stable_names & dev_names

    planned: dict[str, list[PlannedFile]] = {}
    for track, rel in resolved.items():
        items: list[PlannedFile] = []
        used_paths: set[str] = set()
        for asset in rel.assets:
            filename = asset.name
            if filename.casefold() in colliding:
                filename = _inject_track_suffix(filename, track)
            filename = _safe_filename(filename)
            path_in_repo = f"{target.folder}/{filename}"
            if path_in_repo.casefold() in used_paths:
                stem, ext = os.path.splitext(filename)
                tag_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", rel.tag).strip("-")
                filename = _safe_filename(f"{stem}-{tag_slug}{ext}")
                path_in_repo = f"{target.folder}/{filename}"
            used_paths.add(path_in_repo.casefold())
            items.append(
                PlannedFile(
                    asset=asset,
                    path_in_repo=path_in_repo,
                    resolved_filename=filename,
                )
            )
        planned[track] = items
    return planned


def _sha256_file(path: str) -> str:
    """Computes the lowercase SHA-256 hex digest for a local file."""
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def verify_downloaded_artifact(
    path: str, asset: SelectedAsset, asset_mode: str
) -> tuple[int, str]:
    """Verifies archive integrity, expected byte size, and optional SHA-256."""
    if not os.path.isfile(path):
        raise RuntimeError(f"Downloaded file missing: {path}")

    actual_size = os.path.getsize(path)
    if actual_size <= 0:
        raise RuntimeError(f"Downloaded file {asset.name!r} is empty.")
    if asset.size > 0 and actual_size != asset.size:
        raise RuntimeError(
            f"Size mismatch for {asset.name!r}: expected {asset.size}, "
            f"got {actual_size}."
        )
    if asset_mode in ("mpp", "jar", "apk_all") and not zipfile.is_zipfile(path):
        raise RuntimeError(
            f"Downloaded artifact {asset.name!r} is not a valid ZIP/PK archive."
        )

    actual_sha = _sha256_file(path)
    if asset.sha256 and actual_sha != asset.sha256:
        raise RuntimeError(
            f"SHA-256 mismatch for {asset.name!r}: expected {asset.sha256}, "
            f"got {actual_sha}."
        )
    return actual_size, actual_sha


def download_release_asset(
    session: requests.Session,
    asset: SelectedAsset,
    dest_path: str,
    asset_mode: str,
) -> tuple[int, str]:
    """Downloads a single release asset over HTTPS and validates integrity."""
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    asset_dict = {
        "name": asset.name,
        "browser_download_url": asset.download_url,
        "size": asset.size,
    }
    _GITEA_FETCH.download_asset(session, asset_dict, dest_path)
    try:
        return verify_downloaded_artifact(dest_path, asset, asset_mode)
    except Exception:
        if os.path.exists(dest_path):
            os.remove(dest_path)
        raise


class ArtifactPublisher:
    """Manages HuggingFace uploads, manifest merging, and post-upload pruning."""

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        enabled: bool,
        prune_old_versions: bool,
        work_dir: Path,
    ):
        self.repo = repo
        self.token = token
        self.enabled = enabled and bool(token)
        self.prune_old_versions = prune_old_versions
        self.work_dir = work_dir
        self._api: Any = None
        self._remote_files: set[str] = set()
        self._manifest: dict[str, Any] = {
            "schema": 1,
            "repo": repo,
            "artifacts": {},
        }
        self._manifest_loaded = False
        self._manifest_dirty = False
        self._completed_tracks: list[tuple[str, str, set[str]]] = []
        self._group_active_paths: dict[str, set[str]] = {}
        self._pruned_by_track: dict[tuple[str, str], int] = {}
        self.pruned_paths: list[str] = []

    @property
    def active(self) -> bool:
        """True when remote HuggingFace operations are active."""
        return self.enabled

    def _get_api(self) -> Any:
        """Lazily creates the HuggingFace Hub API client."""
        if self._api is None:
            if not HF_AVAILABLE:
                raise ConfigError("huggingface_hub is not installed.")
            self._api = _HfApi(token=self.token)
        return self._api

    def prepare(self) -> bool:
        """Ensures the dataset exists and loads its file list + Patches manifest."""
        if not self.active:
            return True

        api = self._get_api()
        try:
            if not api.repo_exists(repo_id=self.repo, repo_type="dataset"):
                print(f"[INFO] Creating HuggingFace dataset: {self.repo}")
                api.create_repo(
                    repo_id=self.repo, repo_type="dataset", private=False
                )
            self._remote_files = set(
                api.list_repo_files(repo_id=self.repo, repo_type="dataset")
            )
        except Exception as err:
            print(f"[ERROR] Cannot prepare HuggingFace dataset {self.repo}: {err}")
            return False

        self._load_manifest()
        return True

    def _load_manifest(self) -> None:
        """Loads Patches/artifacts_manifest.json without touching root vault."""
        if MANIFEST_PATH not in self._remote_files:
            self._manifest_loaded = True
            return
        try:
            local_path = _hf_hub_download(
                repo_id=self.repo,
                filename=MANIFEST_PATH,
                repo_type="dataset",
                token=self.token,
                force_download=True,
            )
            with open(local_path, "r", encoding="utf-8") as handle:
                existing = json.load(handle)
            if (
                isinstance(existing, dict)
                and isinstance(existing.get("artifacts"), dict)
            ):
                self._manifest = existing
                self._manifest.setdefault("schema", 1)
                self._manifest["repo"] = self.repo
                self._manifest_loaded = True
            else:
                self._manifest_loaded = False
                print(
                    f"[WARN] {self.repo}: {MANIFEST_PATH} has unexpected shape; "
                    "pruning and manifest overwrite disabled."
                )
        except Exception as err:
            self._manifest_loaded = False
            print(
                f"[WARN] {self.repo}: could not read {MANIFEST_PATH}: {err}. "
                "Pruning and manifest overwrite disabled."
            )

    def register_group_paths(self, group: str, paths: set[str]) -> None:
        """Records currently active paths across tracks for a source group."""
        self._group_active_paths.setdefault(group, set()).update(paths)

    def is_track_synced(
        self,
        group: str,
        track: str,
        tag: str,
        planned_files: list[PlannedFile],
    ) -> bool:
        """True when every planned file is already live and matches metadata."""
        if not self.active or not planned_files:
            return False
        artifacts = self._manifest.get("artifacts", {})
        if not isinstance(artifacts, dict):
            return False

        for item in planned_files:
            if item.path_in_repo not in self._remote_files:
                return False
            meta = artifacts.get(item.path_in_repo)
            if not isinstance(meta, dict):
                return False
            if meta.get("group") != group or meta.get("track") != track:
                return False
            if meta.get("tag") != tag or meta.get("asset_name") != item.asset.name:
                return False
            if item.asset.size and meta.get("size") != item.asset.size:
                return False
            if item.asset.sha256 and meta.get("sha256") != item.asset.sha256:
                return False
        return True

    def mark_track_complete(
        self, group: str, track: str, expected_paths: set[str]
    ) -> None:
        """Marks a track complete so older versions can be safely pruned."""
        self._completed_tracks.append((group, track, set(expected_paths)))

    def pruned_count_for(self, group: str, track: str) -> int:
        """Returns how many older files were pruned for a `(group, track)`."""
        return self._pruned_by_track.get((group, track), 0)

    def publish_batch(self, records: list[PendingArtifact]) -> set[str]:
        """Uploads staged artifacts cleanly via HuggingFace create_commit."""
        if not self.active or not records:
            return set()

        api = self._get_api()
        operations = [
            _CommitOperationAdd(
                path_in_repo=rec.path_in_repo,
                path_or_fileobj=rec.local_path,
            )
            for rec in records
        ]
        try:
            api.create_commit(
                repo_id=self.repo,
                operations=operations,
                commit_message=(
                    f"chore(patches): sync {len(records)} ecosystem artifact(s)"
                ),
                repo_type="dataset",
            )
            uploaded = {rec.path_in_repo for rec in records}
        except Exception as err:
            print(
                f"[WARN] {self.repo}: batch commit failed ({err}); "
                "retrying individual uploads."
            )
            uploaded = set()
            for rec in records:
                try:
                    api.upload_file(
                        path_or_fileobj=rec.local_path,
                        path_in_repo=rec.path_in_repo,
                        repo_id=self.repo,
                        repo_type="dataset",
                        commit_message=(
                            f"chore(patches): sync {rec.path_in_repo}"
                        ),
                    )
                    uploaded.add(rec.path_in_repo)
                except Exception as file_err:
                    print(
                        f"[ERROR] {self.repo}: upload failed for "
                        f"{rec.path_in_repo}: {file_err}"
                    )

        if uploaded:
            self._remote_files.update(uploaded)
            artifacts = self._manifest.setdefault("artifacts", {})
            for rec in records:
                if rec.path_in_repo in uploaded:
                    artifacts[rec.path_in_repo] = rec.metadata
            self._manifest_dirty = True

        return uploaded

    def prune_superseded(self) -> list[str]:
        """Deletes old manifest-tracked artifacts strictly inside Patches/."""
        if (
            not self.active
            or not self.prune_old_versions
            or not self._manifest_loaded
        ):
            return []

        artifacts = self._manifest.get("artifacts", {})
        if not isinstance(artifacts, dict):
            return []

        to_delete: set[str] = set()
        for group, track, expected_paths in self._completed_tracks:
            if not expected_paths or not expected_paths.issubset(self._remote_files):
                continue
            protected = expected_paths | self._group_active_paths.get(
                group, set()
            )
            for remote_path, meta in list(artifacts.items()):
                if not remote_path.startswith(f"{ROOT_PREFIX}/"):
                    continue
                if remote_path == MANIFEST_PATH or remote_path in protected:
                    continue
                if remote_path not in self._remote_files:
                    continue
                if not isinstance(meta, dict):
                    continue
                if meta.get("group") == group and meta.get("track") == track:
                    to_delete.add(remote_path)

        if not to_delete:
            return []

        sorted_paths = sorted(to_delete)
        removed = self._delete_paths(sorted_paths)
        for path in removed:
            self._remote_files.discard(path)
            meta = artifacts.pop(path, None)
            if isinstance(meta, dict):
                self._pruned_by_track[
                    (str(meta.get("group") or ""), str(meta.get("track") or ""))
                ] = (
                    self._pruned_by_track.get(
                        (
                            str(meta.get("group") or ""),
                            str(meta.get("track") or ""),
                        ),
                        0,
                    )
                    + 1
                )
        if removed:
            self._manifest_dirty = True
            self.pruned_paths.extend(removed)
            print(
                f"[INFO] {self.repo}: pruned {len(removed)} older artifact(s) "
                f"from {ROOT_PREFIX}/."
            )
        return removed

    def _delete_paths(self, paths: list[str]) -> list[str]:
        """Deletes remote dataset files with batch commit + per-file fallback."""
        api = self._get_api()
        if _CommitOperationDelete is not None:
            try:
                api.create_commit(
                    repo_id=self.repo,
                    operations=[
                        _CommitOperationDelete(path_in_repo=path)
                        for path in paths
                    ],
                    commit_message=(
                        f"chore(patches): prune {len(paths)} superseded "
                        "artifact(s)"
                    ),
                    repo_type="dataset",
                )
                return list(paths)
            except Exception as err:
                print(
                    f"[WARN] {self.repo}: batch prune failed ({err}); "
                    "retrying per file."
                )

        deleted: list[str] = []
        for path in paths:
            try:
                api.delete_file(
                    path_in_repo=path,
                    repo_id=self.repo,
                    repo_type="dataset",
                    commit_message=f"chore(patches): prune {path}",
                )
                deleted.append(path)
            except Exception as err:
                print(f"[ERROR] {self.repo}: failed to prune {path}: {err}")
        return deleted

    def flush_manifest(self) -> None:
        """Uploads the updated Patches/artifacts_manifest.json when dirty."""
        if (
            not self.active
            or not self._manifest_dirty
            or not self._manifest_loaded
        ):
            return
        self._manifest["updated_at"] = _utc_now()
        manifest_dir = self.work_dir / "manifests"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        local_path = manifest_dir / "artifacts_manifest.json"
        try:
            with open(local_path, "w", encoding="utf-8") as handle:
                json.dump(self._manifest, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
            self._get_api().upload_file(
                path_or_fileobj=str(local_path),
                path_in_repo=MANIFEST_PATH,
                repo_id=self.repo,
                repo_type="dataset",
                commit_message="chore(patches): update artifacts manifest",
            )
            self._manifest_dirty = False
            print(f"[INFO] Updated {self.repo}/{MANIFEST_PATH}")
        except Exception as err:
            print(f"[ERROR] {self.repo}: failed to update {MANIFEST_PATH}: {err}")

    def _stage_changelog_file(self, path_in_repo: str, content: str) -> str | None:
        """Validates a changelog repo path and writes it to the staging dir.

        Returns the local path, or None when the path is invalid
        (traversal segments, absolute paths, backslashes) or the
        resolved staging file would escape the changelogs directory.
        """
        if (
            not path_in_repo
            or path_in_repo.startswith(("/", "\\"))
            or "\\" in path_in_repo
            or any(
                part in ("", ".", "..") for part in path_in_repo.split("/")
            )
        ):
            print(
                f"[ERROR] {self.repo}: refusing invalid changelog "
                f"path: {path_in_repo!r}"
            )
            return None
        local_dir = self.work_dir / "changelogs"
        local_dir.mkdir(parents=True, exist_ok=True)
        # Flatten both separators into one filename component, then
        # verify the resolved path still sits directly inside the
        # staging dir (guards degenerate names like ".." or ".").
        flattened = path_in_repo.replace("\\", "/").replace("/", "__")
        local_path = (local_dir / flattened).resolve()
        if local_path.parent != local_dir.resolve():
            print(
                f"[ERROR] {self.repo}: refusing changelog path "
                f"outside staging dir: {path_in_repo}"
            )
            return None
        try:
            with open(local_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except OSError as err:
            print(f"[ERROR] {self.repo}: failed to stage {path_in_repo}: {err}")
            return None
        return str(local_path)

    def changelog_needs_update(self, path_in_repo: str, content: str) -> bool:
        """Returns True when the remote changelog is missing or differs.

        Already-synced tracks compare against the remote content so
        upstream edits to a release body for an unchanged tag still
        refresh the mirrored changelog, without a commit when the
        content is identical.
        """
        if path_in_repo not in self._remote_files:
            return True
        try:
            remote_path = _hf_hub_download(
                repo_id=self.repo,
                filename=path_in_repo,
                repo_type="dataset",
                token=self.token,
            )
            with open(remote_path, encoding="utf-8") as handle:
                remote_content = handle.read()
        except Exception as err:
            print(
                f"[WARN] {self.repo}: could not fetch existing "
                f"{path_in_repo} ({type(err).__name__}); will re-upload."
            )
            return True
        if remote_content == content:
            print(
                f"[INFO] Skipping unchanged changelog {path_in_repo} "
                "(already in dataset)."
            )
            return False
        return True

    def publish_changelog(
        self,
        path_in_repo: str,
        content: str,
        commit_message: str,
        *,
        skip_if_present: bool = False,
    ) -> bool:
        """Uploads one generated markdown changelog file.

        Changelogs are deliberately not manifest-tracked: pruning only
        deletes manifest artifacts, so a changelog always reflects the
        latest mirrored release even after older assets are pruned.
        With ``skip_if_present``, an identical remote file is left
        untouched (used for already-synced tracks to avoid a commit
        per track on every run). Returns False when the path is
        invalid, uploads are inactive, or the upload fails.
        """
        if not self.active:
            return False
        if skip_if_present and not self.changelog_needs_update(
            path_in_repo, content
        ):
            return True
        local_path = self._stage_changelog_file(path_in_repo, content)
        if local_path is None:
            return False
        try:
            self._get_api().upload_file(
                path_or_fileobj=local_path,
                path_in_repo=path_in_repo,
                repo_id=self.repo,
                repo_type="dataset",
                commit_message=commit_message,
            )
        except Exception as err:
            print(f"[ERROR] {self.repo}: failed to upload {path_in_repo}: {err}")
            return False
        self._remote_files.add(path_in_repo)
        print(f"[INFO] Updated {self.repo}/{path_in_repo}")
        return True

    def publish_changelogs(self, uploads: list[tuple[str, str]]) -> int:
        """Uploads staged changelogs in one batched commit.

        Falls back to per-file uploads when the batch commit fails
        (mirroring publish_batch). Returns the failure count.
        """
        if not uploads:
            return 0
        if not self.active:
            return len(uploads)
        staged: list[tuple[str, str]] = []
        failures = 0
        for path_in_repo, content in uploads:
            local_path = self._stage_changelog_file(path_in_repo, content)
            if local_path is None:
                failures += 1
            else:
                staged.append((path_in_repo, local_path))
        if not staged:
            return failures
        try:
            api = self._get_api()
        except Exception as err:
            print(
                f"[ERROR] {self.repo}: cannot access HuggingFace API "
                f"({type(err).__name__}): {err}"
            )
            return failures + len(staged)
        uploaded: set[str] = set()
        try:
            if _CommitOperationAdd is None:
                raise RuntimeError("CommitOperationAdd unavailable")
            api.create_commit(
                repo_id=self.repo,
                operations=[
                    _CommitOperationAdd(
                        path_in_repo=path_in_repo,
                        path_or_fileobj=local_path,
                    )
                    for path_in_repo, local_path in staged
                ],
                commit_message=(
                    f"chore(patches): update {len(staged)} changelog file(s)"
                ),
                repo_type="dataset",
            )
            uploaded = {path_in_repo for path_in_repo, _ in staged}
        except Exception as err:
            print(
                f"[WARN] {self.repo}: batch changelog commit failed "
                f"({type(err).__name__}): {err}; retrying per file."
            )
            for path_in_repo, local_path in staged:
                try:
                    api.upload_file(
                        path_or_fileobj=local_path,
                        path_in_repo=path_in_repo,
                        repo_id=self.repo,
                        repo_type="dataset",
                        commit_message=(
                            f"chore(patches): update {path_in_repo}"
                        ),
                    )
                    uploaded.add(path_in_repo)
                except Exception as file_err:
                    failures += 1
                    print(
                        f"[ERROR] {self.repo}: failed to upload "
                        f"{path_in_repo}: {file_err}"
                    )
        self._remote_files.update(uploaded)
        if uploaded:
            print(
                f"[INFO] Updated {len(uploaded)} changelog file(s) "
                f"in {self.repo}."
            )
        return failures


def _changelog_entry(target: SourceTarget, track_rel: TrackRelease) -> str:
    """Formats one resolved release as a markdown changelog section."""
    normalized_body = (track_rel.body or "").replace("\r\n", "\n").replace(
        "\r", "\n"
    )
    body = normalized_body.strip() or "_No changelog provided._"
    asset_names = ", ".join(asset.name for asset in track_rel.assets) or "none"
    return "\n".join(
        [
            f"## {target.name} {track_rel.tag}",
            "",
            f"- Repository: {track_rel.repo_url}",
            f"- Published: {track_rel.published_at or 'unknown'}",
            f"- Track: {track_rel.track}",
            f"- Assets: {asset_names}",
            "",
            body,
        ]
    )


def _build_changelog_document(
    track: str, entries: list[str], generated_at: str
) -> str:
    """Builds the aggregated changelogs-<track>.md document for one run."""
    if not entries:
        return ""
    header = f"# Ecosystem Artifacts Changelogs ({track})\n\nGenerated: {generated_at}"
    return "\n\n---\n\n".join([header, *entries]) + "\n"


def _write_changelog_files(
    out_dir: Path, documents: dict[str, str], *, prune_stale: bool = True
) -> None:
    """Writes aggregated changelogs-<track>.md files into the output dir.

    Tracks absent from this run's documents have their stale local
    file removed (unless ``prune_stale`` is False, as on dry runs
    where deleting a previous run's preview would be surprising), so
    a reused out-dir never mixes runs.
    """
    for track in TRACKS:
        path = out_dir / f"changelogs-{track}.md"
        content = documents.get(track)
        if content:
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
            print(f"[INFO] Wrote {path}")
        elif prune_stale and path.exists():
            path.unlink()
            print(f"[INFO] Removed stale {path}")


def _build_metadata(
    target: SourceTarget,
    track_rel: TrackRelease,
    planned: PlannedFile,
    sha256: str,
    size: int,
) -> dict[str, Any]:
    """Constructs manifest metadata stored in Patches/artifacts_manifest.json."""
    return {
        "group": target.group,
        "kind": target.kind,
        "name": target.name,
        "track": track_rel.track,
        "tag": track_rel.tag,
        "asset_name": planned.asset.name,
        "filename": planned.resolved_filename,
        "path_in_repo": planned.path_in_repo,
        "sha256": sha256,
        "size": size,
        "repo_url": track_rel.repo_url,
        "forge": track_rel.forge,
        "published_at": track_rel.published_at,
        "synced_at": _utc_now(),
    }


def _stage_track_downloads(
    session: requests.Session,
    target: SourceTarget,
    track_rel: TrackRelease,
    planned_files: list[PlannedFile],
    work_dir: Path,
) -> list[PendingArtifact]:
    """Downloads and verifies all planned files for one (target, track)."""
    staged: list[PendingArtifact] = []
    for item in planned_files:
        dest = work_dir / target.name / track_rel.track / item.resolved_filename
        size, sha256 = download_release_asset(
            session, item.asset, str(dest), target.asset_mode
        )
        staged.append(
            PendingArtifact(
                group=target.group,
                track=track_rel.track,
                tag=track_rel.tag,
                path_in_repo=item.path_in_repo,
                local_path=str(dest),
                size=size,
                metadata=_build_metadata(target, track_rel, item, sha256, size),
            )
        )
    return staged


def _cleanup_records(records: list[PendingArtifact], keep_files: bool) -> None:
    """Removes locally staged files after upload unless keep_files is enabled."""
    if keep_files:
        return
    for rec in records:
        if os.path.exists(rec.local_path):
            try:
                os.remove(rec.local_path)
            except OSError:
                pass


def _flush_upload_queue(
    queue: list[PendingArtifact],
    track_expected: dict[tuple[str, str], set[str]],
    publisher: ArtifactPublisher,
    outcomes: dict[tuple[str, str], TrackOutcome],
    *,
    keep_files: bool,
) -> None:
    """Commits queued artifacts and marks fully uploaded tracks ready for pruning."""
    if not queue:
        return

    uploaded = publisher.publish_batch(queue)
    uploaded_by_track: dict[tuple[str, str], set[str]] = {}
    for rec in queue:
        key = (rec.group, rec.track)
        if rec.path_in_repo in uploaded:
            uploaded_by_track.setdefault(key, set()).add(rec.path_in_repo)
            outcomes[key].uploaded += 1
        else:
            outcomes[key].status = "upload_failed"
            outcomes[key].error = (
                outcomes[key].error or f"Failed to upload {rec.path_in_repo}"
            )

    for key, paths in uploaded_by_track.items():
        expected = track_expected.get(key, set())
        if expected and paths.issuperset(expected):
            outcomes[key].status = "uploaded"
            publisher.mark_track_complete(key[0], key[1], expected)
        elif expected:
            outcomes[key].status = "upload_failed"

    _cleanup_records(queue, keep_files)
    queue.clear()


def run_sync(args: argparse.Namespace) -> int:
    """Executes the full ecosystem + companion tool artifact sync pipeline."""
    hf_dataset = resolve_hf_dataset(args.hf_dataset)
    hf_token = resolve_hf_token(args.hf_token)
    github_token = (
        args.github_token.strip()
        or os.environ.get("GH_TOKEN", "").strip()
        or os.environ.get("GITHUB_TOKEN", "").strip()
    )

    targets = build_ecosystem_targets(REPO_MAP_PATH, args.ecosystems)
    targets.extend(build_tool_targets(args.tools))
    if not targets:
        raise ConfigError("No ecosystem or tool targets were selected.")

    upload_enabled = not args.dry_run and not args.no_upload
    if upload_enabled and not hf_token:
        raise ConfigError(
            "HF_SOURCE_TOKEN or HF_TOKEN is required unless --dry-run or "
            "--no-upload is set."
        )

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    max_runtime_seconds = max(0, int(args.max_runtime_minutes)) * 60
    start_ts = time.monotonic()

    upload_queue: list[PendingArtifact] = []
    queued_bytes = 0
    outcomes: dict[tuple[str, str], TrackOutcome] = {}
    track_expected: dict[tuple[str, str], set[str]] = {}
    resolved_releases: dict[tuple[str, str], tuple[SourceTarget, TrackRelease]] = {}
    changelog_documents: dict[str, str] = {}
    changelog_failures = 0
    source_rows: list[dict[str, Any]] = []
    pruned: list[str] = []
    had_failures = False

    def _write_summary_file() -> None:
        """Writes the JSON summary when one was requested."""
        if not args.summary_json:
            return
        summary = _build_summary(
            hf_dataset,
            args,
            source_rows,
            outcomes,
            pruned,
            changelog_failures=changelog_failures,
        )
        summary_path = Path(args.summary_json)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        with open(summary_path, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2, ensure_ascii=False)
            handle.write("\n")

    with contextlib.ExitStack() as stack:
        if args.keep_files:
            work_dir = out_dir
        else:
            temp_dir = stack.enter_context(
                tempfile.TemporaryDirectory(
                    prefix="artifact_sync_", dir=str(out_dir)
                )
            )
            work_dir = Path(temp_dir)

        publisher = ArtifactPublisher(
            hf_dataset,
            hf_token,
            enabled=upload_enabled,
            prune_old_versions=args.prune_old_versions,
            work_dir=work_dir,
        )
        if upload_enabled and not publisher.prepare():
            _write_summary_file()
            return 1

        session = stack.enter_context(requests.Session())
        session.headers.update({"User-Agent": "Chihafuyu-Builder/1.0"})

        try:
            for target in targets:
                if 0 < max_runtime_seconds <= (time.monotonic() - start_ts):
                    print(
                        "[WARN] Stopping cleanly because --max-runtime-minutes "
                        "was reached."
                    )
                    break

                resolved, errors = resolve_target_tracks(
                    session, target, github_token=github_token
                )
                if not resolved:
                    level = "INFO" if target.is_aggregate else "WARN"
                    detail = "; ".join(errors[-2:]) if errors else "no releases"
                    print(f"[{level}] {target.name}: skipped ({detail})")
                    if not target.is_aggregate:
                        had_failures = True
                    source_rows.append(
                        {
                            "name": target.name,
                            "kind": target.kind,
                            "folder": target.folder,
                            "tracks": {},
                            "error": detail,
                        }
                    )
                    continue

                planned_by_track = plan_target_files(target, resolved)
                all_target_paths = {
                    pf.path_in_repo
                    for plist in planned_by_track.values()
                    for pf in plist
                }
                publisher.register_group_paths(target.group, all_target_paths)

                row_tracks: dict[str, dict[str, Any]] = {}
                for track in TRACKS:
                    if track not in resolved:
                        continue
                    rel = resolved[track]
                    planned = planned_by_track[track]
                    expected_paths = {pf.path_in_repo for pf in planned}
                    key = (target.group, track)
                    track_expected[key] = expected_paths
                    resolved_releases[key] = (target, rel)

                    if args.dry_run:
                        outcome = TrackOutcome(
                            track=track,
                            status="dry_run",
                            tag=rel.tag,
                            repo_url=rel.repo_url,
                            files=[pf.path_in_repo for pf in planned],
                        )
                        outcomes[key] = outcome
                        print(
                            f"[DRY-RUN] {target.name} [{track}] {rel.tag} -> "
                            + ", ".join(outcome.files)
                        )
                        row_tracks[track] = _outcome_dict(outcome)
                        continue

                    if (
                        not args.force
                        and publisher.is_track_synced(
                            target.group, track, rel.tag, planned
                        )
                    ):
                        outcome = TrackOutcome(
                            track=track,
                            status="already_synced",
                            tag=rel.tag,
                            repo_url=rel.repo_url,
                            files=[pf.path_in_repo for pf in planned],
                            skipped=len(planned),
                        )
                        outcomes[key] = outcome
                        publisher.mark_track_complete(
                            target.group, track, expected_paths
                        )
                        print(
                            f"[SKIP] {target.name} [{track}] {rel.tag} "
                            "already synced in dataset."
                        )
                        row_tracks[track] = _outcome_dict(outcome)
                        continue

                    try:
                        records = _stage_track_downloads(
                            session, target, rel, planned, work_dir
                        )
                    except Exception as err:
                        had_failures = True
                        outcome = TrackOutcome(
                            track=track,
                            status="download_failed",
                            tag=rel.tag,
                            repo_url=rel.repo_url,
                            error=str(err),
                        )
                        outcomes[key] = outcome
                        print(
                            f"[ERROR] {target.name} [{track}] {rel.tag} "
                            f"download failed: {err}"
                        )
                        row_tracks[track] = _outcome_dict(outcome)
                        continue

                    if not upload_enabled:
                        outcome = TrackOutcome(
                            track=track,
                            status="downloaded_local",
                            tag=rel.tag,
                            repo_url=rel.repo_url,
                            files=[rec.path_in_repo for rec in records],
                        )
                        outcomes[key] = outcome
                        print(
                            f"[OK] {target.name} [{track}] {rel.tag} "
                            f"downloaded ({len(records)} file(s))."
                        )
                        row_tracks[track] = _outcome_dict(outcome)
                        continue

                    outcomes[key] = TrackOutcome(
                        track=track,
                        status="queued",
                        tag=rel.tag,
                        repo_url=rel.repo_url,
                        files=[rec.path_in_repo for rec in records],
                    )
                    upload_queue.extend(records)
                    queued_bytes += sum(rec.size for rec in records)
                    row_tracks[track] = _outcome_dict(outcomes[key])

                    if (
                        len(upload_queue) >= UPLOAD_BATCH_FILES
                        or queued_bytes >= UPLOAD_BATCH_BYTES
                    ):
                        _flush_upload_queue(
                            upload_queue,
                            track_expected,
                            publisher,
                            outcomes,
                            keep_files=args.keep_files,
                        )
                        queued_bytes = 0

                source_rows.append(
                    {
                        "name": target.name,
                        "kind": target.kind,
                        "folder": target.folder,
                        "tracks": row_tracks,
                        "error": "",
                    }
                )

            _flush_upload_queue(
                upload_queue,
                track_expected,
                publisher,
                outcomes,
                keep_files=args.keep_files,
            )
            pruned = publisher.prune_superseded()
            for row in source_rows:
                for track, tinfo in row["tracks"].items():
                    key = (f"{row['kind']}:{row['name']}", track)
                    if key in outcomes:
                        outcomes[key].pruned = publisher.pruned_count_for(*key)
                        tinfo.update(_outcome_dict(outcomes[key]))
                        if outcomes[key].status == "upload_failed":
                            had_failures = True

            # Changelogs mirror only tracks whose assets are actually
            # present in the dataset after this run (uploaded,
            # already synced, downloaded locally, or dry-run preview);
            # a failed track must not advertise a release that was
            # never mirrored.
            changelog_entries: dict[str, list[str]] = {
                track: [] for track in TRACKS
            }
            changelog_uploads: list[tuple[str, str]] = []
            for entry_key, (entry_target, entry_rel) in (
                resolved_releases.items()
            ):
                entry_outcome = outcomes.get(entry_key)
                if entry_outcome is None or entry_outcome.status not in (
                    "uploaded",
                    "already_synced",
                    "downloaded_local",
                    "dry_run",
                ):
                    continue
                entry = _changelog_entry(entry_target, entry_rel)
                changelog_entries[entry_rel.track].append(entry)
                if upload_enabled:
                    entry_content = entry + "\n"
                    entry_path = (
                        f"{entry_target.folder}/"
                        f"changelogs-{entry_rel.track}.md"
                    )
                    if entry_outcome.status == "already_synced" and (
                        not publisher.changelog_needs_update(
                            entry_path, entry_content
                        )
                    ):
                        continue
                    changelog_uploads.append((entry_path, entry_content))
            if upload_enabled and changelog_uploads:
                changelog_failures += publisher.publish_changelogs(
                    changelog_uploads
                )
                if changelog_failures:
                    had_failures = True
            generated_at = _utc_now()
            for entry_track, entries in changelog_entries.items():
                if entries:
                    changelog_documents[entry_track] = (
                        _build_changelog_document(
                            entry_track, entries, generated_at
                        )
                    )
        finally:
            publisher.flush_manifest()

    _write_changelog_files(
        out_dir, changelog_documents, prune_stale=not args.dry_run
    )
    _write_summary_file()

    if args.strict and had_failures:
        return 1
    return 0


def _outcome_dict(outcome: TrackOutcome) -> dict[str, Any]:
    """Serializes one TrackOutcome cleanly."""
    return {
        "track": outcome.track,
        "status": outcome.status,
        "tag": outcome.tag,
        "repo_url": outcome.repo_url,
        "files": list(outcome.files),
        "uploaded": outcome.uploaded,
        "skipped": outcome.skipped,
        "pruned": outcome.pruned,
        "error": outcome.error,
    }


def _build_summary(
    hf_dataset: str,
    args: argparse.Namespace,
    source_rows: list[dict[str, Any]],
    outcomes: dict[tuple[str, str], TrackOutcome],
    pruned: list[str],
    changelog_failures: int = 0,
) -> dict[str, Any]:
    """Builds the structured run summary written for GitHub Actions reporting."""
    return {
        "generated_at": _utc_now(),
        "dataset": hf_dataset,
        "dry_run": bool(args.dry_run),
        "no_upload": bool(args.no_upload),
        "counts": {
            "sources": len(source_rows),
            "uploaded_files": sum(o.uploaded for o in outcomes.values()),
            "skipped_files": sum(o.skipped for o in outcomes.values()),
            "pruned_files": len(pruned),
            "failed_tracks": sum(
                1
                for o in outcomes.values()
                if o.status in ("download_failed", "upload_failed")
            ),
            "changelog_failures": changelog_failures,
        },
        "pruned_paths": sorted(pruned),
        "sources": source_rows,
    }


def build_parser() -> argparse.ArgumentParser:
    """Builds the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Fetch stable and dev .mpp bundles, morphe-desktop, and MicroG-RE "
            "releases to HuggingFace."
        )
    )
    parser.add_argument(
        "--ecosystems",
        default="all",
        help="Comma-separated ecosystem names from repo_map.json, 'all', or 'none'.",
    )
    parser.add_argument(
        "--tools",
        default="all",
        help="Companion tools to include: 'all', 'none', or comma-separated names.",
    )
    parser.add_argument(
        "--hf-dataset",
        default="",
        help=(
            f"Override target HuggingFace dataset (default env "
            f"{DEFAULT_HF_DATASET_ENV} or {default_hf_dataset()})."
        ),
    )
    parser.add_argument(
        "--hf-token",
        default="",
        help="Optional HuggingFace write token (defaults to HF_SOURCE_TOKEN/HF_TOKEN).",
    )
    parser.add_argument(
        "--github-token",
        default="",
        help="Optional GitHub API token (defaults to GH_TOKEN/GITHUB_TOKEN).",
    )
    parser.add_argument(
        "--out-dir",
        default=".ecosystem_artifacts",
        help="Working directory for downloaded files (and manifests).",
    )
    parser.add_argument(
        "--summary-json",
        default="",
        help="Optional path to write a structured JSON run summary.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve releases and print planned dataset paths without downloads/uploads.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download and re-upload even when already synced.",
    )
    parser.add_argument(
        "--prune-old-versions",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Remove older manifest-tracked versions once new track uploads succeed.",
    )
    parser.add_argument(
        "--no-upload",
        action="store_true",
        help="Download and verify locally without uploading to HuggingFace.",
    )
    parser.add_argument(
        "--keep-files",
        action="store_true",
        help="Keep downloaded artifacts locally after upload finishes.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any non-aggregate ecosystem or tool fails.",
    )
    parser.add_argument(
        "--max-runtime-minutes",
        type=int,
        default=60,
        help="Stop gracefully after this many minutes (0 = unlimited).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run_sync(args)
    except ConfigError as err:
        print(f"[ERROR] {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

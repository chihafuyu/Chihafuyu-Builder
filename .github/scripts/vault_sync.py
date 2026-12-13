"""Fetch original app artifacts into the Builder HuggingFace source vault.

This is a manual, ecosystem-driven sync job. It reads only apps enabled in
``config/apps-<ecosystem>.toml``, resolves their target version from
``ecosystem/<ecosystem>.json``, downloads the original Play/APKMirror artifact,
verifies the embedded versionName, and uploads it under the exact filename that
Tier 0 expects.

Nothing here patches, signs, or renames a mismatched download. Remote
deletion is limited to superseded versions of the same package, and only after
a replacement upload succeeds. The vault is a separate dataset from the
patched-output uploads in ``.github/scripts/hf_upload.py``.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import tomllib
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
try:
    from core.apk_manifest import read_manifest_info, versions_match
    from core.context import Context, RateLimiter, vault_filename
    from core.hf_config import (
        DEFAULT_HF_SOURCE_DATASET_ENV as DEFAULT_HF_DATASET_ENV,
        HF_REPO_RE,
        resolve_source_dataset_id,
    )
    from core.utils import _safe_filename, get_scraper, sanitize_source_url, verify_file_hash
except ModuleNotFoundError:  # pragma: no cover - direct script execution fallback
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from core.apk_manifest import read_manifest_info, versions_match
    from core.context import Context, RateLimiter, vault_filename
    from core.hf_config import (
        DEFAULT_HF_SOURCE_DATASET_ENV as DEFAULT_HF_DATASET_ENV,
        HF_REPO_RE,
        resolve_source_dataset_id,
    )
    from core.utils import _safe_filename, get_scraper, sanitize_source_url, verify_file_hash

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


MANIFEST_FILENAME = "vault_manifest.json"
ARTIFACT_EXTENSIONS = (".apk", ".xapk", ".apkm", ".apks")
ECOSYSTEM_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
PACKAGE_RE = re.compile(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+\Z")
UPLOAD_BATCH_FILES = 10
UPLOAD_BATCH_BYTES = 1536 * 1024 * 1024
DEFAULT_MAX_RUNTIME_SECONDS = 19800
FLARESOLVERR_URL = "http://localhost:8191/"
SOURCE_URL_SAFE_QUERY_KEYS = frozenset({"id", "package", "app", "hl", "gl"})


class ConfigError(RuntimeError):
    """Raised when ecosystem or app configuration cannot be used safely."""


class VaultContext(Context):
    """Context that writes scraper output under canonical vault filenames."""

    def get_out_path(self, ext: str) -> str:
        """Returns the canonical vault path for a downloaded artifact."""
        return os.path.join(
            self.out_dir, vault_filename(self.pkg, self.target_ver, ext)
        )


@dataclass
class ArtifactPlan:
    """One unique artifact that should exist in the vault."""

    repo: str
    package: str
    version_raw: str
    version_name: str
    filename_stem: str
    app_key: str
    ecosystem: str
    app_data: dict[str, Any] = field(default_factory=dict)
    related: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        """Human-readable ecosystem/app label for logs and summaries."""
        return f"{self.ecosystem}/{self.app_key}"


@dataclass
class FetchOutcome:
    """Result of one scraper attempt."""

    path: str | None = None
    source: str = ""
    source_url: str = ""
    actual_version: str = ""
    reason: str = ""
    transient: bool = False
    scanner_verified: bool = False


@dataclass
class PendingUpload:
    """A staged artifact waiting for a batched HuggingFace commit."""

    path: str
    filename: str
    repo: str
    metadata: dict[str, Any]
    result_index: int


def _utc_now() -> str:
    """Returns an ISO-8601 UTC timestamp without microseconds."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _parse_custom_versions(raw: str) -> dict[str, str]:
    """Parses ``app=version`` or ``_global=version`` pins from a CLI value."""
    values: dict[str, str] = {}
    text = (raw or "").strip()
    if not text:
        return values

    if "=" not in text:
        values["_global"] = text
        return values

    for pair in text.split(","):
        key, separator, value = (part.strip() for part in pair.partition("="))
        if not separator or not key or not value:
            if pair.strip():
                print(f"[WARN] Ignoring malformed custom version: {pair.strip()!r}")
            continue
        values[key] = value
        values[key.casefold()] = value
    return values


def _custom_version_for(
    pins: dict[str, str], ecosystem: str, app_key: str
) -> str:
    """Returns the most specific custom version pin for an app."""
    keys = (
        f"{ecosystem}/{app_key}",
        f"{ecosystem}/{app_key}".casefold(),
        app_key,
        app_key.casefold(),
        "_global",
    )
    for key in keys:
        value = pins.get(key)
        if value:
            return value
    return ""


def _first_version_value(value: Any) -> str | None:
    """Returns the first version in a stable/beta list, mirroring Builder."""
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        return None
    if not values:
        return None
    first = values[0]
    if not isinstance(first, str):
        return None
    return first.strip()


def _resolve_version(
    app_data: dict[str, Any],
    selection: str,
    custom_version: str,
) -> tuple[str, str] | None:
    """Resolves the target version, mirroring Builder's version selection."""
    raw = custom_version.strip() if custom_version else ""

    if not raw and selection == "beta":
        beta = _first_version_value(app_data.get("beta"))
        if beta:
            raw = beta
    if not raw:
        stable = _first_version_value(app_data.get("stable"))
        if stable:
            raw = stable

    if not raw or raw.lower() == "any":
        return None

    # Builder replaces spaces before using the version in filenames/logs.
    version_name = raw.replace(" ", "_")
    if not version_name:
        return None
    return raw, version_name


def _load_enabled_apps(toml_path: Path) -> list[str]:
    """Returns the app keys enabled in one TOML file."""
    try:
        with open(toml_path, "rb") as toml_file:
            data = tomllib.load(toml_file)
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise ConfigError(f"cannot read {toml_path.name}: {err}") from err

    apps = data.get("apps")
    if not isinstance(apps, dict):
        raise ConfigError(f"{toml_path.name} has no [apps] table")

    enabled = []
    for key, value in apps.items():
        if isinstance(value, bool):
            if value:
                enabled.append(str(key))
        else:
            print(f"[WARN] {toml_path.name}: ignoring non-boolean entry {key!r}")
    return sorted(enabled)


def _load_ecosystem(
    repo_root: Path, ecosystem: str
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Loads enabled TOML apps and their ecosystem JSON definitions."""
    toml_path = repo_root / "config" / f"apps-{ecosystem}.toml"
    json_path = repo_root / "ecosystem" / f"{ecosystem}.json"
    if not toml_path.is_file():
        raise ConfigError(f"missing app toggle file: config/{toml_path.name}")
    if not json_path.is_file():
        raise ConfigError(f"missing ecosystem config: ecosystem/{json_path.name}")

    enabled = _load_enabled_apps(toml_path)
    try:
        with open(json_path, "r", encoding="utf-8") as json_file:
            root_data = json.load(json_file)
    except (OSError, json.JSONDecodeError) as err:
        raise ConfigError(f"cannot read ecosystem/{json_path.name}: {err}") from err

    if not isinstance(root_data, dict):
        raise ConfigError(f"ecosystem/{json_path.name} must contain an object")
    ecosystem_data = root_data.get(ecosystem)
    if not isinstance(ecosystem_data, dict):
        raise ConfigError(
            f"root key {ecosystem!r} missing from ecosystem/{json_path.name}"
        )
    apps = ecosystem_data.get("apps")
    if not isinstance(apps, dict):
        raise ConfigError(f"{json_path.name} has no valid 'apps' object")
    return enabled, apps


def _resolve_ecosystems(repo_root: Path, raw: str) -> list[str]:
    """Resolves a comma-separated ecosystem list, including the ``all`` token."""
    available: dict[str, str] = {}
    for path in sorted((repo_root / "config").glob("apps-*.toml")):
        name = path.name[len("apps-") : -len(".toml")]
        if not ECOSYSTEM_NAME_RE.fullmatch(name):
            print(f"[WARN] Ignoring unsafe app config name: {path.name!r}")
            continue
        available[name.casefold()] = name

    requested = [part.strip() for part in (raw or "").split(",") if part.strip()]
    if not requested or any(part.casefold() == "all" for part in requested):
        if not available:
            raise ConfigError("no config/apps-*.toml files were found")
        return sorted(available.values(), key=str.casefold)

    resolved = []
    for name in requested:
        exact = available.get(name.casefold())
        if not exact:
            close = difflib.get_close_matches(
                name.casefold(), sorted(available), n=1, cutoff=0.6
            )
            suggestions = (
                f" Did you mean {available[close[0]]!r}?" if close else ""
            )
            if available:
                guidance = (
                    f"valid ecosystems are: "
                    f"{', '.join(sorted(available.values(), key=str.casefold))} "
                    "(names are case-insensitive; check for typos)"
                )
            else:
                guidance = "no ecosystems are available"
            raise ConfigError(
                f"unknown ecosystem {name!r}; {guidance}.{suggestions}"
            )
        if exact not in resolved:
            resolved.append(exact)
    return resolved


def _matches_requested_app(
    ecosystem: str, app_key: str, requested: list[str]
) -> bool:
    """Returns True when the app is selected by the ``--apps`` filter."""
    for token in requested:
        token = token.strip()
        if token.casefold() == "all":
            return True
        if "/" in token:
            eco_token, app_token = token.split("/", 1)
            if (
                eco_token.casefold() == ecosystem.casefold()
                and app_token.casefold() == app_key.casefold()
            ):
                return True
        elif token.casefold() == app_key.casefold():
            return True
    return False


def _matched_tokens(
    ecosystem: str, app_key: str, requested: list[str]
) -> set[str]:
    """Returns the requested tokens matched by one ecosystem/app pair."""
    matched = set()
    for token in requested:
        token = token.strip()
        if token.casefold() == "all":
            continue
        if "/" in token:
            eco_token, app_token = token.split("/", 1)
            if (
                eco_token.casefold() == ecosystem.casefold()
                and app_token.casefold() == app_key.casefold()
            ):
                matched.add(token.casefold())
        elif token.casefold() == app_key.casefold():
            matched.add(token.casefold())
    return matched


def _resolve_repo(app_data: dict[str, Any], override: str) -> str:
    """Resolves the per-app HuggingFace dataset repository."""
    repo = resolve_source_dataset_id(app_data, override=override)
    if not repo:
        raise ConfigError("missing archive_id/hf_repo")

    if not HF_REPO_RE.fullmatch(repo):
        raise ConfigError(f"invalid HuggingFace dataset id {repo!r}")
    return repo


def _normalized_app_data(
    app_data: dict[str, Any], package: str
) -> dict[str, Any]:
    """Returns a scraper-safe shallow copy of one ecosystem app entry."""
    cleaned = dict(app_data)
    cleaned["package"] = package
    cleaned["force_bundle"] = bool(app_data.get("force_bundle"))

    for list_key in ("apkm_include", "apkm_exclude"):
        value = cleaned.get(list_key)
        if value is not None and not isinstance(value, list):
            print(f"[WARN] {package}: ignoring non-list {list_key}")
            cleaned.pop(list_key, None)

    for text_key in ("search_term", "force_arch"):
        value = cleaned.get(text_key)
        if value is not None and not isinstance(value, str):
            print(f"[WARN] {package}: ignoring non-string {text_key}")
            cleaned.pop(text_key, None)

    return cleaned


def _build_plans(
    repo_root: Path,
    ecosystems: list[str],
    requested_apps: list[str],
    selection: str,
    custom_pins: dict[str, str],
    hf_override: str,
) -> tuple[list[ArtifactPlan], list[dict[str, Any]], set[str]]:
    """Builds de-duplicated artifact plans and configuration errors."""
    plans: dict[tuple[str, str, str], ArtifactPlan] = {}
    errors: list[dict[str, Any]] = []
    matched_tokens: set[str] = set()

    for ecosystem in ecosystems:
        try:
            enabled, apps = _load_ecosystem(repo_root, ecosystem)
        except ConfigError as err:
            errors.append({"ecosystem": ecosystem, "reason": str(err)})
            continue

        print(
            f"[INFO] {ecosystem}: {len(enabled)} enabled app(s) in "
            f"config/apps-{ecosystem}.toml"
        )

        for app_key in enabled:
            if not _matches_requested_app(ecosystem, app_key, requested_apps):
                continue
            matched_tokens.update(
                _matched_tokens(ecosystem, app_key, requested_apps)
            )

            app_data = apps.get(app_key)
            if not isinstance(app_data, dict):
                errors.append({
                    "ecosystem": ecosystem,
                    "app": app_key,
                    "reason": "app entry is not an object",
                })
                continue

            package = str(app_data.get("package") or "").strip()
            if not PACKAGE_RE.fullmatch(package):
                errors.append({
                    "ecosystem": ecosystem,
                    "app": app_key,
                    "package": package,
                    "reason": "invalid or missing package name",
                })
                continue

            custom_version = _custom_version_for(
                custom_pins, ecosystem, app_key
            )
            version = _resolve_version(app_data, selection, custom_version)
            if version is None:
                errors.append({
                    "ecosystem": ecosystem,
                    "app": app_key,
                    "package": package,
                    "reason": "no concrete target version",
                })
                continue
            version_raw, version_name = version

            try:
                repo = _resolve_repo(app_data, hf_override)
            except ConfigError as err:
                errors.append({
                    "ecosystem": ecosystem,
                    "app": app_key,
                    "package": package,
                    "reason": str(err),
                })
                continue

            cleaned = _normalized_app_data(app_data, package)
            stem = vault_filename(package, version_name, "")
            key = (repo.casefold(), package.casefold(), version_raw.casefold())
            label = f"{ecosystem}/{app_key}"

            existing = plans.get(key)
            if existing is None:
                plans[key] = ArtifactPlan(
                    repo=repo,
                    package=package,
                    version_raw=version_raw,
                    version_name=version_name,
                    filename_stem=stem,
                    app_key=app_key,
                    ecosystem=ecosystem,
                    app_data=cleaned,
                    related=[label],
                )
            else:
                if label not in existing.related:
                    existing.related.append(label)
                if (
                    bool(cleaned.get("force_bundle"))
                    and not bool(existing.app_data.get("force_bundle"))
                ):
                    existing.app_data = cleaned
                    existing.app_key = app_key
                    existing.ecosystem = ecosystem

    ordered = sorted(
        plans.values(),
        key=lambda item: (
            item.repo.casefold(),
            item.package.casefold(),
            item.version_name.casefold(),
            item.app_key.casefold(),
        ),
    )

    unique_plans: list[ArtifactPlan] = []
    seen_stems: dict[tuple[str, str], ArtifactPlan] = {}
    for plan in ordered:
        collision_key = (plan.repo.casefold(), plan.filename_stem.casefold())
        previous = seen_stems.get(collision_key)
        if previous is not None:
            errors.append({
                "ecosystem": plan.ecosystem,
                "app": plan.app_key,
                "package": plan.package,
                "version": plan.version_raw,
                "reason": (
                    "vault filename collision with "
                    f"{previous.ecosystem}/{previous.app_key} "
                    f"(version {previous.version_raw!r})"
                ),
            })
            continue
        seen_stems[collision_key] = plan
        unique_plans.append(plan)

    return unique_plans, errors, matched_tokens


def _pinned_filenames(repo_root: Path) -> tuple[set[str], int, bool]:
    """Returns (filenames, distinct_stem_count, complete) for fleet pins.

    The same package is tracked at different versions by different
    ecosystems, and every source vault dataset is shared. Pruning
    must never delete a version that any enabled app still pins,
    even when that ecosystem is outside the current run -- otherwise
    scoped runs ping-pong-delete each other's pinned versions.

    Both supported selections (stable and beta) are always protected:
    workflows run each mode independently, so protecting only the
    current run's selection would leave the other track's pinned
    builds deletable. ``complete`` is False when any ecosystem config
    failed to load, any enabled app entry is malformed or has an
    invalid package, the scan itself raises, an enabled app has no
    resolvable version track at all, or no toggle files exist;
    callers must treat an incomplete scan as fail-closed (disable
    pruning) rather than deleting based on a partial protection set.
    Apps pinned only to ``Any`` are deliberately versionless (never
    vaulted, so nothing of theirs can be pruned) and stay complete.
    """
    pinned: set[str] = set()
    distinct_stems: set[str] = set()
    complete = True
    try:
        toml_paths = sorted((repo_root / "config").glob("apps-*.toml"))
    except OSError as err:
        print(
            f"[WARN] Could not list config toggles for pin scan "
            f"({type(err).__name__}: {err}); pruning protection is "
            "incomplete."
        )
        return pinned, 0, False
    if not toml_paths:
        # An empty scan cannot prove nothing is pinned; fail closed.
        print(
            "[WARN] No config/apps-*.toml files found for pin scan; "
            "pruning protection is incomplete."
        )
        return pinned, 0, False
    for toml_path in toml_paths:
        ecosystem = toml_path.name[len("apps-") : -len(".toml")]
        if not ECOSYSTEM_NAME_RE.fullmatch(ecosystem):
            complete = False
            print(
                f"[WARN] Ignoring unsafe app config name for pin scan: "
                f"{toml_path.name!r}"
            )
            continue
        try:
            enabled_apps, apps = _load_ecosystem(repo_root, ecosystem)
        except Exception as err:  # pylint: disable=broad-exception-caught
            # _load_ecosystem normally raises ConfigError, but raw
            # OSError (e.g. a directory named apps-<eco>.toml) must
            # also fail closed instead of aborting the whole run.
            complete = False
            print(
                f"[WARN] Could not load ecosystem {ecosystem!r} for "
                f"pin scan ({type(err).__name__}: {err}); pruning "
                "protection is incomplete."
            )
            continue
        for app_key in enabled_apps:
            app_data = apps.get(app_key)
            if not isinstance(app_data, dict):
                complete = False
                print(
                    f"[WARN] Skipping malformed app entry "
                    f"{ecosystem}/{app_key} for pin scan; pruning "
                    "protection is incomplete."
                )
                continue
            package = str(app_data.get("package") or "").strip()
            if not PACKAGE_RE.fullmatch(package):
                complete = False
                print(
                    f"[WARN] Skipping app {ecosystem}/{app_key} with "
                    f"invalid package {package!r} for pin scan; "
                    "pruning protection is incomplete."
                )
                continue
            try:
                version_names: set[str] = set()
                saw_any_pin = False
                saw_invalid_track = False
                for track in ("stable", "beta"):
                    # Mirror _resolve_version per track WITHOUT its
                    # beta->stable fallback: read this track's raw
                    # value directly so a malformed sibling cannot
                    # hide behind a healthy track. Three cases:
                    # absent (helper None: missing/empty list) and
                    # explicit Any pins are deliberately versionless
                    # (never vaulted) and stay complete; a present but
                    # blank value cannot prove what the app pins, so
                    # fail closed while keeping sibling stems.
                    raw_value = _first_version_value(app_data.get(track))
                    if raw_value is None:
                        continue
                    if raw_value.casefold() == "any":
                        saw_any_pin = True
                        continue
                    if not raw_value:
                        # Do not break: a healthy sibling track must
                        # still contribute its stem symmetrically.
                        complete = False
                        saw_invalid_track = True
                        print(
                            f"[WARN] App {ecosystem}/{app_key} has an "
                            f"unresolvable {track} version for pin "
                            "scan; pruning protection is incomplete."
                        )
                        continue
                    version_names.add(raw_value.replace(" ", "_"))
                if (
                    not version_names
                    and not saw_any_pin
                    and not saw_invalid_track
                ):
                    # Enabled but pins nothing resolvable and never
                    # declared Any: cannot prove what it pins.
                    complete = False
                    print(
                        f"[WARN] App {ecosystem}/{app_key} has no "
                        "resolvable stable/beta version for pin scan; "
                        "pruning protection is incomplete."
                    )
                stems = (
                    [
                        vault_filename(package, version_name, "")
                        for version_name in version_names
                    ]
                    if version_names
                    else []
                )
            except Exception as err:  # pylint: disable=broad-exception-caught
                # Malformed metadata in one app must not abort the
                # scan (and thus the run); treat it like an unloadable
                # ecosystem and let the caller fail closed on pruning.
                complete = False
                print(
                    f"[WARN] Could not resolve pinned versions for "
                    f"{ecosystem}/{app_key} ({type(err).__name__}: "
                    f"{err}); pruning protection is incomplete."
                )
                continue
            pinned.update(
                {f"{stem}{ext}" for stem in stems for ext in ARTIFACT_EXTENSIONS}
            )
            distinct_stems.update(stems)
    return pinned, len(distinct_stems), complete


def _sanitize_source_url(url: str) -> str:
    """Drops signed query parameters from provenance URLs before logging."""
    return sanitize_source_url(url, SOURCE_URL_SAFE_QUERY_KEYS)


def _remove_quietly(path: str | None) -> None:
    """Removes a file without letting cleanup errors mask the real result."""
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError as err:
        print(f"[WARN] Could not remove {path}: {err}")


def _flaresolverr_available() -> bool:
    """Checks that the APKMirror WAF solver is reachable."""
    try:
        response = requests.get(FLARESOLVERR_URL, timeout=5)
        return response.status_code < 500
    except requests.exceptions.RequestException:
        return False


def _verify_downloaded_artifact(
    plan: ArtifactPlan,
    raw_path: str,
    ctx: VaultContext,
    *,
    source: str,
    label: str,
    scanner_verified: bool,
) -> FetchOutcome:
    """Validates container integrity, packageName, and versionName."""
    if not zipfile.is_zipfile(raw_path):
        _remove_quietly(raw_path)
        return FetchOutcome(
            reason=f"{label} artifact is not a ZIP/APK container",
            transient=True,
        )

    info = read_manifest_info(raw_path)
    if info.package and info.package != plan.package:
        print(
            f"[WARN] {plan.label}: {label} returned package "
            f"{info.package!r}, expected {plan.package!r}; discarding."
        )
        _remove_quietly(raw_path)
        return FetchOutcome(
            reason=f"{label} package mismatch ({info.package})",
            transient=False,
        )

    actual = info.version_name
    if not actual:
        _remove_quietly(raw_path)
        return FetchOutcome(
            reason=f"{label} artifact versionName could not be verified",
            transient=False,
        )
    if not versions_match(actual, [plan.version_raw, plan.version_name]):
        print(
            f"[WARN] {plan.label}: {label} returned {actual!r}, "
            f"expected {plan.version_raw!r}; discarding."
        )
        _remove_quietly(raw_path)
        reason = getattr(ctx, "failure_reason", "") or (
            f"{label} version mismatch ({actual})"
        )
        return FetchOutcome(
            reason=reason,
            transient=False,
            actual_version=actual,
        )

    if not info.package:
        _remove_quietly(raw_path)
        return FetchOutcome(
            reason=f"{label} artifact package name could not be verified",
            transient=False,
        )

    print(
        f"[INFO] {plan.label}: {label} versionName {actual!r} verified."
    )
    return FetchOutcome(
        path=raw_path,
        source=source,
        source_url=ctx.source_url,
        actual_version=actual,
        scanner_verified=scanner_verified,
    )


def _run_verified_scraper(
    scraper_cls: Any,
    plan: ArtifactPlan,
    work_dir: str,
    limiter: RateLimiter,
    arch: str,
    *,
    source: str,
    label: str,
    scanner_verified: bool,
) -> FetchOutcome:
    """Runs a vault scraper backend and validates its resulting APK."""
    session = get_scraper()
    ctx = VaultContext(
        scraper=session,
        app_data=dict(plan.app_data),
        target_ver=plan.version_name,
        arch=arch,
        out_dir=work_dir,
        limiter=limiter,
    )
    try:
        with scraper_cls() as scraper:
            raw_path = scraper.scrape(ctx)
        if not raw_path:
            return FetchOutcome(
                reason=(
                    getattr(ctx, "failure_reason", "")
                    or f"{label} returned no artifact"
                ),
                transient=bool(getattr(ctx, "failure_transient", True)),
            )
        return _verify_downloaded_artifact(
            plan,
            raw_path,
            ctx,
            source=source,
            label=label,
            scanner_verified=scanner_verified,
        )
    except Exception as err:  # pylint: disable=broad-exception-caught
        # A scraper construction or scrape crash must degrade to an
        # ordinary failed attempt so the other source (and the rest of
        # the run) can still proceed instead of aborting the batch.
        print(
            f"[WARN] {plan.label}: {label} scraper failed "
            f"({type(err).__name__}): {err}"
        )
        return FetchOutcome(
            reason=(
                f"{label} scraper failed "
                f"({type(err).__name__}): {err}"
            ),
            transient=True,
        )
    finally:
        session.close()


def _download_play(
    plan: ArtifactPlan, work_dir: str, limiter: RateLimiter, arch: str
) -> FetchOutcome:
    """Downloads the current Play artifact and verifies its identity."""
    email = os.getenv("PLAY_EMAIL", "")
    token = os.getenv("PLAY_AAS_TOKEN", "")
    if not email or not token:
        return FetchOutcome(
            reason="missing PLAY_EMAIL/PLAY_AAS_TOKEN",
            transient=False,
        )

    from scrapers.tier6_google_play import GooglePlayScraper  # pylint: disable=import-outside-toplevel

    return _run_verified_scraper(
        GooglePlayScraper,
        plan,
        work_dir,
        limiter,
        arch,
        source="google_play",
        label="Play",
        scanner_verified=False,
    )


def _download_apkmirror(
    plan: ArtifactPlan, work_dir: str, limiter: RateLimiter, arch: str
) -> FetchOutcome:
    """Downloads the pinned target version from APKMirror."""
    from scrapers.tier1_apkmirror import ApkmirrorScraper  # pylint: disable=import-outside-toplevel

    return _run_verified_scraper(
        ApkmirrorScraper,
        plan,
        work_dir,
        limiter,
        arch,
        source="apkmirror",
        label="APKMirror",
        # download_file_stream already ran the malware cascade before
        # publishing this file; avoid spending scanner quota twice.
        scanner_verified=True,
    )


def _attempt_with_retries(
    downloader: Any,
    plan: ArtifactPlan,
    work_dir: str,
    limiter: RateLimiter,
    arch: str,
    retries: int,
) -> FetchOutcome:
    """Runs one downloader, retrying only transient failures."""
    outcome = FetchOutcome(reason="not attempted")
    for attempt in range(retries + 1):
        outcome = downloader(plan, work_dir, limiter, arch)
        if outcome.path or not outcome.transient:
            return outcome
        if attempt < retries:
            delay = 10 * (attempt + 1)
            print(
                f"[WARN] {plan.label}: {outcome.reason}; "
                f"retrying in {delay}s."
            )
            time.sleep(delay)
    return outcome


def _fetch_artifact(
    plan: ArtifactPlan,
    work_dir: str,
    limiter: RateLimiter,
    arch: str,
    source: str,
    retries: int,
    apkmirror_available: bool,
) -> FetchOutcome:
    """Runs the configured source chain without ever accepting a mismatch."""
    reasons: list[str] = []

    if source in ("auto", "google_play"):
        outcome = _attempt_with_retries(
            _download_play, plan, work_dir, limiter, arch, retries
        )
        if outcome.path:
            return outcome
        reasons.append(outcome.reason)
        if source == "google_play":
            return FetchOutcome(reason="; ".join(reasons), transient=False)

    if source in ("auto", "apkmirror"):
        if not apkmirror_available:
            reasons.append("FlareSolverr is unavailable")
        else:
            outcome = _attempt_with_retries(
                _download_apkmirror, plan, work_dir, limiter, arch, retries
            )
            if outcome.path:
                return outcome
            reasons.append(outcome.reason)

    return FetchOutcome(
        reason="; ".join(reason for reason in reasons if reason)
        or "no download source available",
        transient=False,
    )


def _delivery_extension(path: str) -> str:
    """Returns the canonical vault extension for a downloaded artifact."""
    extension = os.path.splitext(path)[1].lower()
    if extension == ".zip":
        # apkeep can emit a plain ZIP of split APKs. Builder's vault uses the
        # .apks label for that container; the bytes themselves are unchanged.
        try:
            with zipfile.ZipFile(path, "r") as archive:
                has_apk = any(
                    name.lower().endswith(".apk")
                    for name in archive.namelist()
                )
        except (OSError, zipfile.BadZipFile) as err:
            raise ConfigError(f"unreadable ZIP container: {err}") from err
        if not has_apk:
            raise ConfigError(
                "ZIP artifact contains no APK files; refusing to relabel it"
            )
        return ".apks"
    if extension not in ARTIFACT_EXTENSIONS:
        raise ConfigError(
            f"unsupported artifact extension {extension!r}; "
            f"expected one of {', '.join(ARTIFACT_EXTENSIONS)}"
        )
    return extension


def _stage_artifact(plan: ArtifactPlan, path: str, out_dir: Path) -> str:
    """Moves a verified download to the canonical vault filename."""
    extension = _delivery_extension(path)

    destination = out_dir / f"{plan.filename_stem}{extension}"
    if os.path.normcase(os.path.abspath(path)) == os.path.normcase(
        os.path.abspath(destination)
    ):
        return str(destination)

    if destination.exists():
        destination.unlink()
    shutil.move(path, destination)
    return str(destination)


def _sha256(path: str) -> str:
    """Returns the lowercase SHA-256 digest of a file."""
    with open(path, "rb") as file_obj:
        return hashlib.file_digest(file_obj, "sha256").hexdigest()


class VaultPublisher:
    """Batched HuggingFace dataset publisher with optional version pruning."""

    def __init__(
        self,
        token: str,
        enabled: bool,
        keep_files: bool,
        out_dir: Path,
        *,
        prune_old_versions: bool = False,
        protected_filenames: set[str] | None = None,
    ):
        self.token = token
        self.enabled = enabled and bool(token)
        self.keep_files = keep_files
        self.out_dir = out_dir
        self.prune_old_versions = prune_old_versions
        self._protected = set(protected_filenames or ())
        self._api: Any = None
        self._inventory: dict[str, set[str]] = {}
        self._manifests: dict[str, dict[str, Any]] = {}
        self._manifest_loaded: dict[str, bool] = {}
        self._dirty_repos: set[str] = set()
        self._prepared: set[str] = set()
        self._pruned: dict[str, dict[str, set[str]]] = {}

    @property
    def active(self) -> bool:
        """True when remote existence checks and uploads are possible."""
        return self.enabled

    def _get_api(self) -> Any:
        """Lazily creates the HuggingFace API client."""
        if self._api is None:
            if not HF_AVAILABLE:
                raise ConfigError("huggingface_hub is not installed")
            self._api = _HfApi(token=self.token)
        return self._api

    def prepare(self, repo: str) -> bool:
        """Creates the dataset if needed and loads its file inventory."""
        if not self.active or repo in self._prepared:
            return True

        api = self._get_api()
        try:
            if not api.repo_exists(repo_id=repo, repo_type="dataset"):
                print(f"[INFO] Creating HuggingFace dataset: {repo}")
                api.create_repo(
                    repo_id=repo, repo_type="dataset", private=False
                )
            files = set(
                api.list_repo_files(repo_id=repo, repo_type="dataset")
            )
        except Exception as err:
            print(f"[ERROR] Cannot prepare vault dataset {repo}: {err}")
            return False

        self._prepared.add(repo)
        self._inventory[repo] = files
        self._load_manifest(repo, files)
        return True

    def _load_manifest(self, repo: str, files: set[str]) -> None:
        """Loads an existing manifest so this run never drops old entries."""
        manifest: dict[str, Any] = {
            "schema": 1,
            "repo": repo,
            "artifacts": {},
        }
        loaded = True
        if MANIFEST_FILENAME in files:
            try:
                local_path = _hf_hub_download(
                    repo_id=repo,
                    filename=MANIFEST_FILENAME,
                    repo_type="dataset",
                    token=self.token,
                    force_download=True,
                )
                with open(local_path, "r", encoding="utf-8") as manifest_file:
                    existing = json.load(manifest_file)
                if (
                    isinstance(existing, dict)
                    and isinstance(existing.get("artifacts"), dict)
                ):
                    manifest = existing
                    manifest.setdefault("schema", 1)
                    manifest["repo"] = repo
                else:
                    loaded = False
                    print(
                        f"[WARN] {repo}: existing {MANIFEST_FILENAME} "
                        "has an unexpected shape; it will not be overwritten."
                    )
            except Exception as err:
                loaded = False
                print(
                    f"[WARN] {repo}: could not load {MANIFEST_FILENAME}: {err}. "
                    "It will not be overwritten."
                )

        self._manifests[repo] = manifest
        self._manifest_loaded[repo] = loaded

    def existing(self, repo: str, filename_stem: str) -> str | None:
        """Returns the existing vault filename for any accepted extension."""
        if not self.active:
            return None
        files = self._inventory.get(repo, set())
        for extension in ARTIFACT_EXTENSIONS:
            candidate = f"{filename_stem}{extension}"
            if candidate in files:
                return candidate
        return None

    def _superseded_versions(
        self,
        repo: str,
        record: PendingUpload,
        batch_filenames: set[str] | None = None,
    ) -> set[str]:
        """Finds older manifest-tracked artifacts for the same package."""
        if not self.prune_old_versions:
            return set()
        if not self._manifest_loaded.get(repo, False):
            # Without a readable manifest there is no safe way to prove which
            # filenames belong to this package. Leave the remote untouched.
            return set()

        protected = self._protected | set(batch_filenames or ())
        package = str(record.metadata.get("package") or "").strip()
        if not package:
            return set()

        artifacts = self._manifests.get(repo, {}).get("artifacts", {})
        if not isinstance(artifacts, dict):
            return set()

        files = self._inventory.get(repo, set())
        package_key = package.casefold()
        superseded: set[str] = set()
        for filename, metadata in artifacts.items():
            if filename == record.filename or filename in protected:
                continue
            if filename not in files:
                continue
            if os.path.splitext(filename)[1].lower() not in ARTIFACT_EXTENSIONS:
                continue
            if not isinstance(metadata, dict):
                continue
            if str(metadata.get("package") or "").strip().casefold() != package_key:
                continue
            superseded.add(filename)
        return superseded

    def _delete_remote(self, repo: str, filenames: list[str]) -> set[str]:
        """Deletes superseded files, falling back to one commit per file."""
        if not filenames:
            return set()

        api = self._get_api()
        if _CommitOperationDelete is not None:
            try:
                api.create_commit(
                    repo_id=repo,
                    operations=[
                        _CommitOperationDelete(path_in_repo=filename)
                        for filename in filenames
                    ],
                    commit_message=(
                        f"chore(vault): remove {len(filenames)} superseded "
                        "artifact(s)"
                    ),
                    repo_type="dataset",
                )
                return set(filenames)
            except Exception as err:
                print(
                    f"[WARN] {repo}: batch delete failed ({err}); "
                    "retrying each file individually."
                )

        deleted: set[str] = set()
        for filename in filenames:
            try:
                api.delete_file(
                    path_in_repo=filename,
                    repo_id=repo,
                    repo_type="dataset",
                    commit_message=f"chore(vault): remove {filename}",
                )
                deleted.add(filename)
            except Exception as err:
                print(
                    f"[ERROR] {repo}: failed to remove {filename}: {err}"
                )
        return deleted

    def pruned_versions(self, repo: str, filename: str) -> set[str]:
        """Returns the old filenames removed after one upload succeeded."""
        return set(self._pruned.get(repo, {}).get(filename, set()))

    @property
    def pruned_count(self) -> int:
        """Total number of superseded files removed in this run."""
        return sum(
            len(filenames)
            for per_file in self._pruned.values()
            for filenames in per_file.values()
        )

    def publish(
        self, repo: str, records: list[PendingUpload]
    ) -> set[str]:
        """Uploads a batch, then optionally prunes older package versions."""
        if not self.active or not records:
            return set()

        names = [record.filename for record in records]
        operations = [
            _CommitOperationAdd(
                path_in_repo=record.filename,
                path_or_fileobj=record.path,
            )
            for record in records
        ]
        api = self._get_api()

        try:
            api.create_commit(
                repo_id=repo,
                operations=operations,
                commit_message=(
                    f"chore(vault): add {len(records)} original artifact(s)"
                ),
                repo_type="dataset",
            )
            uploaded = set(names)
        except Exception as err:
            print(
                f"[WARN] {repo}: batch upload failed ({err}); "
                "retrying each file individually."
            )
            uploaded = set()
            for record in records:
                try:
                    api.upload_file(
                        path_or_fileobj=record.path,
                        path_in_repo=record.filename,
                        repo_id=repo,
                        repo_type="dataset",
                        commit_message=f"chore(vault): add {record.filename}",
                    )
                    uploaded.add(record.filename)
                except Exception as file_err:
                    print(
                        f"[ERROR] {repo}: failed to upload "
                        f"{record.filename}: {file_err}"
                    )

        if uploaded:
            inventory = self._inventory.setdefault(repo, set())
            inventory.update(uploaded)
            manifest = self._manifests.setdefault(
                repo, {"schema": 1, "repo": repo, "artifacts": {}}
            )
            artifacts = manifest.setdefault("artifacts", {})
            for record in records:
                if record.filename in uploaded:
                    artifacts[record.filename] = record.metadata
            self._dirty_repos.add(repo)

            if self.prune_old_versions:
                batch_filenames = set(uploaded)
                for record in sorted(records, key=lambda item: item.filename):
                    if record.filename not in uploaded:
                        continue
                    superseded = self._superseded_versions(
                        repo, record, batch_filenames
                    )
                    if not superseded:
                        continue
                    try:
                        removed = self._delete_remote(
                            repo, sorted(superseded)
                        )
                    except Exception as err:
                        print(
                            f"[WARN] {repo}: could not prune older "
                            f"versions of {record.filename}: {err}"
                        )
                        continue
                    for filename in removed:
                        inventory.discard(filename)
                        artifacts.pop(filename, None)
                    if removed:
                        self._pruned.setdefault(repo, {})[
                            record.filename
                        ] = removed
                        package = record.metadata.get(
                            "package", record.filename
                        )
                        print(
                            f"[INFO] {repo}: removed {len(removed)} older "
                            f"version(s) of {package}"
                        )
        return uploaded

    def flush_manifests(self) -> None:
        """Writes and uploads the merged manifest for every changed repo."""
        if not self.active:
            return

        manifest_dir = self.out_dir / "manifests"
        manifest_dir.mkdir(parents=True, exist_ok=True)

        for repo in sorted(self._dirty_repos):
            if not self._manifest_loaded.get(repo, True):
                print(
                    f"[WARN] {repo}: skipping manifest update because the "
                    "remote manifest could not be loaded safely."
                )
                continue

            manifest = self._manifests.get(repo)
            if not manifest:
                continue
            manifest["updated_at"] = _utc_now()
            local_name = f"{_safe_filename(repo.replace('/', '__'))}.json"
            local_path = manifest_dir / local_name
            try:
                with open(local_path, "w", encoding="utf-8") as manifest_file:
                    json.dump(manifest, manifest_file, indent=2, ensure_ascii=False)
                    manifest_file.write("\n")
                self._get_api().upload_file(
                    path_or_fileobj=str(local_path),
                    path_in_repo=MANIFEST_FILENAME,
                    repo_id=repo,
                    repo_type="dataset",
                    commit_message="chore(vault): update manifest",
                )
                print(f"[INFO] Updated {repo}/{MANIFEST_FILENAME}")
            except Exception as err:
                print(f"[ERROR] {repo}: manifest upload failed: {err}")


def _result_for_plan(plan: ArtifactPlan, **extra: Any) -> dict[str, Any]:
    """Builds one summary result entry for an artifact plan."""
    result = {
        "ecosystem": plan.ecosystem,
        "app": plan.app_key,
        "apps": list(plan.related),
        "package": plan.package,
        "version": plan.version_raw,
        "repo": plan.repo,
    }
    result.update(extra)
    return result


def _metadata_for(
    plan: ArtifactPlan,
    filename: str,
    outcome: FetchOutcome,
    sha256: str,
    size: int,
    arch: str,
) -> dict[str, Any]:
    """Builds the manifest entry stored next to the vault artifact."""
    return {
        "package": plan.package,
        "version": plan.version_raw,
        "version_name": outcome.actual_version,
        "filename": filename,
        "sha256": sha256,
        "size": size,
        "source": outcome.source,
        "source_url": _sanitize_source_url(outcome.source_url),
        "apps": list(plan.related),
        "arch": arch,
        "force_bundle": bool(plan.app_data.get("force_bundle")),
        "downloaded_at": _utc_now(),
    }


def _process_plan(
    plan: ArtifactPlan,
    args: argparse.Namespace,
    out_dir: Path,
    limiter: RateLimiter,
    publisher: VaultPublisher,
    apkmirror_available: bool,
    result_index: int,
) -> tuple[dict[str, Any], PendingUpload | None]:
    """Downloads, verifies, and stages one plan; upload stays batched."""
    print(
        f"[INFO] {plan.label} -> {plan.repo} "
        f"({plan.package} {plan.version_raw})"
    )
    work_dir = tempfile.mkdtemp(prefix=".work-", dir=str(out_dir))
    try:
        outcome = _fetch_artifact(
            plan=plan,
            work_dir=work_dir,
            limiter=limiter,
            arch=args.arch,
            source=args.download_source,
            retries=args.retries,
            apkmirror_available=apkmirror_available,
        )
        if not outcome.path:
            print(f"[ERROR] {plan.label}: {outcome.reason}")
            return (
                _result_for_plan(
                    plan,
                    status="failed",
                    reason=outcome.reason,
                ),
                None,
            )

        try:
            staged = _stage_artifact(plan, outcome.path, out_dir)
        except (ConfigError, OSError) as err:
            _remove_quietly(outcome.path)
            return (
                _result_for_plan(plan, status="failed", reason=str(err)),
                None,
            )

        if not outcome.scanner_verified and not verify_file_hash(staged):
            _remove_quietly(staged)
            return (
                _result_for_plan(
                    plan,
                    status="failed",
                    reason="rejected by malware scanners",
                ),
                None,
            )

        try:
            size = os.path.getsize(staged)
            sha256 = _sha256(staged)
        except OSError as err:
            _remove_quietly(staged)
            return (
                _result_for_plan(plan, status="failed", reason=str(err)),
                None,
            )

        filename = os.path.basename(staged)
        result = _result_for_plan(
            plan,
            status="downloaded",
            filename=filename,
            source=outcome.source,
            source_url=_sanitize_source_url(outcome.source_url),
            version_name=outcome.actual_version,
            sha256=sha256,
            size=size,
        )

        if not publisher.active:
            result["kept"] = bool(args.keep_files)
            if args.keep_files:
                print(
                    f"[INFO] {plan.label}: staged {filename} (upload disabled, "
                    "kept)"
                )
            else:
                print(
                    f"[INFO] {plan.label}: verified {filename} "
                    "(upload disabled, removed)"
                )
                _remove_quietly(staged)
            return result, None

        pending = PendingUpload(
            path=staged,
            filename=filename,
            repo=plan.repo,
            metadata=_metadata_for(
                plan, filename, outcome, sha256, size, args.arch
            ),
            result_index=result_index,
        )
        return result, pending
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _write_summary(path: Path, summary: dict[str, Any]) -> None:
    """Atomically writes the run summary as JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(".json.tmp")
    with open(temp_path, "w", encoding="utf-8") as summary_file:
        json.dump(summary, summary_file, indent=2, ensure_ascii=False)
        summary_file.write("\n")
    os.replace(temp_path, path)


def _print_summary(summary: dict[str, Any]) -> None:
    """Prints the final counts and failed artifact reasons in a grep-friendly format."""
    counts = summary.get("counts", {})
    print(
        "[INFO] Vault sync finished: "
        f"planned={counts.get('planned', 0)} "
        f"attempted={counts.get('attempted', 0)} "
        f"uploaded={counts.get('uploaded', 0)} "
        f"already_present={counts.get('already_present', 0)} "
        f"downloaded={counts.get('downloaded', 0)} "
        f"pruned={counts.get('pruned', 0)} "
        f"failed={counts.get('failed', 0)} "
        f"skipped={counts.get('skipped', 0)}"
    )
    failed = [
        item
        for item in summary.get("results", [])
        if isinstance(item, dict) and item.get("status") == "failed"
    ]
    if failed:
        print(f"[ERROR] Failed artifacts ({len(failed)}):")
        for item in failed:
            label = f"{item.get('ecosystem', '?')}/{item.get('app', '?')}"
            pkg = item.get("package", "")
            ver = item.get("version", "")
            reason = item.get("reason") or "unknown failure"
            print(f"  - {label} ({pkg} {ver}): {reason}")


def _config_failure(
    out_dir: Path, message: str, results: list[dict[str, Any]] | None = None
) -> int:
    """Writes a failure summary for an early configuration error."""
    summary = {
        "schema": 1,
        "generated_at": _utc_now(),
        "mode": "config_error",
        "error": message,
        "results": results or [],
        "counts": {"failed": len(results or [])},
    }
    _write_summary(out_dir / "vault-sync-summary.json", summary)
    _print_summary(summary)
    print(f"[ERROR] {message}")
    return 2


def _resolve_runtime(args: argparse.Namespace) -> tuple[str, bool, bool]:
    """Validates credentials and returns token, upload flag, and APKMirror state."""
    token = os.getenv("HF_TOKEN", "")
    upload_enabled = not args.no_upload
    if upload_enabled:
        if not HF_AVAILABLE:
            raise ConfigError(
                "huggingface_hub is not installed; cannot upload"
            )
        if not token:
            raise ConfigError(
                "HF_TOKEN is required unless --no-upload is used"
            )

    if args.download_source in ("auto", "google_play"):
        if not os.getenv("PLAY_EMAIL") or not os.getenv("PLAY_AAS_TOKEN"):
            if args.download_source == "google_play":
                raise ConfigError(
                    "PLAY_EMAIL and PLAY_AAS_TOKEN are required for "
                    "download_source=google_play"
                )
            print(
                "[WARN] Play credentials are missing; auto mode will only "
                "use APKMirror."
            )

    apkmirror_available = False
    if args.download_source in ("auto", "apkmirror"):
        apkmirror_available = _flaresolverr_available()
        if not apkmirror_available:
            if args.download_source == "apkmirror":
                raise ConfigError(
                    "FlareSolverr is required for download_source=apkmirror"
                )
            print(
                "[WARN] FlareSolverr is unavailable; APKMirror fallback is "
                "disabled."
            )
    return token, upload_enabled, apkmirror_available


def _execute_attempts(
    attempts: list[ArtifactPlan],
    args: argparse.Namespace,
    out_dir: Path,
    limiter: RateLimiter,
    publisher: VaultPublisher,
    apkmirror_available: bool,
    results: list[dict[str, Any]],
    started: float,
) -> bool:
    """Processes plans sequentially, flushing upload batches as they fill.

    Returns True when the run stopped early (runtime cap or an
    unexpected interruption). Pending batches and manifests are
    flushed from a finally block so downloaded work is not lost
    when the loop aborts.
    """
    pending: dict[str, list[PendingUpload]] = {}
    pending_bytes: dict[str, int] = {}
    interrupted = False

    def flush_repo(repo: str) -> None:
        """Uploads the current batch for one repository.

        Publish failures are recorded on the affected results and the
        batch is always cleared (finally), so the outer finally-flush
        never re-attempts the same batch and statuses never go stale.
        """
        records = pending.get(repo, [])
        if not records:
            return
        try:
            uploaded = publisher.publish(repo, records)
        except Exception as err:
            print(
                f"[ERROR] {repo}: batch publish failed "
                f"({type(err).__name__}): {err}"
            )
            for record in records:
                if 0 <= record.result_index < len(results):
                    results[record.result_index]["status"] = "failed"
                    results[record.result_index]["reason"] = (
                        f"HuggingFace upload failed "
                        f"({type(err).__name__}): {err}"
                    )
                if not publisher.keep_files:
                    _remove_quietly(record.path)
            return
        finally:
            pending[repo] = []
            pending_bytes[repo] = 0
        for record in records:
            if record.filename in uploaded:
                results[record.result_index]["status"] = "uploaded"
                removed = publisher.pruned_versions(repo, record.filename)
                if removed:
                    results[record.result_index][
                        "removed_old_versions"
                    ] = sorted(removed)
                if not publisher.keep_files:
                    _remove_quietly(record.path)
            else:
                results[record.result_index]["status"] = "failed"
                results[record.result_index]["reason"] = "HuggingFace upload failed"
                if not publisher.keep_files:
                    _remove_quietly(record.path)

    current_index = -1
    runtime_capped = False
    try:
        for index, plan in enumerate(attempts):
            current_index = index
            elapsed = time.monotonic() - started
            if 0 < args.max_runtime_seconds <= elapsed:
                interrupted = True
                runtime_capped = True
                for remaining in attempts[index:]:
                    results.append(
                        _result_for_plan(
                            remaining,
                            status="skipped",
                            reason="max runtime reached",
                        )
                    )
                break

            result_index = len(results)
            try:
                result, queued = _process_plan(
                    plan=plan,
                    args=args,
                    out_dir=out_dir,
                    limiter=limiter,
                    publisher=publisher,
                    apkmirror_available=apkmirror_available,
                    result_index=result_index,
                )
            except Exception as err:
                # One bad plan must not abort the whole sync: record it
                # as failed and keep going with the remaining plans.
                print(
                    f"[ERROR] {plan.label}: unexpected failure "
                    f"({type(err).__name__}): {err}"
                )
                result = _result_for_plan(
                    plan,
                    status="failed",
                    reason=(
                        f"unexpected {type(err).__name__}: {err}"
                    ),
                )
                queued = None
            results.append(result)

            if queued is not None:
                repo = queued.repo
                pending.setdefault(repo, []).append(queued)
                pending_bytes[repo] = pending_bytes.get(repo, 0) + result.get(
                    "size", 0
                )
                if (
                    len(pending[repo]) >= UPLOAD_BATCH_FILES
                    or pending_bytes[repo] >= UPLOAD_BATCH_BYTES
                ):
                    flush_repo(repo)

            if args.delay_seconds > 0 and index < len(attempts) - 1:
                time.sleep(args.delay_seconds)

        for repo in list(pending):
            flush_repo(repo)
    except Exception as err:
        # Last-resort guard: whatever escaped per-plan handling (for
        # example a publisher failure during a batch flush) should
        # still produce a summary instead of a bare traceback.
        print(
            f"[ERROR] Vault sync interrupted unexpectedly "
            f"({type(err).__name__}): {err}"
        )
        interrupted = True
        # Skip the tail already recorded by the max-runtime branch;
        # appending it here again would duplicate skipped results.
        if not runtime_capped and 0 <= current_index < len(attempts):
            for remaining in attempts[current_index + 1:]:
                results.append(
                    _result_for_plan(
                        remaining,
                        status="skipped",
                        reason="vault sync interrupted",
                    )
                )
    finally:
        # Flush whatever is still pending and persist the manifests
        # even when the loop above aborted; otherwise downloaded
        # batches are lost and the remote manifest goes stale.
        for repo in list(pending):
            try:
                flush_repo(repo)
            except Exception as err:
                print(
                    f"[WARN] {repo}: final batch flush failed "
                    f"({type(err).__name__}): {err}"
                )
        try:
            publisher.flush_manifests()
        except Exception as err:
            print(
                f"[WARN] Final manifest flush failed "
                f"({type(err).__name__}): {err}"
            )


    return interrupted


def run(args: argparse.Namespace) -> int:
    """Executes the vault sync and returns a process exit code."""
    started = time.monotonic()
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    repo_root = Path(args.repo_root).resolve()

    requested_apps = [
        part.strip() for part in (args.apps or "all").split(",") if part.strip()
    ]
    if not requested_apps:
        requested_apps = ["all"]

    try:
        ecosystems = _resolve_ecosystems(repo_root, args.ecosystems)
    except ConfigError as err:
        return _config_failure(out_dir, str(err))

    custom_pins = _parse_custom_versions(args.custom_version)
    hf_override = (args.hf_dataset or "").strip()
    if hf_override and not HF_REPO_RE.fullmatch(hf_override):
        return _config_failure(
            out_dir, f"invalid --hf-dataset value {hf_override!r}"
        )
    env_hf_dataset = os.getenv(DEFAULT_HF_DATASET_ENV, "").strip()
    if (
        not hf_override
        and env_hf_dataset
        and not HF_REPO_RE.fullmatch(env_hf_dataset)
    ):
        return _config_failure(
            out_dir,
            f"invalid {DEFAULT_HF_DATASET_ENV} value {env_hf_dataset!r}",
        )

    plans, plan_errors, matched_tokens = _build_plans(
        repo_root=repo_root,
        ecosystems=ecosystems,
        requested_apps=requested_apps,
        selection=args.version_selection,
        custom_pins=custom_pins,
        hf_override=hf_override,
    )
    for error in plan_errors:
        error.setdefault("status", "failed")

    if "all" not in {token.casefold() for token in requested_apps}:
        missing = [
            token
            for token in requested_apps
            if token.casefold() not in matched_tokens
        ]
        if missing:
            return _config_failure(
                out_dir,
                "no enabled app matched: " + ", ".join(missing),
                plan_errors,
            )

    summary: dict[str, Any] = {
        "schema": 1,
        "generated_at": _utc_now(),
        "mode": "dry_run" if args.dry_run else (
            "download_only" if args.no_upload else "upload"
        ),
        "requested": {
            "ecosystems": ecosystems,
            "apps": requested_apps,
            "version_selection": args.version_selection,
            "download_source": args.download_source,
            "limit": args.limit,
            "prune_old_versions": bool(args.prune_old_versions),
        },
        "results": list(plan_errors),
        "counts": {},
    }

    if args.dry_run:
        if args.limit > 0:
            plans = plans[: args.limit]
        for plan in plans:
            summary["results"].append(
                _result_for_plan(
                    plan,
                    status="planned",
                    expected_filenames=[
                        f"{plan.filename_stem}{ext}"
                        for ext in ARTIFACT_EXTENSIONS
                    ],
                )
            )
            print(
                f"[PLAN] {plan.label} -> {plan.repo} "
                f"{plan.filename_stem}{{.apk,.xapk,.apkm,.apks}} "
                f"(bundle={bool(plan.app_data.get('force_bundle'))})"
            )
        summary["counts"] = {
            "planned": len(plans),
            "attempted": len(plans),
            "failed": len(plan_errors),
            "skipped": 0,
        }
        summary["duration_seconds"] = round(time.monotonic() - started, 1)
        _write_summary(out_dir / "vault-sync-summary.json", summary)
        _print_summary(summary)
        return 0 if plans else 1

    try:
        token, upload_enabled, apkmirror_available = _resolve_runtime(args)
    except ConfigError as err:
        return _config_failure(out_dir, str(err), plan_errors)

    pinned_filenames: set[str] = set()
    pins_complete = True
    if args.prune_old_versions:
        pinned_filenames, pinned_stem_count, pins_complete = (
            _pinned_filenames(repo_root)
        )
        if not pins_complete:
            print(
                "[WARN] Fleet pin scan was incomplete; disabling "
                "pruning for this run so no pinned version can be "
                "deleted based on a partial protection set."
            )
        if pins_complete and pinned_filenames:
            print(
                f"[INFO] Protecting {pinned_stem_count} pinned "
                "(package, version) pair(s) across all ecosystems "
                f"({len(pinned_filenames)} filename(s) including "
                "extensions) from pruning."
            )
    prune_enabled = bool(args.prune_old_versions and pins_complete)
    planned_filenames = {
        f"{plan.filename_stem}{extension}"
        for plan in plans
        for extension in ARTIFACT_EXTENSIONS
    } | pinned_filenames
    publisher = VaultPublisher(
        token=token,
        enabled=upload_enabled,
        keep_files=args.keep_files,
        out_dir=out_dir,
        prune_old_versions=prune_enabled,
        protected_filenames=planned_filenames,
    )

    if publisher.active:
        for repo in sorted({plan.repo for plan in plans}):
            if not publisher.prepare(repo):
                return _config_failure(
                    out_dir,
                    f"cannot access vault dataset {repo}",
                    plan_errors,
                )

    results = list(plan_errors)
    attempts = plans
    if publisher.active and not args.force:
        # Skip artifacts that are already vaulted before applying --limit so
        # repeated bounded runs keep advancing through the remaining apps.
        attempts = []
        for plan in plans:
            existing = publisher.existing(plan.repo, plan.filename_stem)
            if existing:
                print(f"[INFO] {plan.label}: already in vault as {existing}")
                results.append(
                    _result_for_plan(
                        plan,
                        status="already_present",
                        filename=existing,
                        source="vault",
                    )
                )
            else:
                attempts.append(plan)

    if args.limit > 0:
        attempts = attempts[: args.limit]

    limiter = RateLimiter(delay=0.0)
    interrupted = _execute_attempts(
        attempts,
        args,
        out_dir,
        limiter,
        publisher,
        apkmirror_available,
        results,
        started,
    )
    counts = Counter(result.get("status", "failed") for result in results)
    summary["results"] = results
    summary["counts"] = {
        "planned": len(plans),
        "attempted": len(attempts),
        "uploaded": counts.get("uploaded", 0),
        "already_present": counts.get("already_present", 0),
        "downloaded": counts.get("downloaded", 0),
        "pruned": publisher.pruned_count,
        "failed": counts.get("failed", 0),
        "skipped": counts.get("skipped", 0),
    }
    summary["interrupted"] = interrupted
    summary["duration_seconds"] = round(time.monotonic() - started, 1)
    _write_summary(out_dir / "vault-sync-summary.json", summary)
    _print_summary(summary)

    if counts.get("failed", 0) and not (
        counts.get("uploaded", 0)
        or counts.get("already_present", 0)
        or counts.get("downloaded", 0)
    ):
        return 1
    if args.strict and counts.get("failed", 0):
        return 1
    return 0


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parses vault sync CLI arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Fetch original APK/APKS/XAPK/APKM files into the HuggingFace "
            "source vault without patching or relabeling."
        )
    )
    parser.add_argument(
        "--ecosystems",
        default="all",
        help="Comma-separated ecosystem names, or all",
    )
    parser.add_argument(
        "--apps",
        default="all",
        help=(
            "Comma-separated app keys or ecosystem/app keys; all or blank "
            "uses every true app in the selected TOML files"
        ),
    )
    parser.add_argument(
        "--version-selection", choices=("stable", "beta"), default="stable"
    )
    parser.add_argument(
        "--arch",
        default="arm64-v8a",
        choices=("arm64-v8a", "armeabi-v7a", "x86", "x86_64", "universal"),
    )
    parser.add_argument(
        "--download-source",
        choices=("auto", "google_play", "apkmirror"),
        default="auto",
    )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--custom-version", default="")
    parser.add_argument("--hf-dataset", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--prune-old-versions",
        action="store_true",
        help=(
            "After a successful upload, delete older vault files for the "
            "same package using vault_manifest.json metadata"
        ),
    )
    parser.add_argument("--no-upload", action="store_true")
    parser.add_argument("--keep-files", action="store_true")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--retries", type=int, default=1)
    parser.add_argument("--delay-seconds", type=float, default=5.0)
    parser.add_argument(
        "--max-runtime-seconds", type=int, default=DEFAULT_MAX_RUNTIME_SECONDS
    )
    parser.add_argument("--output-dir", default="vault-downloads")
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    args = parser.parse_args(argv)

    if args.limit < 0:
        parser.error("--limit must be zero or positive")
    if args.retries < 0 or args.retries > 5:
        parser.error("--retries must be between 0 and 5")
    if args.delay_seconds < 0:
        parser.error("--delay-seconds must be zero or positive")
    if args.max_runtime_seconds < 0:
        parser.error("--max-runtime-seconds must be zero or positive")
    return args


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    return run(parse_arguments(argv))


if __name__ == "__main__":
    sys.exit(main())

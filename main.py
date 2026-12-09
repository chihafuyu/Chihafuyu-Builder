"""
Automated APK Downloader and Patcher using the CLI.
Modular architecture: Main Execution Entrypoint.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import ExitStack
from typing import Any

from core.apk_manifest import (
    read_manifest_info,
    target_version_candidates,
    versions_match,
)
from core.context import Context, RateLimiter
from core.repo_url import normalize_repo_url
from core.utils import (
    SUBPROCESS_TIMEOUT_SECONDS,
    _safe_filename,
    _sandboxed_env,
    get_scraper,
    is_patch_allowed,
    process_downloaded_file,
    run_java_tool,
    sanitize_source_url,
    update_options_json,
)
from scrapers import AVAILABLE_SCRAPERS

MAX_RUNTIME_SECONDS = 19800
ECOSYSTEM_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
ZERO_PATCH_RE = re.compile(
    r"(Applying\s+0\s+patches?|0\s+patches?\s+applied|No patches applied)",
    re.IGNORECASE,
)
GOOGLE_PACKAGE_PREFIX = "com.google."
FORCED_VERSION_SELECTIONS = frozenset({
    "beta", "pre-release", "latest", "experimental", "custom",
})
DOWNLOAD_SOURCE_LABELS = {
    "apkmirror": "APKMirror",
    "apkpure": "APKPure",
    "archive": "Archive.org",
    "direct": "Direct URL",
    "github": "GitHub Releases",
    "google_play": "Google Play",
    "huggingface": "HuggingFace",
}
# Allowlist of query parameters safe to log; signed tokens and tracking
# parameters are dropped before the URL reaches the build log.
SOURCE_URL_SAFE_QUERY_KEYS = frozenset({
    "id", "package", "app", "hl", "gl", "file", "filename",
})


def load_config(ecosystem_name: str) -> dict[str, Any]:
    """Loads ecosystem configuration from the specific JSON file."""
    if not ECOSYSTEM_NAME_RE.fullmatch(ecosystem_name):
        sys.exit(f"[FATAL] Invalid ecosystem name: {ecosystem_name!r}")
    config_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "ecosystem",
        f"{ecosystem_name}.json",
    )
    if not os.path.isfile(config_path):
        sys.exit(f"[FATAL] '{config_path}' not found.")
    try:
        with open(config_path, "r", encoding="utf-8") as c_file:
            data = json.load(c_file)
    except (OSError, json.JSONDecodeError) as err:
        sys.exit(f"[FATAL] Failed to load config: {err}")
    if not isinstance(data, dict):
        sys.exit(f"[FATAL] {ecosystem_name}.json must contain a JSON object.")
    if ecosystem_name not in data:
        sys.exit(f"[FATAL] Root key '{ecosystem_name}' missing in {config_path}.")
    return data[ecosystem_name]


def _clear_download_source(ctx: Context) -> None:
    """Clears provenance so failed downloads cannot leak stale metadata."""
    ctx.original_name = ""
    ctx.source_name = ""
    ctx.source_url = ""
    if hasattr(ctx, "failure_reason"):
        ctx.failure_reason = ""
    if hasattr(ctx, "failure_transient"):
        ctx.failure_transient = True


def _discard_invalid_artifact(
    ctx: Context, path: str, reason: str, *, transient: bool
) -> None:
    """Deletes a rejected artifact and resets download provenance."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
    _clear_download_source(ctx)
    ctx.failure_reason = reason
    if hasattr(ctx, "failure_transient"):
        ctx.failure_transient = transient


def _finalize_download(ctx: Context, raw_path: str) -> str | None:
    """Processes a scraper result while validating package and version."""
    fallback_name = os.path.basename(raw_path)
    path = process_downloaded_file(raw_path)
    if not path:
        _clear_download_source(ctx)
        return None
    target_pkg = str(getattr(ctx, "pkg", "") or "").strip()
    target_vers = target_version_candidates(ctx)
    if target_pkg or target_vers:
        if not zipfile.is_zipfile(path):
            print(
                "[WARN] Downloaded artifact is not a valid ZIP/APK container; "
                "discarding."
            )
            _discard_invalid_artifact(
                ctx,
                path,
                "downloaded artifact is not a valid ZIP/APK container",
                transient=True,
            )
            return None
        info = read_manifest_info(path)
        if target_pkg and (not info.package or info.package != target_pkg):
            print(
                f"[WARN] Downloaded package {info.package!r} does not match "
                f"expected {target_pkg!r}; discarding."
            )
            _discard_invalid_artifact(
                ctx,
                path,
                f"downloaded package {info.package or '?'} != {target_pkg}",
                transient=False,
            )
            return None
        if target_vers:
            if not info.version_name:
                print(
                    "[WARN] Downloaded artifact versionName could not be "
                    "verified; discarding."
                )
                _discard_invalid_artifact(
                    ctx,
                    path,
                    "downloaded artifact versionName could not be verified",
                    transient=False,
                )
                return None
            if not versions_match(info.version_name, target_vers):
                expected_label = getattr(ctx, "target_ver", "") or target_vers[0]
                print(
                    f"[WARN] Downloaded version {info.version_name!r} does not "
                    f"match expected {expected_label!r}; discarding."
                )
                _discard_invalid_artifact(
                    ctx,
                    path,
                    f"downloaded version {info.version_name!r} != {expected_label}",
                    transient=False,
                )
                return None
    if not ctx.original_name:
        ctx.original_name = fallback_name
    return path


def _reset_download_source(ctx: Context, source_name: str) -> None:
    """Switches provenance to a new source, clearing stale fallback metadata."""
    _clear_download_source(ctx)
    ctx.source_name = DOWNLOAD_SOURCE_LABELS.get(source_name, source_name)


def download_apk(ctx: Context, args: Any) -> str | None:
    """Downloads target APK via fallback sources or primary scraper."""
    if not ctx.target_ver or ctx.target_ver.lower() == "any":
        print(
            f"[INFO] '{ctx.pkg}' resolves to 'Any'. Skipping (requires explicit version).",
            flush=True,
        )
        return None

    os.makedirs(ctx.pkg_dir, exist_ok=True)

    def _attempt(src_name: str) -> str | None:
        """Runs one scraper tier, isolating construction/scrape crashes."""
        _reset_download_source(ctx, src_name)
        try:
            with AVAILABLE_SCRAPERS[src_name]() as scraper_instance:
                path = scraper_instance.scrape(ctx)
                return _finalize_download(ctx, path) if path else None
        except Exception as err:  # pylint: disable=broad-exception-caught
            # A crashing tier (including its constructor, e.g. a broken
            # FlareSolverr session) must not abort the remaining
            # fallback sources for this app.
            if hasattr(ctx, "failure_reason"):
                ctx.failure_reason = f"{type(err).__name__}: {err}"
            if hasattr(ctx, "failure_transient"):
                ctx.failure_transient = True
            print(
                f"[WARN] Scraper tier '{src_name}' crashed "
                f"({type(err).__name__}): {err}; trying next source."
            )
            return None

    reasons: list[str] = []
    req_source = args.download_source.lower()
    if req_source in AVAILABLE_SCRAPERS:
        finalized = _attempt(req_source)
        if finalized:
            return finalized
        detail = getattr(ctx, "failure_reason", "") or "returned nothing"
        reasons.append(f"{req_source}: {detail}")
        print(
            f"[INFO] Primary source '{req_source}' failed ({detail}); falling back."
        )

    fallback_order = [
        "direct", "github", "huggingface", "apkmirror",
        "archive", "apkpure", "google_play",
    ]

    for src_name in fallback_order:
        if src_name in AVAILABLE_SCRAPERS and src_name != req_source:
            finalized = _attempt(src_name)
            if finalized:
                return finalized
            detail = getattr(ctx, "failure_reason", "")
            if detail:
                reasons.append(f"{src_name}: {detail}")

    summary = f" ({'; '.join(reasons)})" if reasons else ""
    print(f"[FATAL] Exhausted sources or specific source failed for {ctx.pkg}{summary}.")
    _clear_download_source(ctx)
    return None


def _normalize_repo_url(repo: str) -> str:
    """Normalizes a repository identifier into a safe HTTPS URL."""
    return normalize_repo_url(repo)


def write_changelog(
    args: Any, apps_patched: list, workspace: str, clean_ver: str
) -> None:
    """Writes the patched apps changelog to a markdown file."""
    log_path = os.path.join(workspace, "changelog.md")
    cli_version = args.cli_version if args.cli_version else "Unknown"
    repo_url = _normalize_repo_url(args.repo_url)

    has_google_apps = any(
        str(app.get("package", "")).startswith(GOOGLE_PACKAGE_PREFIX)
        for app in apps_patched
    )

    with open(log_path, "w", encoding="utf-8") as f_obj:
        f_obj.write(f"## Automatically Patched Applications ({args.ecosystem})\n\n")
        if (args.is_prerelease or "").lower() == "true":
            f_obj.write("> [!WARNING]\n")
            f_obj.write("> **Patched using pre-release tools. Use with caution.**\n\n")

        f_obj.write("Generated using:\n")
        if clean_ver and clean_ver != "unknown":
            f_obj.write(
                f"- Patches version **v{clean_ver}** from `{args.ecosystem}`. "
            )
        else:
            f_obj.write(f"- Patches from `{args.ecosystem}`. ")
        if repo_url:
            f_obj.write(f"Source: [Repository]({repo_url})\n")
        else:
            f_obj.write("Source: (repository URL not provided)\n")
        f_obj.write(
            f"- CLI version **v{cli_version.lstrip('v')}** from `morphe-desktop`. "
        )
        f_obj.write(
            "Source: [Repository](https://github.com/MorpheApp/morphe-desktop)\n\n"
        )

        f_obj.write("### Apps:\n")
        for app in apps_patched:
            b_str = f" (Build: {app['build']})" if app.get("build") else ""
            line = (
                f"- **{app['name']}** "
                f"(v{app['version']}{b_str} - `{app['arch']}`)\n"
            )
            f_obj.write(line)

        if has_google_apps:
            f_obj.write("\n---\n### ⚠️ microG Required\n")
            f_obj.write(
                f"For Google Apps, install [microG-RE]({args.microg_url}).\n"
            )


def _parse_custom_versions(ver_str: str) -> dict:
    """Parses custom version arguments into a dictionary."""
    if not ver_str:
        return {}
    if "=" not in ver_str:
        return {"_global": ver_str.strip()}
    versions = {}
    for pair in ver_str.split(","):
        key, sep, val = (part.strip() for part in pair.partition("="))
        if sep and key and val:
            versions[key] = val
        elif pair.strip():
            print(
                f"[WARN] Ignoring malformed custom version entry: {pair.strip()!r}"
            )
    return versions


def _apply_custom_version_code(app_data: dict, raw: str, arch: str) -> dict:
    """Returns a shallow copy of app_data with version_codes overridden when
    the caller supplies an explicit version code.

    The override is intentionally arch-agnostic: when the user manually pins
    a version they know the exact code for, that same code is injected under
    every arch key (including the separator variants) so every scraper tier
    that inspects version_codes will see a consistent value regardless of which
    architecture was selected at workflow-dispatch time.

    When *raw* is empty or non-numeric the original app_data is returned
    unchanged so the JSON fallback continues to apply.
    """
    code = raw.strip() if raw else ""
    if not code:
        return app_data
    if not code.isdecimal():
        print(
            f"[WARN] custom_version_code {code!r} is not a plain integer; "
            "ignoring and falling back to JSON version code."
        )
        return app_data

    # Build a version_codes map that covers every arch-key variant used by
    # _resolve_ver_code() in tier1_apkmirror.py (underscore and hyphen forms).
    arch_variants = {arch, arch.replace("_", "-"), arch.replace("-", "_")}
    existing = dict(app_data.get("version_codes") or {})
    overridden = {**existing, **{k: int(code) for k in arch_variants}}

    print(
        f"[INFO] Custom version code override applied: {code} "
        f"(arch variants: {sorted(arch_variants)})"
    )
    return {**app_data, "version_codes": overridden}


def _get_apk_output_path(
    app_info: tuple[str, str, str],
    args: Any,
    state: dict,
) -> str:
    """Constructs the release path for the patched APK."""
    app, ver, arch = app_info
    stem_parts = [
        _safe_filename(app),
        _safe_filename(args.ecosystem),
        f"{_safe_filename(ver)}-{_safe_filename(arch)}",
    ]
    if state["clean_ver"] and state["clean_ver"] != "unknown":
        stem_parts.append(f"patches_{_safe_filename(state['clean_ver'])}")
    stem_parts.append("patched")
    stem = "_".join(stem_parts)
    return os.path.join(state["out_dir"], f"{stem}.apk")


def _get_staging_path(app_name: str, state: dict, ext: str) -> str:
    """Staging path for per-app log/options before ecosystem aggregation."""
    safe = _safe_filename(app_name)
    return os.path.join(state["staging_dir"], f"{safe}.{ext}")


def _get_java_heap_size() -> str:
    """Calculates Java heap size dynamically based on available system RAM."""
    try:
        page_size = os.sysconf('SC_PAGE_SIZE')
        page_count = os.sysconf('SC_PHYS_PAGES')
        total_ram_gb = (page_size * page_count) / (1024 ** 3)

        heap_gb = int(max(2, min(8, total_ram_gb // 2)))
        return f"-Xmx{heap_gb}G"
    except (ValueError, OSError, AttributeError):
        return "-Xmx4G"


def _parse_list_patches_output(output: str) -> list[dict[str, Any]]:
    """Parses Morphe CLI ``list-patches`` output into structured patch records."""
    patches: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_compat = False
    in_versions = False

    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        if not raw_line.startswith("\t"):
            in_versions = False
            if raw_line.startswith("Index: "):
                if current is not None:
                    patches.append(current)
                    current = None
                in_compat = False
            elif raw_line.startswith("Name: "):
                if current is not None:
                    patches.append(current)
                current = {
                    "name": raw_line[6:].strip(),
                    "enabled": False,
                    "packages": [],
                }
                in_compat = False
            elif current is not None:
                if raw_line.startswith("Enabled: "):
                    current["enabled"] = (
                        raw_line[9:].strip().lower() == "true"
                    )
                    in_compat = False
                elif raw_line == "Compatible packages:":
                    in_compat = True
                elif stripped:
                    in_compat = False
            continue

        if current is None or not in_compat:
            continue

        if not raw_line.startswith("\t\t"):
            in_versions = False
            if stripped.startswith("Package name: "):
                pkg_label = stripped[len("Package name: "):].strip()
                pkg_name = None if pkg_label == "(universal)" else pkg_label
                current["packages"].append({"package": pkg_name, "versions": []})
            elif stripped == "Compatible versions:" and current["packages"]:
                in_versions = True
        elif in_versions and current["packages"] and stripped:
            current["packages"][-1]["versions"].append(stripped)

    if current is not None:
        patches.append(current)
    return patches


def _is_patch_enabled_for_app(
    patch_name: str, default_enabled: bool, app_data: dict
) -> bool:
    """Predicts whether *patch_name* stays enabled after options injection."""
    allowed_prefixes = app_data.get("allowed_patch_prefixes") or ()
    allowed_names = app_data.get("allowed_patch_names") or ()
    if not is_patch_allowed(patch_name, allowed_prefixes, allowed_names):
        return False

    exc_list = app_data.get("exclusive_patches") or ()
    enabled = (patch_name in exc_list) if exc_list else default_enabled

    overrides = app_data.get("options_override") or {}
    lower_name = patch_name.lower()
    for ov_name, ov_val in overrides.items():
        if (
            ov_name.lower() == lower_name
            and isinstance(ov_val, dict)
            and "enabled" in ov_val
        ):
            enabled = bool(ov_val["enabled"])
            break
    return enabled


def _patches_cover_target_version(
    parsed_patches: list[dict[str, Any]], app_data: dict, target_ver: str
) -> bool:
    """Returns True when every enabled version-pinned patch supports *target_ver*."""
    pkg = app_data.get("package")
    if not pkg or not target_ver:
        return False

    active_count = 0
    for patch in parsed_patches:
        if not _is_patch_enabled_for_app(
            patch["name"], patch["enabled"], app_data
        ):
            continue

        packages = patch.get("packages") or []
        if not packages:
            active_count += 1
            continue

        matching = [
            entry for entry in packages
            if entry.get("package") in (pkg, None)
        ]
        if not matching:
            continue

        active_count += 1
        if any(not entry.get("versions") for entry in matching):
            continue

        supported_versions = {
            ver for entry in matching for ver in entry.get("versions", ())
        }
        if target_ver not in supported_versions:
            return False

    return active_count > 0


def _resolve_force_compat(
    args: Any, app_data: dict, target_ver: str
) -> bool:
    """Determines whether Morphe CLI needs ``--force`` for *target_ver*."""
    if args.version_selection.lower() in FORCED_VERSION_SELECTIONS:
        return True

    patches_track = getattr(args, "patches_track", "Stable") or "Stable"
    if patches_track.strip().lower() == "stable":
        return False

    if not target_ver or target_ver.strip().lower() == "any":
        return True

    cli_path = os.path.abspath(args.cli)
    patches_path = os.path.abspath(args.patches)
    if not (os.path.isfile(cli_path) and os.path.isfile(patches_path)):
        return True

    fd, probe_out = tempfile.mkstemp(prefix="list-patches-", suffix=".txt")
    os.close(fd)
    try:
        cmd = [
            "java", "-jar", cli_path, "list-patches",
            "--patches", patches_path,
            "--filter-package-name", app_data["package"],
            "--with-packages",
            "--with-versions",
            "--include-experimental",
            "--out", probe_out,
        ]
        res = run_java_tool(cmd, tag=f"list-patches ({app_data['package']})")
        if res is None or res.returncode != 0 or not os.path.isfile(probe_out):
            print(
                f"[WARN] Could not probe bundle compatibility for "
                f"{app_data['package']}; keeping --force."
            )
            return True
        with open(probe_out, "r", encoding="utf-8", errors="replace") as f_obj:
            parsed = _parse_list_patches_output(f_obj.read())
    except OSError as err:
        print(f"[WARN] Compatibility probe failed: {err}; keeping --force.")
        return True
    finally:
        if os.path.exists(probe_out):
            os.remove(probe_out)

    if _patches_cover_target_version(parsed, app_data, target_ver):
        print(
            f"[INFO] Bundle already supports {app_data['package']} "
            f"{target_ver}; skipping --force."
        )
        return False

    print(
        f"[INFO] Bundle does not declare {target_ver} across all enabled "
        "patches; enabling --force."
    )
    return True


def _keystore_config_error(args: Any) -> str | None:
    """Returns an error message when keystore settings are only partial.

    Signing with the Morphe CLI needs the keystore path, entry alias, and
    password together. Supplying only some of them must fail loudly
    instead of silently falling back to the public default keystore,
    which would change the APK signature without any warning.
    """
    supplied = {
        "--keystore": getattr(args, "keystore", "") or "",
        "--ks-alias": getattr(args, "ks_alias", "") or "",
        "--ks-pass": getattr(args, "ks_pass", "") or "",
    }
    if not any(supplied.values()):
        return None
    missing = [name for name, value in supplied.items() if not value]
    if not missing:
        return None
    return (
        "incomplete keystore configuration "
        f"(missing: {', '.join(missing)}); provide --keystore, "
        "--ks-alias and --ks-pass together, or omit all three to use "
        "the Morphe default keystore."
    )


def build_patch_command(
    args: Any,
    app_data: dict,
    paths: tuple,
    target_arch: str,
    *,
    force_compat: bool | None = None,
) -> list[str]:
    """Builds the CLI shell command including exclusive patch parameters.

    Every path argument is normalized to an absolute path so relative paths
    remain valid regardless of the working directory used by the patcher.
    """
    keystore_error = _keystore_config_error(args)
    if keystore_error:
        raise ValueError(keystore_error)
    heap_opt = _get_java_heap_size()
    apk_path, options_path, out_path = (os.path.abspath(p) for p in paths)

    cmd = [
        "java", heap_opt, "-jar", os.path.abspath(args.cli), "patch",
        "--patches", os.path.abspath(args.patches),
        "--options-file", options_path,
        "--out", out_path,
    ]
    patches_track = getattr(args, "patches_track", "Stable") or "Stable"
    if force_compat is None:
        force_compat = (
            args.version_selection.lower() in FORCED_VERSION_SELECTIONS
            or patches_track.strip().lower() != "stable"
        )
    if force_compat:
        cmd.append("--force")

    strip_flag = app_data.get("strip")
    if strip_flag and target_arch.lower() not in ("universal", "noarch"):
        cmd.extend(["--striplibs", target_arch])

    if args.continue_on_error.lower() == "true":
        cmd.append("--continue-on-error")

    if args.keystore and args.ks_alias and args.ks_pass:
        cmd.extend([
            "--keystore", os.path.abspath(args.keystore),
            "--keystore-entry-alias", args.ks_alias,
            "--keystore-password", args.ks_pass,
            "--keystore-entry-password", args.ks_pass,
        ])
        if args.signer:
            cmd.extend(["--signer", args.signer])

    exc_list = app_data.get("exclusive_patches", [])
    if exc_list:
        print("[INFO] Exclusive mode detected. Generating targeted patch command...")
        cmd.append("--exclusive")
        for patch_name in exc_list:
            cmd.extend(["-e", patch_name])

    cmd.append(apk_path)
    return cmd


def execute_patch_cli(
    patch_cmd: list[str], log_path: str | None = None
) -> tuple[int, bool]:
    """Executes the patch CLI under a credential-free env with a hard timeout."""
    zero_patches = False

    with ExitStack() as stack:
        log_handle = None
        if log_path:
            try:
                log_handle = stack.enter_context(
                    open(log_path, "w", encoding="utf-8")
                )
            except OSError as err:
                print(f"[WARN] Could not open patch log {log_path}: {err}")

        try:
            with subprocess.Popen(
                patch_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=_sandboxed_env(),
            ) as proc:

                def _stream_output() -> None:
                    nonlocal zero_patches
                    if proc.stdout is None:
                        return
                    try:
                        for line in proc.stdout:
                            try:
                                print(line, end="")
                                if log_handle is not None:
                                    log_handle.write(line)
                            except (OSError, ValueError):
                                # Log handle may be closed when the
                                # join below times out; stop streaming
                                # instead of dying inside the thread.
                                return
                            if ZERO_PATCH_RE.search(line):
                                zero_patches = True
                    except (OSError, ValueError):
                        return

                reader = threading.Thread(target=_stream_output, daemon=True)
                reader.start()

                try:
                    proc.wait(timeout=SUBPROCESS_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    print(
                        f"[ERROR] Patch CLI timed out after "
                        f"{SUBPROCESS_TIMEOUT_SECONDS}s. Killing."
                    )
                    proc.kill()
                    proc.wait()
                    reader.join(timeout=5)
                    return 124, zero_patches

                reader.join(timeout=5)
                return proc.returncode, zero_patches
        except OSError as err:
            print(f"[ERROR] Failed to execute patch CLI: {err}")
            return 127, zero_patches


def _generate_options_json(
    app_name: str, args: Any, app_data: dict, workspace: str
) -> str | None:
    """Generates options.json required for patching."""
    json_file = os.path.join(workspace, f"{_safe_filename(app_name)}-options.json")
    cmd = [
        "java", "-jar", os.path.abspath(args.cli), "options-create",
        "--patches", os.path.abspath(args.patches),
        "--out", os.path.abspath(json_file),
        "--filter-package-name", app_data["package"],
    ]
    res = run_java_tool(cmd, tag=f"options-create ({app_name})")

    if res is None:
        print(f"[ERROR] options-create timed out for {app_name}.")
        return None

    if res.returncode != 0:
        err_out = (res.stderr or res.stdout or "").strip()[:1000]
        print(f"[WARN] CLI options-create failed (exit {res.returncode}): {err_out}")

    if not os.path.isfile(json_file):
        print(f"[ERROR] options.json was not produced at {json_file}.")
        return None

    exc_list = app_data.get("exclusive_patches", [])
    allowed_prefixes = app_data.get("allowed_patch_prefixes") or []
    allowed_names = app_data.get("allowed_patch_names") or []
    if (
        exc_list
        or app_data.get("options_override")
        or allowed_prefixes
        or allowed_names
    ):
        if exc_list:
            print(f"[INFO] Forcing strict exclusive options mapping for {app_name}...")
        update_options_json(
            json_file,
            app_data.get("options_override", {}),
            exclusive_patches=exc_list,
            allowed_patch_prefixes=allowed_prefixes,
            allowed_patch_names=allowed_names,
        )
    return json_file


def _resolve_target_version(app_data: dict, args: Any, custom_ver: str) -> str:
    """Resolves target version safely avoiding index errors from empty fallbacks."""
    t_ver = custom_ver if custom_ver else (app_data.get("stable") or [""])[0]

    if args.version_selection.lower() in (
        "beta", "pre-release", "latest", "experimental",
    ):
        beta_list = app_data.get("beta") or []
        if beta_list:
            t_ver = beta_list[0]
        else:
            stable_list = app_data.get("stable") or [t_ver]
            t_ver = stable_list[0] if stable_list else t_ver

    # Sanitize spaces to prevent awkward filenames (e.g. "351.11 - Stable")
    if t_ver and " " in t_ver:
        t_ver = t_ver.replace(" ", "_")

    return t_ver


def _export_options_snapshot(json_file: str, out_opts: str) -> bool:
    """Copies the generated options.json to the staging folder."""
    try:
        shutil.copy2(json_file, out_opts)
        print(f"[INFO] Staged options snapshot: {os.path.basename(out_opts)}")
        return True
    except OSError as err:
        print(f"[WARN] Could not stage options.json: {err}")
        return False


def _prepare_patch_inputs(
    app_info: tuple[str, str, str],
    args: Any,
    app_data: dict,
    state: dict,
) -> dict | None:
    """Downloads APK, generates options, and returns a bundle of paths."""
    app_name, t_ver, arch = app_info

    session = get_scraper()
    try:
        ctx = Context(
            session,
            app_data,
            t_ver,
            arch,
            state["in_dir"],
            RateLimiter(delay=3.0),
        )
        apk_path = download_apk(ctx, args)
    finally:
        session.close()

    if not apk_path:
        return None

    json_file = _generate_options_json(app_name, args, app_data, state["workspace"])
    if not json_file:
        return None

    return {
        "apk": apk_path,
        "options": json_file,
        "out_apk": _get_apk_output_path(app_info, args, state),
        "original_name": ctx.original_name,
        "source_name": ctx.source_name,
        "source_url": ctx.source_url,
    }


def process_single_app(
    app_name: str,
    args: Any,
    app_data: dict,
    state: dict,
) -> None:
    """Processes a single application for downloading and patching safely."""
    custom_ver = (
        state["custom_vers"].get(app_name)
        or state["custom_vers"].get("_global", "")
    )
    custom_code = (
        state["custom_codes"].get(app_name)
        or state["custom_codes"].get("_global", "")
    )
    t_ver = _resolve_target_version(app_data, args, custom_ver)

    forced_arch = app_data.get("force_arch")
    if forced_arch and forced_arch != args.arch:
        print(
            f"[WARN] {app_name}: force_arch={forced_arch!r} overrides "
            f"--arch={args.arch!r}."
        )
        arch = forced_arch
    else:
        arch = args.arch

    # When the caller pins a specific version they can also supply the matching
    # version code so the APKMirror scraper finds the right build variant
    # instead of falling back to (or mismatching against) the JSON value.
    if custom_ver and custom_code:
        app_data = _apply_custom_version_code(app_data, custom_code, arch)
    elif custom_code:
        print(
            f"[WARN] {app_name}: custom_version_code {custom_code!r} ignored "
            "because no custom_version was provided for this app."
        )

    print(f"\n--- {app_name} ({app_data['package']}) ---")

    app_info = (app_name, t_ver, arch)
    bundle = _prepare_patch_inputs(app_info, args, app_data, state)
    if bundle is None:
        return

    provenance = {
        "original_name": bundle.get("original_name", ""),
        "source_name": bundle.get("source_name", ""),
        "source_url": bundle.get("source_url", ""),
    }

    _export_options_snapshot(
        bundle["options"], _get_staging_path(app_name, state, "options")
    )

    force_compat = _resolve_force_compat(args, app_data, t_ver)
    print("[INFO] Patching via CLI...")
    cmd = build_patch_command(
        args,
        app_data,
        (bundle["apk"], bundle["options"], bundle["out_apk"]),
        arch,
        force_compat=force_compat,
    )
    ret_code, zero_patches = execute_patch_cli(
        cmd, log_path=_get_staging_path(app_name, state, "log")
    )

    success = ret_code == 0 and not zero_patches
    status = (
        "success" if success
        else "No patches applied (incompatible)" if zero_patches
        else f"Exit code {ret_code}"
    )

    if success:
        print(f"\n[INFO] SUCCESS: {app_name}")
        state["success"].append({
            "name": app_name,
            "package": app_data["package"],
            "version": t_ver,
            "build": app_data.get("version_codes", {}).get(arch),
            "arch": arch,
            **provenance,
        })
    else:
        print(f"\n[ERROR] FAILED: {app_name}. Reason: {status}")
        if os.path.exists(bundle["out_apk"]):
            os.remove(bundle["out_apk"])

    state["attempted"].append({
        "name": app_name,
        "package": app_data["package"],
        "version": t_ver,
        "arch": arch,
        "status": status,
        **provenance,
    })


def _sanitize_source_url(url: str) -> str:
    """Keeps identifier parameters while dropping credentials from a URL.

    Google Play needs its ``?id=<package>`` parameter to produce a working
    link, while APKMirror download pages carry a one-time ``key`` token.
    A small allowlist preserves the former without ever logging the latter.
    """
    return sanitize_source_url(url, SOURCE_URL_SAFE_QUERY_KEYS)


def _format_download_source(entry: dict) -> str:
    """Returns a human-readable 'Downloaded from' value for an app entry."""
    source = entry.get("source_name") or ""
    url = entry.get("source_url") or ""
    if not url:
        return source
    clean_url = _sanitize_source_url(url)
    return f"{source} ({clean_url})" if source else clean_url


def _build_log_block(entry: dict, state: dict) -> str:
    """Builds a single delimited log block for one app."""
    tmp_log = _get_staging_path(entry["name"], state, "log")
    original_name = entry.get("original_name") or ""
    source = _format_download_source(entry)
    provenance = ""
    if original_name:
        provenance += f"Original app name: {original_name}\n"
    if source:
        provenance += f"Downloaded from: {source}\n"
    header = (
        "=" * 60 + "\n"
        f"App: {entry['name']} ({entry['package']})\n"
        + provenance
        + f"Version: {entry['version']} | Arch: {entry['arch']}\n"
        f"Status: {entry['status']}\n"
        + "=" * 60 + "\n\n"
    )
    if os.path.isfile(tmp_log):
        with open(tmp_log, "r", encoding="utf-8") as f_obj:
            body = f_obj.read()
    else:
        body = "(no log captured)\n"
    return header + body


def _read_staged_options(app_name: str, state: dict) -> Any:
    """Reads a staged options.json for one app, or returns an error marker."""
    tmp_opts = _get_staging_path(app_name, state, "options")
    if not os.path.isfile(tmp_opts):
        return {"_error": "no options captured"}
    try:
        with open(tmp_opts, "r", encoding="utf-8") as f_obj:
            return json.load(f_obj)
    except (OSError, json.JSONDecodeError) as err:
        return {"_error": str(err)}


def _aggregate_exports(args: Any, state: dict) -> None:
    """Merges per-app logs and options into single ecosystem-wide files."""
    if not state["attempted"]:
        return

    eco = _safe_filename(args.ecosystem)
    out_dir = state["out_dir"]

    agg_log = os.path.join(out_dir, f"{eco}_log.txt")
    with open(agg_log, "w", encoding="utf-8") as f_obj:
        for index, entry in enumerate(state["attempted"]):
            if index:
                f_obj.write("\n")
            f_obj.write(_build_log_block(entry, state))

    merged = {
        e["name"]: _read_staged_options(e["name"], state)
        for e in state["attempted"]
    }
    agg_opts = os.path.join(out_dir, f"{eco}_options.json")
    with open(agg_opts, "w", encoding="utf-8") as f_obj:
        json.dump(merged, f_obj, indent=2, ensure_ascii=False)

    print(f"[INFO] Aggregated exports: {os.path.basename(agg_log)}")
    print(f"[INFO] Aggregated exports: {os.path.basename(agg_opts)}")


def _process_app_loop(args: Any, state: dict) -> None:
    """Iterates over the app list, dispatching each to process_single_app."""
    total = len(state["app_list"])
    for idx, app_name in enumerate(state["app_list"]):
        if time.monotonic() - state["start_time"] > MAX_RUNTIME_SECONDS:
            print("\n[WARN] ⏱️ Maximum runtime limit (5.5 hours) reached!")
            print("[WARN] Stopping gracefully to preserve generated artifacts...")
            break

        if app_name not in state["eco_apps"]:
            print(f"[WARN] App '{app_name}' not found in ecosystem config; skipping.")
            continue

        app_data = state["eco_apps"][app_name]
        try:
            process_single_app(app_name, args, app_data, state)
        except Exception as err:
            print(f"\n[ERROR] UNEXPECTED: {app_name}. Reason: {err}")
            state["attempted"].append({
                "name": app_name,
                "package": app_data.get("package", app_name),
                "version": "",
                "arch": args.arch,
                "status": f"Unexpected failure: {err}",
            })

        if idx < total - 1:
            time.sleep(5)


def _resolve_app_list(apps_arg: str, eco_apps: dict) -> list[str]:
    """Resolves the --apps argument into a concrete list of app keys.

    Supports the reserved token `all` (alone or mixed with other names),
    tolerates surrounding whitespace, and de-duplicates while preserving
    the input order.
    """
    raw = [a.strip() for a in apps_arg.split(",") if a.strip()]
    if not raw:
        return []
    if any(a.lower() == "all" for a in raw):
        return list(eco_apps.keys())

    seen: dict[str, None] = {}
    for name in raw:
        seen.setdefault(name, None)
    return list(seen)


def run_patcher(args: Any) -> None:
    """Main execution function handling the patching loop with graceful timeout."""
    keystore_error = _keystore_config_error(args)
    if keystore_error:
        sys.exit(f"[FATAL] {keystore_error}")
    workspace = f"./{_safe_filename(args.ecosystem)}"
    in_dir = f"{workspace}/Input"
    out_dir = f"{workspace}/Output"
    staging_dir = f"{workspace}/Staging"
    clean_ver = (
        args.patches_version.lstrip("v") if args.patches_version else "unknown"
    )
    for d in (in_dir, out_dir, staging_dir):
        os.makedirs(d, exist_ok=True)

    print(f"=== INITIALIZING WORKSPACE: {args.ecosystem.upper()} ===")
    eco_config = load_config(args.ecosystem)
    eco_apps = eco_config.get("apps")
    if not isinstance(eco_apps, dict):
        sys.exit(f"[FATAL] '{args.ecosystem}' has no valid 'apps' config.")

    app_list = _resolve_app_list(args.apps, eco_apps)
    if not app_list:
        sys.exit(f"[FATAL] No apps resolved from --apps={args.apps!r}")

    state = {
        "in_dir": in_dir,
        "out_dir": out_dir,
        "staging_dir": staging_dir,
        "workspace": workspace,
        "clean_ver": clean_ver,
        "success": [],
        "attempted": [],
        "eco_apps": eco_apps,
        "app_list": app_list,
        "custom_vers": _parse_custom_versions(args.custom_version),
        "custom_codes": _parse_custom_versions(getattr(args, "custom_version_code", "")),
        "start_time": time.monotonic(),
    }

    _process_app_loop(args, state)

    _aggregate_exports(args, state)

    if state["success"]:
        write_changelog(args, state["success"], workspace, clean_ver)
    else:
        failed = ", ".join(
            f"{entry['name']} ({entry['status']})"
            for entry in state["attempted"]
        ) or "no apps were processed"
        sys.exit(
            f"[FATAL] No apps were patched successfully. "
            f"Attempted: {failed}"
        )


def parse_arguments() -> Any:
    """Parses command line arguments."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--ecosystem", required=True)
    parser.add_argument("--apps", required=True)
    parser.add_argument("--arch", required=True)
    parser.add_argument("--version-selection", required=True)
    parser.add_argument("--custom-version", default="")
    parser.add_argument("--custom-version-code", default="")
    parser.add_argument("--download-source", default="default")
    parser.add_argument(
        "--continue-on-error", choices=("true", "false"), default="false"
    )
    parser.add_argument(
        "--microg-url",
        default="https://github.com/MorpheApp/MicroG-RE/releases/latest",
    )
    parser.add_argument("--cli", required=True)
    parser.add_argument("--cli-version", default="")
    parser.add_argument("--patches", required=True)
    parser.add_argument("--patches-version", required=True)
    parser.add_argument("--patches-track", default="Stable")
    parser.add_argument("--repo-url", required=True)
    parser.add_argument("--keystore")
    parser.add_argument("--ks-alias")
    parser.add_argument("--ks-pass")
    parser.add_argument("--signer")
    parser.add_argument("--is-prerelease", default="false")
    return parser.parse_args()


if __name__ == "__main__":
    run_patcher(parse_arguments())

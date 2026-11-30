"""Tier 9 Scraper: Google Play via Apkeep with gplay-apk-downloader fallback."""

from __future__ import annotations

import atexit
import base64
import binascii
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

from core.apk_manifest import read_version_name, versions_match
from core.context import Context, clear_failure_reason, set_failure_reason
from core.utils import (
    SUBPROCESS_TIMEOUT_SECONDS,
    _safe_filename,
    _sandboxed_env,
    copy_first_match,
    resolve_ver_code,
    run_apkeep,
)
from .base import BaseScraper


BUNDLE_EXTENSIONS = ("*.xapk", "*.apkm", "*.apks", "*.zip")
# AUTH tokens issued by dispenser services (e.g. Aurora Store) start
# with this prefix. AAS tokens obtained via the OAuth flow do not.
AUTH_TOKEN_PREFIX = "ya29."
DEFAULT_GPLAY_DOWNLOADER_DIR = "/opt/gplay-apk-downloader"
_GPLAY_DL_ARCH_MAP = {
    "arm64-v8a": "arm64",
    "armeabi-v7a": "armv7",
    "universal": "arm64",
}
_AUTH_CACHE_DIRS: dict[str, str] = {}
_LAST_CLI_DIAGNOSTIC = {"text": "", "status": ""}


def _combined_cli_output(res: subprocess.CompletedProcess) -> str:
    """Combines non-empty stdout and stderr from a subprocess result."""
    parts = [
        part.strip()
        for part in (getattr(res, "stdout", "") or "", getattr(res, "stderr", "") or "")
        if part and part.strip()
    ]
    return "\n".join(parts)


def _last_nonempty_line(text: str, limit: int = 180) -> str:
    """Returns a concise single-line tail from CLI output."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    tail = lines[-1]
    return tail if len(tail) <= limit else f"{tail[: limit - 3]}..."


def _classify_play_output(
    raw_output: str, *, tool: str, ver_code: str = ""
) -> tuple[str, bool]:
    """Translates raw Play tool output into a human-readable reason and retry flag."""
    text = (raw_output or "").strip()
    lower = text.casefold()
    vc_note = f" for versionCode {ver_code}" if ver_code else ""

    if "failed to get app details: 404" in lower or "app not found" in lower:
        return (
            "app not found on Google Play (HTTP 404: removed/delisted, "
            "region-blocked for runner IP, or hidden for this device/Android SDK profile)",
            False,
        )

    details_match = re.search(r"failed to get app details:\s*(\d{3})", lower)
    if details_match:
        code = details_match.group(1)
        transient = code in ("429", "500", "502", "503", "504")
        return (
            f"Google Play app details failed (HTTP {code}: auth/session or "
            "device/region policy rejected)",
            transient,
        )

    if "no compatible version" in lower:
        return (
            "no compatible build on Google Play for the registered Android SDK, "
            "device profile, or architecture",
            False,
        )

    if "this app is not free" in lower:
        return ("paid app on Google Play (requires purchase)", False)

    acquire_match = re.search(r"failed to acquire app:\s*(\d{3})", lower)
    if acquire_match:
        code = acquire_match.group(1)
        if code == "400":
            return (
                f"Google Play rejected acquire{vc_note} (HTTP 400: unsupported "
                "Android version/device profile, region restriction, obsolete app, "
                "or pulled build)",
                False,
            )
        return (
            f"Google Play acquire failed{vc_note} (HTTP {code})",
            code in ("429", "500", "502", "503", "504"),
        )

    delivery_match = re.search(
        r"(?:failed to get download url|download failed):\s*(\d{3})", lower
    )
    if delivery_match:
        code = delivery_match.group(1)
        return (
            f"Google Play delivery failed{vc_note} (HTTP {code})",
            code in ("429", "500", "502", "503", "504"),
        )

    if "no download url available" in lower:
        return (
            f"Google Play returned no download URL{vc_note} (old build may be "
            "unpublished/pulled, paid, geo-blocked, or incompatible with this "
            "Android version/device profile)",
            False,
        )

    if re.search(
        r"\b(429|too many requests|timed out|timeout|temporarily|502|503|504|connection)\b",
        lower,
    ):
        snippet = _last_nonempty_line(text) or "transient network error"
        return (f"{tool} network/rate-limit error: {snippet}", True)

    if re.search(
        r"\b(auth|token|login|401|403|forbidden|unauthorized|expired)\b",
        lower,
    ):
        snippet = _last_nonempty_line(text) or "authentication rejected"
        return (f"{tool} Play auth/access rejected: {snippet}", False)

    if tool == "apkeep" and (
        not text
        or re.fullmatch(r"downloading\s+\S+\s+from google play\.{0,3}", lower)
    ):
        return (
            "apkeep returned no file from Google Play (incompatible with "
            "DEVICE_PROPERTIES_B64 Android/device profile, geo-blocked, paid, "
            "or delisted)",
            True,
        )

    snippet = _last_nonempty_line(text)
    return (
        f"{tool} failed: {snippet}" if snippet else f"{tool} returned no artifact",
        True,
    )


def _should_refresh_gplay_auth(raw_output: str) -> bool:
    """Avoids pointless session refreshes when Play returned permanent 404/paid errors."""
    lower = (raw_output or "").casefold()
    if "this app is not free" in lower or "failed to get app details: 404" in lower:
        return False
    return True


def _resolve_gplay_downloader() -> tuple[str, str] | None:
    """Returns ``(python_bin, script_path)`` for gplay-apk-downloader, or None."""
    script_override = (os.getenv("GPLAY_DOWNLOADER_SCRIPT") or "").strip()
    if script_override:
        script_path = script_override
    else:
        base_dir = (
            os.getenv("GPLAY_DOWNLOADER_DIR") or DEFAULT_GPLAY_DOWNLOADER_DIR
        ).strip()
        script_path = os.path.join(base_dir, "gplay-downloader.py")

    if not os.path.isfile(script_path):
        return None

    py_override = (os.getenv("GPLAY_DOWNLOADER_PYTHON") or "").strip()
    if py_override:
        return (py_override, script_path)

    base_dir = os.path.dirname(os.path.abspath(script_path))
    for rel_py in (
        os.path.join(".venv", "bin", "python"),
        os.path.join(".venv", "Scripts", "python.exe"),
    ):
        candidate = os.path.join(base_dir, rel_py)
        if os.path.isfile(candidate):
            return (candidate, script_path)

    return (sys.executable, script_path)


def _get_auth_cache_dir(email: str, token: str, dispenser_url: str) -> str:
    """Returns a process-scoped 0700 HOME directory for gplay-downloader auth."""
    digest = hashlib.sha256(
        f"{email}\0{token}\0{dispenser_url}".encode("utf-8")
    ).hexdigest()[:16]
    cached = _AUTH_CACHE_DIRS.get(digest)
    if cached and os.path.isdir(cached):
        return cached

    cache_dir = tempfile.mkdtemp(prefix="chihafuyu-gplay-")
    try:
        os.chmod(cache_dir, 0o700)
    except OSError:
        pass
    atexit.register(shutil.rmtree, cache_dir, ignore_errors=True)
    _AUTH_CACHE_DIRS[digest] = cache_dir
    return cache_dir


def _gplay_cli_env(cache_dir: str) -> dict[str, str]:
    """Builds a credential-free subprocess env with an isolated HOME cache."""
    env = _sandboxed_env()
    env["HOME"] = cache_dir
    env["USERPROFILE"] = cache_dir
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_gplay_cli(
    cmd: list[str], env: dict[str, str], tag: str
) -> subprocess.CompletedProcess | None:
    """Executes gplay-downloader.py cleanly without echoing sensitive args."""
    _LAST_CLI_DIAGNOSTIC["text"] = ""
    _LAST_CLI_DIAGNOSTIC["status"] = ""
    try:
        res = subprocess.run(
            cmd,
            cwd=os.path.dirname(os.path.abspath(cmd[1])),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        msg = f"{tag} timed out after {SUBPROCESS_TIMEOUT_SECONDS}s."
        _LAST_CLI_DIAGNOSTIC["text"] = msg
        _LAST_CLI_DIAGNOSTIC["status"] = "timeout"
        print(f"[WARN] {msg}")
        return None
    except OSError as err:
        msg = f"{tag} execution failed: {err}"
        _LAST_CLI_DIAGNOSTIC["text"] = msg
        _LAST_CLI_DIAGNOSTIC["status"] = "os_error"
        print(f"[WARN] {msg}")
        return None

    if res.returncode != 0:
        combined = _combined_cli_output(res)
        _LAST_CLI_DIAGNOSTIC["text"] = combined
        _LAST_CLI_DIAGNOSTIC["status"] = f"exit:{res.returncode}"
        print(f"[WARN] {tag} exited {res.returncode}: {combined[-500:]}")
        return None
    return res


def _auth_cache_ready(cache_dir: str, gplay_arch: str) -> bool:
    """Checks whether gplay-downloader auth JSON is already populated."""
    if gplay_arch == "armv7" and os.path.isfile(
        os.path.join(cache_dir, ".gplay-auth-armv7.json")
    ):
        return True
    return os.path.isfile(os.path.join(cache_dir, ".gplay-auth.json"))


def _clear_gplay_auth(cache_dir: str) -> None:
    """Removes cached auth JSON files so expired Play tokens can refresh."""
    for name in (".gplay-auth.json", ".gplay-auth-armv7.json"):
        path = os.path.join(cache_dir, name)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


class GooglePlayScraper(BaseScraper):
    """Downloads APK from Play Store using apkeep, falling back to
    gplay-apk-downloader when a pinned versionCode is required.
    """

    def __init__(self) -> None:
        self._apkeep_failure: tuple[str, bool] | None = None

    @classmethod
    def tier_name(cls) -> str:
        """Returns the tier identifier."""
        return "google_play"

    def _find_and_copy_apk(
        self, ctx: Context, tmp_dir: str, dl_dir: str
    ) -> str | None:
        """Finds the downloaded file or packs split APK directory into .apks."""
        direct = copy_first_match(tmp_dir, dl_dir, BUNDLE_EXTENSIONS)
        if direct:
            return direct

        apk_files = sorted(
            os.path.join(tmp_dir, f)
            for f in os.listdir(tmp_dir)
            if f.endswith(".apk")
        )
        if apk_files:
            if len(apk_files) == 1:
                dst = os.path.join(
                    dl_dir, _safe_filename(os.path.basename(apk_files[0]))
                )
                shutil.copy2(apk_files[0], dst)
                return dst

            pack_dir = os.path.join(tmp_dir, "split_pack")
            os.makedirs(pack_dir, exist_ok=True)
            for apk in apk_files:
                shutil.move(apk, pack_dir)

            base_name = os.path.join(dl_dir, _safe_filename(ctx.pkg))
            shutil.make_archive(base_name, "zip", pack_dir)
            dst = f"{base_name}.apks"
            os.replace(f"{base_name}.zip", dst)
            return dst

        for item in sorted(os.listdir(tmp_dir)):
            item_path = os.path.join(tmp_dir, item)
            if os.path.isdir(item_path):
                base_name = os.path.join(dl_dir, _safe_filename(item))
                shutil.make_archive(base_name, "zip", item_path)
                dst = f"{base_name}.apks"
                os.replace(f"{base_name}.zip", dst)
                return dst

        return None

    @staticmethod
    def _decode_properties(props_b64: str) -> bytes | None:
        """Strictly decodes the device.properties blob, returning None on bad input."""
        try:
            return base64.b64decode(props_b64, validate=True)
        except (binascii.Error, ValueError) as err:
            print(f"[WARN] Invalid DEVICE_PROPERTIES_B64: {err}")
            return None

    @staticmethod
    def _build_auth_args(email: str, token: str) -> list[str]:
        """Returns the correct apkeep auth flags for the given token type.

        AUTH tokens (prefix `ya29.`) come from a token dispenser and
        require `--auth-token`. AAS tokens obtained via the OAuth flow use
        the `-t` short flag. `--accept-tos` is added in both cases so a
        fresh account does not block the download on the ToS dialog.
        """
        if token.startswith(AUTH_TOKEN_PREFIX):
            return ["-e", email, "--auth-token", token, "--accept-tos"]
        return ["-e", email, "-t", token, "--accept-tos"]

    def _prepare_cmd(
        self,
        ctx: Context,
        tmp: str,
        email: str,
        token: str,
        props_b64: str | None,
    ) -> list[str] | None:
        """Builds the apkeep command adhering to the 1.1.0 CLI spec."""
        cmd = ["apkeep", "-a", ctx.pkg, "-d", "google-play"]
        cmd.extend(self._build_auth_args(email, token))

        options = ["split_apk=true"]

        if props_b64:
            decoded = self._decode_properties(props_b64)
            if decoded is None:
                return None
            props_path = os.path.join(tmp, "device.properties")
            with open(props_path, "wb") as f_obj:
                f_obj.write(decoded)
            options.extend(
                ["device=default", f"device_properties_file={props_path}"]
            )

        cmd.extend(["-o", ",".join(options)])
        # OUTPATH must always be placed at the very end of the command arguments.
        cmd.append(tmp)
        return cmd

    def _execute_apkeep(
        self,
        ctx: Context,
        dl_dir: str,
        email: str,
        token: str,
        props_b64: str | None,
    ) -> str | None:
        """Handles the temporary directory generation and subprocess execution."""
        self._apkeep_failure = None
        with tempfile.TemporaryDirectory(prefix="apkeep-play-") as tmp:
            cmd = self._prepare_cmd(ctx, tmp, email, token, props_b64)
            if cmd is None:
                self._apkeep_failure = (
                    "invalid DEVICE_PROPERTIES_B64 secret",
                    False,
                )
                return None

            res = run_apkeep(cmd, tag="Apkeep Play Store")
            if res is None:
                self._apkeep_failure = (
                    "apkeep execution failed or timed out on Google Play",
                    True,
                )
                return None

            copied_file = self._find_and_copy_apk(ctx, tmp, dl_dir)
            if not copied_file:
                combined = _combined_cli_output(res)
                err_log = combined[-500:]
                print(f"[WARN] Apkeep produced no output. Log: {err_log}")
                self._apkeep_failure = _classify_play_output(
                    combined, tool="apkeep"
                )
            return copied_file

    @staticmethod
    def _ensure_gplay_auth(  # pylint: disable=too-many-positional-arguments
        tool: tuple[str, str],
        env: dict[str, str],
        cache_dir: str,
        email: str,
        token: str,
        gplay_arch: str,
        dispenser_url: str,
    ) -> tuple[bool, bool, str]:
        """Ensures cached Play session auth exists for gplay-apk-downloader."""
        if _auth_cache_ready(cache_dir, gplay_arch):
            return (True, True, "")

        py_bin, script_path = tool
        if dispenser_url and (token.startswith(AUTH_TOKEN_PREFIX) or not token):
            auth_cmd = [
                py_bin, script_path, "auth", "--dispenser", dispenser_url,
            ]
            tag = "gplay-apk-downloader auth"
        elif token.startswith(AUTH_TOKEN_PREFIX):
            print(
                "[INFO] gplay-apk-downloader fallback requires an AAS token or "
                "GPLAY_DISPENSER_URL; skipping."
            )
            return (False, False, "")
        else:
            auth_cmd = [
                py_bin, script_path, "auth-account",
                "--email", email, "--aas-token", token,
            ]
            tag = "gplay-apk-downloader auth-account"

        res = _run_gplay_cli(auth_cmd, env, tag=tag)
        if res is None or not _auth_cache_ready(cache_dir, gplay_arch):
            return (
                False,
                False,
                _LAST_CLI_DIAGNOSTIC["text"]
                or "gplay-apk-downloader Play authentication failed",
            )
        return (True, False, "")

    def _execute_gplay_downloader(  # pylint: disable=too-many-positional-arguments
        self,
        ctx: Context,
        dl_dir: str,
        email: str,
        token: str,
        ver_code: str,
        *,
        replace_path: str | None = None,
    ) -> str | None:
        """Downloads a pinned versionCode via alltechdev/gplay-apk-downloader."""
        gplay_arch = _GPLAY_DL_ARCH_MAP.get((ctx.arch or "").lower())
        if not gplay_arch:
            print(
                f"[INFO] gplay-apk-downloader fallback does not support "
                f"arch {ctx.arch!r}; skipping."
            )
            set_failure_reason(
                ctx,
                f"gplay-apk-downloader does not support arch {ctx.arch!r}",
                transient=False,
            )
            return None

        tool = _resolve_gplay_downloader()
        if tool is None:
            print(
                "[INFO] gplay-apk-downloader not installed; skipping "
                "version_code fallback."
            )
            return None

        py_bin, script_path = tool
        dispenser_url = (os.getenv("GPLAY_DISPENSER_URL") or "").strip()
        cache_dir = _get_auth_cache_dir(email, token, dispenser_url)
        env = _gplay_cli_env(cache_dir)

        auth_ok, used_cached, auth_err = self._ensure_gplay_auth(
            tool, env, cache_dir, email, token, gplay_arch, dispenser_url
        )
        if not auth_ok:
            if auth_err:
                reason, transient = _classify_play_output(
                    auth_err, tool="gplay-apk-downloader", ver_code=ver_code
                )
                set_failure_reason(ctx, reason, transient=transient)
            return None

        print(
            f"[INFO] Fallback: trying gplay-apk-downloader for {ctx.pkg} "
            f"(vc={ver_code}, arch={gplay_arch})...",
            flush=True,
        )
        with tempfile.TemporaryDirectory(prefix="gplay-dl-") as tmp_out, \
                tempfile.TemporaryDirectory(prefix="gplay-dl-stage-") as stage_dir:
            cmd = [
                py_bin, script_path, "download", ctx.pkg,
                "-v", ver_code, "-a", gplay_arch, "-o", tmp_out,
            ]
            tag = f"gplay-apk-downloader ({ctx.pkg} vc={ver_code})"
            res = _run_gplay_cli(cmd, env, tag=tag)
            if (
                res is None
                and used_cached
                and _should_refresh_gplay_auth(_LAST_CLI_DIAGNOSTIC["text"])
            ):
                print(
                    "[INFO] Refreshing cached gplay-apk-downloader session "
                    "and retrying once..."
                )
                _clear_gplay_auth(cache_dir)
                auth_ok, _, _ = self._ensure_gplay_auth(
                    tool, env, cache_dir, email, token, gplay_arch, dispenser_url
                )
                if auth_ok:
                    res = _run_gplay_cli(cmd, env, tag=tag)

            if res is None:
                reason, transient = _classify_play_output(
                    _LAST_CLI_DIAGNOSTIC["text"],
                    tool="gplay-apk-downloader",
                    ver_code=ver_code,
                )
                print(f"[WARN] Play failure reason ({ctx.pkg}): {reason}")
                set_failure_reason(ctx, reason, transient=transient)
                return None

            staged = self._find_and_copy_apk(ctx, tmp_out, stage_dir)
            if not staged:
                print("[WARN] gplay-apk-downloader produced no APK output.")
                set_failure_reason(
                    ctx,
                    f"gplay-apk-downloader produced no APK output for vc={ver_code}",
                    transient=True,
                )
                return None

            target = (ctx.target_ver or "").strip()
            if target and target.lower() != "any":
                actual = read_version_name(staged)
                if not versions_match(actual, [target]):
                    print(
                        f"[WARN] gplay-apk-downloader returned {actual!r} for "
                        f"vc={ver_code}, expected {target!r}; discarding."
                    )
                    set_failure_reason(
                        ctx,
                        f"gplay-apk-downloader returned {actual!r} for "
                        f"vc={ver_code}, expected {target!r}",
                        transient=False,
                    )
                    return None
                print(
                    f"[INFO] gplay-apk-downloader matched {target!r} "
                    f"(versionName={actual!r}, vc={ver_code})."
                )

            clear_failure_reason(ctx)
            if replace_path and os.path.isfile(replace_path):
                try:
                    os.remove(replace_path)
                except OSError:
                    pass

            dest_path = os.path.join(dl_dir, os.path.basename(staged))
            shutil.move(staged, dest_path)
            return dest_path

    def _maybe_fallback_by_version_code(  # pylint: disable=too-many-positional-arguments
        self,
        ctx: Context,
        dl_dir: str,
        email: str,
        token: str,
        apkeep_file: str | None,
    ) -> str | None:
        """Uses gplay-apk-downloader with version_code if apkeep mismatched or failed."""
        target = (ctx.target_ver or "").strip()
        if not target or target.lower() == "any":
            return apkeep_file

        mismatched_actual = ""
        if apkeep_file:
            actual = read_version_name(apkeep_file)
            if versions_match(actual, [target]):
                clear_failure_reason(ctx)
                return apkeep_file
            mismatched_actual = actual
            print(
                f"[WARN] Google Play (apkeep) returned {actual!r}, expected "
                f"{target!r}; checking version_code fallback...",
                flush=True,
            )

        ver_code = resolve_ver_code(ctx.app_data, ctx.arch)
        if not ver_code or not ver_code.isdecimal() or int(ver_code) <= 0:
            if apkeep_file:
                print(
                    f"[INFO] No numeric version_code for {ctx.pkg} "
                    f"({ctx.arch}); skipping gplay-apk-downloader fallback."
                )
                set_failure_reason(
                    ctx,
                    f"Play version mismatch (got {mismatched_actual!r}, "
                    f"expected {target!r}; no numeric version_code for fallback)",
                    transient=False,
                )
            elif getattr(self, "_apkeep_failure", None):
                reason, transient = self._apkeep_failure
                set_failure_reason(
                    ctx,
                    f"{reason}; no numeric version_code for fallback",
                    transient=transient,
                )
            return apkeep_file

        fallback_file = self._execute_gplay_downloader(
            ctx,
            dl_dir,
            email,
            token,
            ver_code,
            replace_path=apkeep_file,
        )
        if fallback_file:
            return fallback_file

        fallback_reason = getattr(ctx, "failure_reason", "")
        if mismatched_actual:
            if fallback_reason:
                set_failure_reason(
                    ctx,
                    f"Play version mismatch (got {mismatched_actual!r}, "
                    f"expected {target!r}; vc={ver_code}: {fallback_reason})",
                    transient=False,
                )
            else:
                set_failure_reason(
                    ctx,
                    f"Play version mismatch (got {mismatched_actual!r}, "
                    f"expected {target!r})",
                    transient=False,
                )
        elif not fallback_reason and getattr(self, "_apkeep_failure", None):
            reason, transient = self._apkeep_failure
            set_failure_reason(ctx, reason, transient=transient)

        return apkeep_file

    def scrape(self, ctx: Context) -> str | None:
        """Executes Google Play scraping via apkeep, then version_code fallback."""
        print(f"[TIER 9] Secure Google Play: v{ctx.target_ver}")
        clear_failure_reason(ctx)
        ctx.source_url = (
            f"https://play.google.com/store/apps/details?id={ctx.pkg}"
        )

        email = os.getenv("PLAY_EMAIL")
        token = os.getenv("PLAY_AAS_TOKEN")
        props_b64 = os.getenv("DEVICE_PROPERTIES_B64")

        if not email or not token:
            print("[WARN] Missing 'PLAY_EMAIL' or 'PLAY_AAS_TOKEN' in env.")
            set_failure_reason(
                ctx, "PLAY_EMAIL or PLAY_AAS_TOKEN missing", transient=False
            )
            return None

        token_kind = (
            "AUTH" if token.startswith(AUTH_TOKEN_PREFIX) else "AAS"
        )
        print(f"[INFO] Detected {token_kind} token.", flush=True)

        dl_dir = os.path.join(ctx.out_dir, ctx.pkg)
        os.makedirs(dl_dir, exist_ok=True)

        apkeep_file = self._execute_apkeep(
            ctx, dl_dir, email, token, props_b64
        )
        return self._maybe_fallback_by_version_code(
            ctx, dl_dir, email, token, apkeep_file
        )

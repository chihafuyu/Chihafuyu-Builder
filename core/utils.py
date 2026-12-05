"""
Core utility functions.
Handles network streaming, file extraction, WAF detection, hash checking, and option injections.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

import requests

MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024
# Upper bound for external tooling (apkeep / options-create) so a stuck process can't hang the job.
SUBPROCESS_TIMEOUT_SECONDS = 900
# APKs are executable code: only accept transports that guarantee integrity in transit.
ALLOWED_DOWNLOAD_SCHEMES = frozenset({"https"})
DOWNLOAD_NAME_EXTENSIONS = (".apk", ".apkm", ".apks", ".xapk", ".zip")
# VirusTotal engines that must agree before rejecting an APK.
DEFAULT_VT_MALICIOUS_THRESHOLD = 3
HA_THREAT_THRESHOLD = 50
# MetaDefender "scan_all_result_i": 1 = Infected/Known, 8 = Skipped Infected.
MD_INFECTED_CODES = frozenset({1, 8})
# MetaDefender engines that must agree before rejecting an APK.
# Loose default (2) filters lone false positives on legit Google APKs.
DEFAULT_MD_INFECTED_THRESHOLD = 2
# Env vars matching these markers are stripped before spawning untrusted subprocesses.
SENSITIVE_ENV_MARKERS = (
    "TOKEN", "SECRET", "PASSWORD", "API_KEY", "API_HASH", "API_ID",
    "SESSION", "CHAT_ID", "EMAIL", "KEYSTORE", "DEVICE_PROPERTIES",
)


def _sandboxed_env() -> dict[str, str]:
    """Returns a copy of the environment stripped of credentials.

    Used when spawning third-party tooling (apkeep, patch bundles) that
    must never see CI secrets.
    """
    return {
        key: val for key, val in os.environ.items()
        if not any(marker in key.upper() for marker in SENSITIVE_ENV_MARKERS)
    }


def run_java_tool(
    cmd: list[str], tag: str
) -> subprocess.CompletedProcess | None:
    """Runs a Java CLI tool under a credential-free env with a hard timeout.

    Returns the completed process on success, or None on timeout or spawn
    failure. Callers remain responsible for inspecting the return code
    and any log output.
    """
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
            env=_sandboxed_env(),
        )
    except subprocess.TimeoutExpired:
        print(f"[WARN] {tag} timed out after {SUBPROCESS_TIMEOUT_SECONDS}s.")
        return None
    except OSError as err:
        print(f"[WARN] {tag} execution failed: {err}")
        return None


def run_apkeep(
    cmd: list[str], tag: str = "apkeep"
) -> subprocess.CompletedProcess | None:
    """Runs an apkeep invocation and returns None on timeout, spawn failure,
    or non-zero exit. The stderr tail is logged automatically on failure.
    """
    res = run_java_tool(cmd, tag)
    if res is None:
        return None

    if res.returncode != 0:
        err_tail = (res.stderr or res.stdout or "").strip()[-500:]
        print(f"[WARN] {tag} exited {res.returncode}: {err_tail}")
        return None
    return res


def resolve_ver_code(app_data: dict, arch: str) -> str | None:
    """Returns the target version code, tolerating separator variants.

    Patches-list sources use mixed separators (X86_64 vs x86-64) while
    the workflow inputs and scraper lookups stay on the underscore form.
    """
    version_codes = app_data.get("version_codes") or {}
    if not isinstance(version_codes, dict):
        return None
    candidates = (arch, arch.replace("_", "-"), arch.replace("-", "_"))
    for key in candidates:
        value = version_codes.get(key)
        if value is not None:
            return str(value)
    return None


def get_scraper() -> requests.Session:
    """Initializes and returns a configured requests session instance."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        )
    })
    return session


def _safe_filename(name: str, fallback: str = "artifact") -> str:
    """Sanitizes string into a safe file path segment."""
    cleaned = os.path.basename(str(name)).strip()
    if not cleaned or cleaned in {".", ".."} or any(c in cleaned for c in ('/', '\\', '\x00')):
        return fallback
    return cleaned


def copy_first_match(
    tmp_dir: str, dest_dir: str, patterns: tuple[str, ...]
) -> str | None:
    """Copies the first file matching any glob pattern from tmp_dir to dest_dir.

    Patterns are tried in order, then sorted for deterministic selection.
    """
    for pattern in patterns:
        matches = sorted(glob.glob(os.path.join(tmp_dir, pattern)))
        if matches:
            dst = os.path.join(
                dest_dir, _safe_filename(os.path.basename(matches[0]))
            )
            shutil.copy2(matches[0], dst)
            return dst
    return None


def _env_int(name: str, default: int) -> int:
    """Reads an integer from the environment, falling back on missing or malformed values."""
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _validate_download_url(url: str) -> None:
    """Raises ValueError if the URL is not an absolute HTTPS URL."""
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_DOWNLOAD_SCHEMES or not parsed.hostname:
        raise ValueError(f"Unsupported download URL: {url!r}")


def sanitize_source_url(url: str, safe_keys: frozenset[str]) -> str:
    """Drops signed/credential query parameters before a URL is logged.

    Only query keys in *safe_keys* survive (case-insensitive); fragments
    are always dropped. Callers pass their own allowlist because the
    patcher provenance log needs identifier parameters (``id``) while
    the vault manifest intentionally keeps an even stricter set.
    """
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except ValueError:
        return url.split("?", 1)[0].split("#", 1)[0]

    if not parsed.query:
        return parsed._replace(fragment="").geturl()

    kept = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() in safe_keys
    ]
    return urlunparse(parsed._replace(query=urlencode(kept), fragment=""))


def _check_virustotal(file_hash: str) -> bool | None:
    """Checks hash against VirusTotal.

    Returns True if clean, False if flagged as malicious, None if not analyzed.
    """
    vt_key = os.environ.get("VT_API_KEY", "")
    if not vt_key:
        return None
    url = f"https://www.virustotal.com/api/v3/files/{file_hash}"
    try:
        resp = requests.get(url, headers={"x-apikey": vt_key}, timeout=10)
        if resp.status_code == 200:
            stats = resp.json().get("data", {}).get(
                "attributes", {}
            ).get("last_analysis_stats", {})
            mal = int(stats.get("malicious") or 0)
            sus = int(stats.get("suspicious") or 0)
            threshold = max(1, _env_int("VT_MALICIOUS_THRESHOLD", DEFAULT_VT_MALICIOUS_THRESHOLD))
            if mal >= threshold:
                print(f"[ERROR] VT Flagged: Malicious={mal}, Suspicious={sus}")
                return False
            if mal or sus:
                print(f"[WARN] VT low-confidence hits: Malicious={mal}, Suspicious={sus}")
            else:
                print("[INFO] VirusTotal verification passed: File is clean.")
            return True
        print(f"[INFO] VT bypass (Code {resp.status_code}).")
    except (requests.exceptions.RequestException, ValueError, TypeError, AttributeError) as err:
        print(f"[WARN] VT request failed: {err}")
    return None


def _check_hybrid_analysis(file_hash: str) -> bool | None:
    """Checks hash against Hybrid Analysis.

    Returns True if clean, False if flagged as malicious, None if not analyzed.
    """
    ha_key = os.environ.get("HA_API_KEY", "")
    if not ha_key:
        return None
    url = "https://www.hybrid-analysis.com/api/v2/search/hash"
    headers = {"api-key": ha_key, "User-Agent": "Chihafuyu-Builder"}
    try:
        resp = requests.post(url, headers=headers, data={"hash": file_hash}, timeout=10)
        reports = resp.json() if resp.status_code == 200 else None
        if isinstance(reports, list) and reports and isinstance(reports[0], dict):
            threat_score = int(reports[0].get("threat_score") or 0)
            if threat_score > HA_THREAT_THRESHOLD:
                print(f"[ERROR] HA Flagged: Threat Score {threat_score}/100")
                return False
            print(f"[INFO] HA verification passed (Score {threat_score}/100).")
            return True
        print(f"[INFO] HA bypass (Code {resp.status_code}).")
    except (requests.exceptions.RequestException, ValueError, TypeError) as err:
        print(f"[WARN] HA request failed: {err}")
    return None


def _check_metadefender(file_hash: str) -> bool | None:
    """Checks hash against MetaDefender Cloud.

    Uses an engine-count threshold so a lone false positive on legitimate
    APKs (common for Google apps) does not trigger a rejection.

    Returns True if clean, False if flagged as malicious, None if not analyzed.
    """
    md_key = os.environ.get("MD_API_KEY", "")
    if not md_key:
        return None
    url = f"https://api.metadefender.com/v4/hash/{file_hash}"
    try:
        resp = requests.get(url, headers={"apikey": md_key}, timeout=10)
        if resp.status_code == 200:
            scan_res = resp.json().get("scan_results", {})
            verdict = int(scan_res.get("scan_all_result_i") or 0)

            details = scan_res.get("scan_details", {})
            infected_engines = sum(
                1 for engine in details.values()
                if isinstance(engine, dict) and engine.get("threat_found")
            )
            threshold = max(
                1, _env_int("MD_INFECTED_THRESHOLD", DEFAULT_MD_INFECTED_THRESHOLD)
            )

            if verdict in MD_INFECTED_CODES and infected_engines >= threshold:
                print(
                    f"[ERROR] MetaDefender Flagged: "
                    f"verdict={verdict}, engines={infected_engines} (>= {threshold})"
                )
                return False
            if verdict in MD_INFECTED_CODES:
                print(
                    f"[WARN] MetaDefender low-confidence: "
                    f"verdict={verdict}, engines={infected_engines} (< {threshold})"
                )
            elif verdict:
                print(
                    f"[WARN] MetaDefender verdict code {verdict} "
                    f"(not a confirmed infection)."
                )
            else:
                print("[INFO] MetaDefender verification passed: File is clean.")
            return True
        print(f"[INFO] MD bypass (Code {resp.status_code}).")
    except (requests.exceptions.RequestException, ValueError, TypeError, AttributeError) as err:
        print(f"[WARN] MD request failed: {err}")
    return None


def verify_file_hash(file_path: str) -> bool:
    """Computes SHA256 hash and cascades through VT, HA, and MD sequentially.

    Returns False only when a scanner positively flags the file as malicious.
    """
    try:
        with open(file_path, "rb") as f_obj:
            file_hash = hashlib.file_digest(f_obj, "sha256").hexdigest()
    except OSError as err:
        print(f"[WARN] Hash verification skipped due to error: {err}")
        return True

    print(f"[INFO] SHA-256: {file_hash}")
    for checker in (_check_virustotal, _check_hybrid_analysis, _check_metadefender):
        verdict = checker(file_hash)
        if verdict is not None:
            return verdict

    print("[INFO] All hash verifications bypassed or unconfigured.")
    return True


def _is_acceptable_response(resp: Any) -> bool:
    """Validates status and advertised size before streaming."""
    if resp.status_code != 200:
        return False
    size = resp.headers.get("Content-Length")
    if size and size.isdecimal() and int(size) > MAX_DOWNLOAD_BYTES:
        print("[ERROR] File exceeds size limit.")
        return False
    return True


def _stream_to_file(resp: Any, file_obj: Any) -> None:
    """Streams the response body into file_obj while enforcing the size limit."""
    total = 0
    for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
        total += len(chunk)
        if total > MAX_DOWNLOAD_BYTES:
            raise ValueError("download exceeds limit")
        file_obj.write(chunk)


def _url_basename(url: str) -> str:
    """Returns the decoded basename of a URL path, or an empty string."""
    return _safe_filename(
        unquote(os.path.basename(urlparse(url).path)), fallback=""
    )


def _decode_rfc5987_filename(raw: str) -> str:
    """Decodes an RFC 5987 ``filename*`` value into a plain filename.

    The value uses the ``charset'language'percent-encoded`` form. Unknown
    charsets fall back to UTF-8 instead of raising.
    """
    value = raw.strip().strip('"')
    charset = "utf-8"
    parts = value.split("'", 2)
    if len(parts) == 3:
        charset = parts[0] or charset
        value = parts[2]
    try:
        return unquote(value, encoding=charset, errors="replace")
    except LookupError:
        return unquote(value)


def _filename_from_disposition(disposition: str) -> str:
    """Extracts the first usable filename from a Content-Disposition header.

    ``filename*`` is preferred over plain ``filename``. Empty or unsafe
    candidates are skipped so the caller can fall back to the URL basename.
    """
    candidates: list[str] = []
    extended = re.search(
        r"filename\s*\*\s*=\s*([^;]+)", disposition, re.IGNORECASE
    )
    if extended:
        candidates.append(_decode_rfc5987_filename(extended.group(1)))
    for pattern in (
        r'filename\s*=\s*"([^"]*)"',
        r"filename\s*=\s*([^;]+)",
    ):
        match = re.search(pattern, disposition, re.IGNORECASE)
        if match:
            candidates.append(unquote(match.group(1).strip().strip('"')))

    for candidate in candidates:
        safe_name = _safe_filename(candidate, fallback="")
        if safe_name:
            return safe_name
    return ""


def _extract_download_name(resp: Any, url: str) -> str:
    """Returns the original filename advertised by a download response.

    Prefers Content-Disposition, then the final URL path, then the original
    request URL. APKMirror, for instance, redirects to a storage URL whose
    basename is the real artifact name (e.g. ``..._apkmirror.com.apk``),
    while GitHub redirects to opaque CDN keys that keep the filename only
    in the original request URL.
    """
    name = _filename_from_disposition(
        resp.headers.get("Content-Disposition", "")
    )
    if name:
        return name

    final_name = _url_basename(getattr(resp, "url", "") or url)
    original_name = _url_basename(url)
    for candidate in (final_name, original_name):
        if os.path.splitext(candidate)[1].lower() in DOWNLOAD_NAME_EXTENSIONS:
            return candidate
    return final_name or original_name


def download_file_stream(
    scraper: Any,
    url: str,
    out_path: str,
    referer: str = "",
    *,
    ctx: Any = None,
) -> bool:
    """Downloads a file safely with streaming, size limits, and atomic replacement.

    When *ctx* is provided it records the original download filename and the
    pre-redirect source URL for provenance logging.
    """
    out_dir = os.path.dirname(os.path.abspath(out_path))
    try:
        _validate_download_url(url)
        headers = {"Referer": referer} if referer else None
        with scraper.get(
            url, stream=True, headers=headers, timeout=(10, 60), allow_redirects=True
        ) as resp:
            # Reject redirects that downgrade the transport (e.g. HTTPS -> HTTP).
            _validate_download_url(str(resp.url))
            if not _is_acceptable_response(resp):
                return False

            os.makedirs(out_dir, exist_ok=True)
            fd_num, t_path = tempfile.mkstemp(prefix=".dl-", dir=out_dir)
            try:
                with os.fdopen(fd_num, 'wb') as apk_file:
                    _stream_to_file(resp, apk_file)
                # Only publish the file once it has passed the malware cascade.
                if not verify_file_hash(t_path):
                    print("[ERROR] Download rejected by malware scanners.")
                    return False
                os.replace(t_path, out_path)
            finally:
                if os.path.exists(t_path):
                    os.remove(t_path)
            if ctx is not None:
                if not ctx.original_name:
                    ctx.original_name = _extract_download_name(resp, url)
                if not ctx.source_url:
                    ctx.source_url = url
            return True
    except (requests.exceptions.RequestException, OSError, ValueError) as err:
        print(f"[ERROR] Request failed: {err}")
    return False


def _extract_xapk(
    file_path: str, zip_obj: zipfile.ZipFile, namelist: list[str]
) -> str | None:
    """Extracts base APK from XAPK wrapper formats into a temporary sibling file.

    Returns the temporary path, or None if the archive is not a single-APK wrapper.
    """
    apk_files = [item for item in namelist if item.lower().endswith(".apk")]
    if len(apk_files) != 1 or file_path.lower().endswith(".apkm"):
        return None

    print("[INFO] XAPK Wrapper detected. Extracting APK...")
    member = zip_obj.getinfo(apk_files[0])
    if member.file_size > MAX_DOWNLOAD_BYTES:
        raise ValueError("embedded APK exceeds limit")

    # Never write over the archive that is still being read (same-name .apk wrappers).
    out_dir = os.path.dirname(os.path.abspath(file_path))
    fd_num, t_path = tempfile.mkstemp(prefix=".xapk-", suffix=".apk", dir=out_dir)
    try:
        # fdopen first so fd_num is always consumed even if zip_obj.open fails.
        with os.fdopen(fd_num, "wb") as target:
            with zip_obj.open(member) as source:
                shutil.copyfileobj(source, target, length=CHUNK_SIZE)
    except Exception:
        os.remove(t_path)
        raise
    return t_path


def process_downloaded_file(file_path: str) -> str | None:
    """Processes downloaded files, handling pure APKs and wrappers."""
    try:
        if not zipfile.is_zipfile(file_path):
            print("[ERROR] Invalid ZIP/APK container.")
            return None
        with zipfile.ZipFile(file_path, 'r') as zip_obj:
            namelist = zip_obj.namelist()
            is_plain_apk = 'AndroidManifest.xml' in namelist and 'classes.dex' in namelist
            extracted = None if is_plain_apk else _extract_xapk(file_path, zip_obj, namelist)

        if not is_plain_apk and not extracted:
            # Split bundles (.apkm/.apks) are consumed natively by the CLI.
            return file_path

        new_path = os.path.splitext(file_path)[0] + '.apk'
        os.replace(extracted or file_path, new_path)
        if extracted and new_path != file_path:
            os.remove(file_path)
        return new_path
    except (zipfile.BadZipFile, OSError, ValueError) as err:
        print(f"[WARN] Inspection failed: {err}")
    return None


def is_patch_allowed(
    patch_name: str,
    allowed_prefixes: list[str] | tuple[str, ...] | None = None,
    allowed_names: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Returns True when *patch_name* is permitted by the optional allowlists.

    When both allowlists are empty or omitted, every patch is allowed. Matches
    are case-insensitive to align with Morphe's options-file handling.
    """
    prefixes = tuple(
        str(p).lower() for p in (allowed_prefixes or ()) if str(p)
    )
    names = frozenset(
        str(n).lower() for n in (allowed_names or ()) if str(n)
    )
    if not prefixes and not names:
        return True
    candidate = str(patch_name).lower()
    return candidate in names or any(candidate.startswith(p) for p in prefixes)


def _walk_patch_entries(node: Any, visitor: Any) -> None:
    """Recursively visits every ``{patch_name: {"enabled": ...}}`` dict entry."""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, dict) and "enabled" in v:
                visitor(k, v)
            _walk_patch_entries(v, visitor)
    elif isinstance(node, list):
        for item in node:
            _walk_patch_entries(item, visitor)


def _update_patch_options(target_dict: dict, override_data: dict) -> None:
    if "enabled" in override_data:
        target_dict["enabled"] = override_data["enabled"]
    if "options" in override_data:
        if "options" not in target_dict or not isinstance(target_dict["options"], dict):
            target_dict["options"] = {}
        for key, val in override_data["options"].items():
            target_dict["options"][key] = val


def _search_and_update(obj: Any, patch_name: str, override_data: dict) -> bool:
    found = False
    if isinstance(obj, dict):
        if patch_name in obj and isinstance(obj[patch_name], dict):
            _update_patch_options(obj[patch_name], override_data)
            found = True
        else:
            for val in obj.values():
                if _search_and_update(val, patch_name, override_data):
                    found = True
                    break
    elif isinstance(obj, list):
        for item in obj:
            if _search_and_update(item, patch_name, override_data):
                found = True
                break
    return found


def update_options_json(
    filepath: str,
    overrides: dict,
    exclusive_patches: list | None = None,
    *,
    allowed_patch_prefixes: list[str] | tuple[str, ...] | None = None,
    allowed_patch_names: list[str] | tuple[str, ...] | None = None,
) -> None:
    """Injects custom options and handles patch restrictions in the JSON file."""
    try:
        with open(filepath, 'r', encoding='utf-8') as opt_file:
            data = json.load(opt_file)

        has_allowlist = bool(allowed_patch_prefixes or allowed_patch_names)
        if exclusive_patches:
            print("[INFO] Enforcing exclusive patch states inside options.json...")
            _walk_patch_entries(
                data,
                lambda name, entry: entry.__setitem__(
                    "enabled", name in exclusive_patches
                ),
            )

        if has_allowlist:
            print("[INFO] Disabling non-matching patches inside options.json...")

            def _disable_unlisted(name: str, entry: dict) -> None:
                if not is_patch_allowed(
                    name, allowed_patch_prefixes, allowed_patch_names
                ):
                    entry["enabled"] = False

            _walk_patch_entries(data, _disable_unlisted)

        for patch_name, override_data in overrides.items():
            if has_allowlist and not is_patch_allowed(
                patch_name, allowed_patch_prefixes, allowed_patch_names
            ):
                print(
                    f"[WARN] Skipping override for disallowed patch '{patch_name}'."
                )
                continue
            if not _search_and_update(data, patch_name, override_data):
                print(f"[WARN] Patch '{patch_name}' not found in JSON!")

        temp_path = f"{filepath}.tmp"
        try:
            with open(temp_path, 'w', encoding='utf-8') as opt_file:
                json.dump(data, opt_file, indent=4)
                opt_file.write("\n")
            os.replace(temp_path, filepath)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        print("[INFO] Options injected successfully.")
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as err:
        print(f"[WARN] Options injection failed: {err}")

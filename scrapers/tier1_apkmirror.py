"""Tier 1 Scraper: APKMirror utilizing FlareSolverr Microservice to Bypass WAF."""

from __future__ import annotations

from dataclasses import dataclass
import os
import random
import re
import time
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse
import zipfile

from bs4 import BeautifulSoup
import requests

from core.apk_manifest import (
    read_manifest_info,
    target_version_candidates,
    versions_match,
)
from core.context import Context, clear_failure_reason, set_failure_reason
from core.utils import download_file_stream, resolve_ver_code as _resolve_ver_code
from .base import BaseScraper


def _word_token_re(token: str) -> re.Pattern[str]:
    """Builds a word-boundary pattern that also treats '_' as a separator."""
    return re.compile(rf"(?<![a-z0-9]){token}(?![a-z0-9])", re.IGNORECASE)


# Each pair maps an alternate-edition pattern found in APKMirror titles/slugs
# to the hint pattern proving the target configuration actually wants it.
_EDITION_RULES: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (
        _word_token_re(r"(?:android[-_\s]*tv|androidtv)"),
        re.compile(
            r"android[-_.\s]*tv|androidtv|\.tv(?![a-z0-9])|"
            r"_tv(?![a-z0-9])|\(tv\)",
            re.IGNORECASE,
        ),
    ),
    (_word_token_re(r"fire[-_\s]*tv"), _word_token_re(r"fire[-_.\s]*tv")),
    (
        _word_token_re(r"fire[-_\s]*tablet"),
        _word_token_re(r"fire[-_.\s]*tablet"),
    ),
    (
        _word_token_re(r"(?:wear[-_\s]*os|wear)"),
        re.compile(r"(?<![a-z0-9])wear", re.IGNORECASE),
    ),
    (
        _word_token_re(r"go[-_\s]*edition"),
        _word_token_re(r"go[-_.\s]*edition"),
    ),
    (_word_token_re(r"headunit"), _word_token_re(r"headunit")),
    (
        re.compile(
            r"(?<![a-z0-9])(?:android[-_\s]*auto|auto[-_\s]*edition)"
            r"(?![a-z0-9])|\(auto\)",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?<![a-z0-9])(?:android[-_.\s]*auto|auto[-_.\s]*edition|"
            r"android_auto)(?![a-z0-9])|\(auto\)",
            re.IGNORECASE,
        ),
    ),
    (_word_token_re(r"amazon"), _word_token_re(r"amazon")),
    (_word_token_re(r"lite"), _word_token_re(r"lite")),
    (_word_token_re(r"enterprise"), _word_token_re(r"enterprise")),
    (_word_token_re(r"kids"), _word_token_re(r"kids")),
)

MAX_PACKAGE_MISMATCH_RETRIES = 3

EXCLUDED_RELEASE_TAGS = ("extended", "secondary")
PLAIN_RELEASE_TAGS = ("", "release", "stable")
RELEASE_TAG_PRIORITIES = {"beta": 1}
UNKNOWN_RELEASE_TAG_PRIORITY = 2

FETCH_ATTEMPTS = 3
FETCH_TIMEOUT_SECONDS = 45
URL_LOG_WIDTH = 90


def _short_url(url: str) -> str:
    """Truncates a URL for log output while keeping the scheme and host visible."""
    if len(url) <= URL_LOG_WIDTH:
        return url
    return url[: URL_LOG_WIDTH - 3] + "..."


def _make_dummy_response(status_code: int, text: str, url: str) -> requests.Response:
    """Constructs a real requests.Response object for FlareSolverr HTML returns."""
    res = requests.Response()
    res.status_code = status_code
    res._content = text.encode("utf-8")  # pylint: disable=protected-access
    res.url = url
    return res


def _is_arch_token(text: str, token: str) -> bool:
    """Matches *token* in *text* only as a standalone architecture word.

    Hyphens and underscores bind tokens together, so "x86" must not match
    "x86_64" or "x86-64" (a different architecture), while "arm64-v8a"
    still matches its exact hyphenated form. Matching is case-insensitive
    so mixed-case callers cannot produce false negatives.
    """
    pattern = rf"(?<![a-z0-9_-]){re.escape(token)}(?![a-z0-9_-])"
    return re.search(pattern, text, re.IGNORECASE) is not None


_VERSION_NUMBER_RE = re.compile(r"(v?\d+(?:\.\d+)+)", re.IGNORECASE)
_BUILD_QUALIFIER_RE = re.compile(
    r"(?:^|[^a-z0-9])build[-_.\s]*(\d+)(?!\d)", re.IGNORECASE
)
_CANDIDATE_BUILD_RE = re.compile(
    r"(?:^|[^a-z0-9])build[-_.\s]*(\d+)(?:[-_\s]+(\d{4,})(?![\d.]|dpi))?(?!\d)",
    re.IGNORECASE,
)
_HYPHEN_REV_RE = re.compile(r"^[-_](\d+)(?![\d.])")


@dataclass(frozen=True)
class _VersionSpec:
    """Parsed target version plus optional build or revision qualifiers."""

    base_ver: str
    build_num: str | None = None
    rev_num: str | None = None
    search_ver: str = ""


def _parse_version_spec(target_ver: str) -> _VersionSpec:
    """Extracts dotted base version and build/revision numbers from *target_ver*."""
    raw = str(target_ver or "").strip()
    if not raw:
        return _VersionSpec(base_ver="")

    ver_match = _VERSION_NUMBER_RE.search(raw)
    base_ver = ver_match.group(1) if ver_match else raw

    build_match = _BUILD_QUALIFIER_RE.search(raw)
    build_num = build_match.group(1) if build_match else None

    rev_num = None
    if not build_num and ver_match:
        rev_match = _HYPHEN_REV_RE.match(raw[ver_match.end():])
        if rev_match:
            rev_num = rev_match.group(1)

    if build_num and ver_match:
        search_ver = f"{base_ver} build {build_num}"
    elif build_num:
        search_ver = f"build {build_num}"
    elif rev_num and ver_match:
        search_ver = f"{base_ver}-{rev_num}"
    else:
        search_ver = base_ver.replace("_", " ").strip()

    return _VersionSpec(
        base_ver=base_ver,
        build_num=build_num,
        rev_num=rev_num,
        search_ver=search_ver,
    )


def _has_version_token(
    value: str, version: str, *, hyphenated: bool = False
) -> bool:
    """Matches *version* as a complete token, not as a numeric prefix.

    Without the digit boundaries a target like ``21.46.52`` would also
    match ``21.46.524``, and in hyphenated URL slugs a target ``1-4``
    must not match ``1-4-1-140`` (which is ``1.4.1.140``).
    """
    trailing = r"(?![\d.]|-\d)" if hyphenated else r"(?![\d.])"
    pattern = rf"(?<![\d.]){re.escape(version)}{trailing}"
    return re.search(pattern, value, re.IGNORECASE) is not None


def _matches_base_version(href: str, text: str, base_ver: str) -> bool:
    """Returns True when *href* or *text* matches *base_ver* cleanly."""
    if not base_ver:
        return True
    text_forms = (base_ver,) if "_" not in base_ver else (base_ver, base_ver.replace("_", " "))
    if any(_has_version_token(text, form) for form in text_forms):
        return True

    slug_ver = re.sub(r"[.\s_]+", "-", base_ver.strip())
    if _has_version_token(href, slug_ver, hyphenated=True):
        return True

    base_parts = re.split(r"[.\s_]+", base_ver.strip())
    pattern = (
        r"\b"
        + r"-".join(map(re.escape, base_parts))
        + r"(?![\d.]|-\d)(?:-[a-zA-Z0-9]+)*\b"
    )
    return re.search(pattern, href, re.IGNORECASE) is not None


def _candidate_build_numbers(href: str, text: str) -> set[int]:
    """Extracts explicit ``build <N>`` integers from candidate metadata."""
    haystack = f"{text} {_release_slug_scope(href)}"
    return {
        int(tok)
        for match in _CANDIDATE_BUILD_RE.finditer(haystack)
        for tok in match.groups()
        if tok and tok.isdecimal()
    }


def _candidate_rev_numbers(href: str, text: str, base_ver: str) -> set[int]:
    """Extracts numeric revision suffixes following *base_ver*."""
    revs: set[int] = set()
    if text:
        for tok in re.findall(
            rf"(?<![\d.]){re.escape(base_ver)}[-_](\d+)(?![\d.])",
            text,
            re.IGNORECASE,
        ):
            revs.add(int(tok))
    slug_ver = re.sub(r"[.\s_]+", "-", base_ver.strip())
    for tok in re.findall(
        rf"(?<![\d.]){re.escape(slug_ver)}-(\d+)(?![\d.])",
        _release_slug_scope(href),
        re.IGNORECASE,
    ):
        revs.add(int(tok))
    return revs


def _matches_version_qualifiers(
    href: str, text: str, spec: _VersionSpec | None
) -> bool:
    """Rejects candidates whose build or revision explicitly conflicts."""
    if not spec:
        return True
    if spec.build_num and spec.build_num.isdecimal():
        cand_builds = _candidate_build_numbers(href, text)
        if cand_builds and int(spec.build_num) not in cand_builds:
            return False
    if spec.rev_num and spec.rev_num.isdecimal():
        cand_revs = _candidate_rev_numbers(href, text, spec.base_ver)
        if cand_revs and int(spec.rev_num) not in cand_revs:
            return False
    return True


def _qualifier_penalty(
    href: str, text: str, spec: _VersionSpec | None
) -> int:
    """Prefers candidates that explicitly confirm the target build/revision."""
    if not spec:
        return 0
    if spec.build_num and spec.build_num.isdecimal():
        cand_builds = _candidate_build_numbers(href, text)
        return 0 if int(spec.build_num) in cand_builds else 1
    if spec.rev_num and spec.rev_num.isdecimal():
        cand_revs = _candidate_rev_numbers(href, text, spec.base_ver)
        return 0 if int(spec.rev_num) in cand_revs else 1
    return 0


def _extract_release_tag(
    href: str,
    text: str,
    base_ver: str,
    spec: _VersionSpec | None = None,
) -> str:
    """Returns the upload tag that follows the target version.

    APKMirror encodes alternate tracks in the slug and title, for example
    ``youtube-21-47-483-beta-release`` / ``YouTube 21.47.483-BETA``.
    A plain release returns an empty string or ``release``.
    """
    candidates = (
        (text.lower(), base_ver.lower()),
        (href.lower(), base_ver.replace(".", "-").lower()),
    )
    for value, version in candidates:
        pos = value.rfind(version)
        if pos < 0:
            continue
        suffix = value[pos + len(version):]
        if spec and spec.build_num and spec.build_num.isdecimal():
            b_int = re.escape(str(int(spec.build_num)))
            suffix = re.sub(
                rf"^[-_.\s]*build[-_.\s]*0*{b_int}(?!\d)",
                "",
                suffix,
                count=1,
            )
        elif spec and spec.rev_num and spec.rev_num.isdecimal():
            r_int = re.escape(str(int(spec.rev_num)))
            suffix = re.sub(
                rf"^[-_.]*0*{r_int}(?!\d)",
                "",
                suffix,
                count=1,
            )
        match = re.match(r"[-_\s]+([a-z0-9]+)", suffix)
        if match:
            return match.group(1)
    return ""


def _release_slug_scope(href: str) -> str:
    """Returns app and release path segments, skipping the developer slug."""
    parts = [part for part in urlparse(href).path.split("/") if part]
    if len(parts) >= 4 and parts[0].lower() == "apk":
        return "/".join(parts[2:])
    return href


def _has_excluded_edition(
    href: str, text: str, target_hints: str = ""
) -> bool:
    """Returns True when *href*/*text* names an unrequested device edition."""
    candidate_text = f"{_release_slug_scope(href)} {text}".lower()
    hints = target_hints.lower()
    for edition_re, allow_re in _EDITION_RULES:
        if edition_re.search(candidate_text) and not (
            hints and allow_re.search(hints)
        ):
            return True
    return False


def _target_hints(ctx: Context, inc_kws: list[str] | tuple[str, ...] = ()) -> str:
    """Combines target metadata used to tell intended editions apart."""
    app_data = getattr(ctx, "app_data", None) or {}
    parts = [
        getattr(ctx, "pkg", ""),
        app_data.get("search_term", ""),
        getattr(ctx, "target_ver", ""),
        *(inc_kws or ()),
    ]
    return " ".join(str(part) for part in parts if part)


def _release_name_penalty(href: str, text: str, search_term: str) -> int:
    """Penalizes releases missing words from the configured app name."""
    tokens = [
        tok for tok in re.findall(r"[a-z0-9]+", search_term.lower())
        if len(tok) >= 2
    ]
    if not tokens:
        return 0
    haystack = f"{text} {_release_slug_scope(href)}".lower()
    matched = all(
        re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", haystack)
        for token in tokens
    )
    return 0 if matched else 1


def _release_priority(
    href: str,
    text: str,
    base_ver: str,
    spec: _VersionSpec | None = None,
) -> int:
    """Ranks release uploads: plain stable first, beta as fallback."""
    tag = _extract_release_tag(href, text, base_ver, spec=spec)
    if tag in PLAIN_RELEASE_TAGS:
        return 0
    return RELEASE_TAG_PRIORITIES.get(tag, UNKNOWN_RELEASE_TAG_PRIORITY)


class _FlareSolverrSession:
    """Routes HTML via FlareSolverr and binary streams via native requests."""

    def __init__(self) -> None:
        self.proxy_url = "http://localhost:8191/v1"
        self.session = requests.Session()
        self.proxy_session_id = self._create_session()

    def _create_session(self) -> str:
        """Initializes a persistent browser session in FlareSolverr."""
        try:
            res = requests.post(
                self.proxy_url,
                json={"cmd": "sessions.create"},
                timeout=15,
            )
            return res.json().get("session", "")
        except (requests.exceptions.RequestException, ValueError):
            return ""

    def get(self, *args: Any, **kwargs: Any) -> requests.Response:
        """Executes GET requests using the appropriate transport layer."""
        if kwargs.get("stream"):
            return self.session.get(*args, **kwargs)

        url = args[0] if args else kwargs.get("url")
        if not url:
            return _make_dummy_response(status_code=400, text="", url="")

        raw_timeout = kwargs.get("timeout") or FETCH_TIMEOUT_SECONDS
        if isinstance(raw_timeout, (tuple, list)):
            raw_timeout = raw_timeout[0] if raw_timeout else FETCH_TIMEOUT_SECONDS
        try:
            timeout = float(raw_timeout)
        except (TypeError, ValueError):
            timeout = float(FETCH_TIMEOUT_SECONDS)

        payload = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": int(timeout * 1000),
        }
        if self.proxy_session_id:
            payload["session"] = self.proxy_session_id

        try:
            res = requests.post(
                self.proxy_url,
                json=payload,
                timeout=timeout + 15,
            )
            data = res.json()

            if data.get("status") == "ok":
                solution = data.get("solution", {})
                html = solution.get("response", "")
                solved_url = solution.get("url", url)

                for cookie in solution.get("cookies", []):
                    self.session.cookies.set(
                        cookie["name"],
                        cookie["value"],
                        domain=cookie.get("domain") or None,
                    )

                if "userAgent" in solution:
                    self.session.headers.update(
                        {"User-Agent": solution["userAgent"]}
                    )

                return _make_dummy_response(
                    status_code=200, text=html, url=solved_url
                )

            err_msg = data.get("message", "Unknown FlareSolverr error")
            print(
                f"[WARN] FlareSolverr returned error status: {err_msg}",
                flush=True,
            )
            return _make_dummy_response(status_code=403, text="", url=url)

        except (requests.exceptions.RequestException, ValueError) as err:
            print(f"[WARN] FlareSolverr connection failed: {err}", flush=True)
            return _make_dummy_response(status_code=500, text="", url=url)

    def close(self) -> None:
        """Destroys proxy session and closes the native requests session."""
        if self.proxy_session_id:
            try:
                requests.post(
                    self.proxy_url,
                    json={
                        "cmd": "sessions.destroy",
                        "session": self.proxy_session_id,
                    },
                    timeout=10,
                )
            except (requests.exceptions.RequestException, ValueError):
                pass
        self.session.close()


class ApkmirrorScraper(BaseScraper):
    """Scrapes APKs from APKMirror handling WAF via local FlareSolverr."""

    def __init__(self) -> None:
        super().__init__()
        self._session = _FlareSolverrSession()

    @classmethod
    def tier_name(cls) -> str:
        """Returns the tier identifier."""
        return "apkmirror"

    def close(self) -> None:
        """Cleans up the FlareSolverr session to prevent memory leaks."""
        self._session.close()

    @staticmethod
    def _extract_version_codes(text: str) -> list[str]:
        """Extracts candidate version codes (6+ digit numbers) from text.

        APKMirror variant rows embed the version code as a standalone
        numeric token, e.g. 'arm64-v8a 475417104 nodpi BUNDLE'.
        """
        return list(dict.fromkeys(re.findall(r"\b\d{6,}\b", text)))

    def _safe_get(self, ctx: Context, url: str) -> requests.Response | None:
        """Fetches page source ensuring FlareSolverr resolves WAF challenges."""
        ctx.limiter.wait()
        time.sleep(random.uniform(2.5, 4.5))

        for attempt in range(1, FETCH_ATTEMPTS + 1):
            print(
                f"[INFO] Fetch attempt {attempt}/{FETCH_ATTEMPTS}: "
                f"{_short_url(url)}",
                flush=True,
            )
            start = time.monotonic()
            resp = self._session.get(url, timeout=FETCH_TIMEOUT_SECONDS)
            elapsed = time.monotonic() - start

            if resp.status_code == 200 and urlparse(
                str(resp.url)
            ).hostname in ("apkmirror.com", "www.apkmirror.com"):
                print(
                    f"[INFO] Fetch succeeded in {elapsed:.1f}s.",
                    flush=True,
                )
                return resp

            print(
                f"[WARN] FlareSolverr WAF resolution failed "
                f"(attempt {attempt}/{FETCH_ATTEMPTS}, "
                f"{elapsed:.1f}s, status={resp.status_code}).",
                flush=True,
            )

            if attempt < FETCH_ATTEMPTS:
                delay = random.uniform(5.0, 10.0)
                print(
                    f"[INFO] Retrying in {delay:.1f}s...",
                    flush=True,
                )
                time.sleep(delay)

        return None

    @staticmethod
    def _is_valid_release_link(
        link: Any,
        base_ver: str,
        exc_kws: list[str],
        inc_kws: list[str],
        *,
        target_hints: str = "",
        version_spec: _VersionSpec | None = None,
    ) -> str | None:
        href = link.get("href", "")
        if not href or _has_excluded_edition(href, link.text, target_hints):
            return None

        text = link.text.lower()
        spec = version_spec or _VersionSpec(base_ver=base_ver)

        if not _matches_base_version(href, text, base_ver):
            return None

        if not _matches_version_qualifiers(href, link.text, spec):
            return None

        if any(k in text for k in exc_kws):
            return None

        if (
            _extract_release_tag(href, text, base_ver, spec=spec)
            in EXCLUDED_RELEASE_TAGS
        ):
            return None

        if inc_kws and not all(k in text for k in inc_kws):
            return None

        return urljoin("https://www.apkmirror.com", href)

    @staticmethod
    def _get_filter_kws(ctx: Context) -> tuple[list[str], list[str]]:
        exc_kws = list(EXCLUDED_RELEASE_TAGS) + [
            k.lower()
            for k in ctx.app_data.get("apkm_exclude", [])
            if k.strip()
        ]
        inc_kws = [
            k.lower()
            for k in ctx.app_data.get("apkm_include", [])
            if k.strip()
        ]
        return exc_kws, inc_kws

    @staticmethod
    def _get_search_queries(
        ctx: Context,
        base_ver: str,
        version_spec: _VersionSpec | None = None,
    ) -> list[str]:
        search_term = ctx.app_data.get("search_term", ctx.pkg)

        short_term = (
            search_term.replace(" Browser", "")
            .replace(" App", "")
            .strip()
        )
        if "." in short_term and " " not in short_term:
            parts = short_term.split(".")
            if len(parts) >= 2:
                short_term = (
                    parts[-1] if len(parts[-1]) > 3 else parts[-2]
                )

        short_term = short_term.split("-")[0].strip()

        queries = [ctx.pkg, search_term]
        if (
            version_spec
            and version_spec.search_ver
            and version_spec.search_ver != base_ver
        ):
            queries.extend([
                f"{search_term} {version_spec.search_ver}",
                f"{short_term} {version_spec.search_ver}",
            ])
        queries.extend([
            f"{search_term} {base_ver}",
            f"{short_term} {base_ver}",
            short_term,
        ])
        return list(dict.fromkeys(queries))

    @staticmethod
    def _release_url_priority(
        url: str,
        base_ver: str,
        exc_kws: list[str],
        *,
        target_hints: str = "",
        version_spec: _VersionSpec | None = None,
    ) -> int | None:
        """Ranks an auto-redirected release URL, or rejects it."""
        lowered = url.lower()
        if any(k in lowered for k in exc_kws):
            return None
        if _has_excluded_edition(url, "", target_hints):
            return None

        if not _has_version_token(
            lowered, base_ver.replace(".", "-"), hyphenated=True
        ):
            return None

        spec = version_spec or _VersionSpec(base_ver=base_ver)
        if not _matches_version_qualifiers(url, "", spec):
            return None

        return _release_priority(url, "", base_ver, spec=spec)

    def _iter_candidate_entries(self, ctx: Context):
        """Yields (priority, release_url) tuples without eager scanning."""
        spec = _parse_version_spec(ctx.target_ver)
        base_ver = spec.base_ver

        queries = self._get_search_queries(ctx, base_ver, spec)
        exc_kws, inc_kws = self._get_filter_kws(ctx)
        target_hints = _target_hints(ctx, inc_kws)
        search_term = str((getattr(ctx, "app_data", None) or {}).get("search_term") or "")
        total = len(queries)
        beta_fallbacks: list[tuple[tuple[int, int, int], str]] = []
        seen: set[str] = set()
        yielded = 0
        saw_response = False

        for idx, query in enumerate(queries, start=1):
            print(
                f"[INFO] Search query {idx}/{total}: {query!r}",
                flush=True,
            )
            url = (
                "https://www.apkmirror.com/"
                f"?post_type=app_release&s={quote_plus(query)}"
            )
            resp = self._safe_get(ctx, url)

            if not resp:
                continue
            saw_response = True

            if (
                "?post_type=app_release" not in resp.url
                and "-release/" in resp.url
            ):
                redirect_url = str(resp.url)
                priority = self._release_url_priority(
                    redirect_url,
                    base_ver,
                    exc_kws,
                    target_hints=target_hints,
                    version_spec=spec,
                )
                if priority is None:
                    print(
                        "[WARN] Auto-redirect pointed to an excluded "
                        "or mismatched release; ignoring.",
                        flush=True,
                    )
                    continue

                print("[INFO] Auto-redirected to release page.", flush=True)
                if priority == 0:
                    if redirect_url not in seen:
                        seen.add(redirect_url)
                        yielded += 1
                        yield priority, redirect_url
                else:
                    q_penalty = _qualifier_penalty(redirect_url, "", spec)
                    beta_fallbacks.append(((priority, q_penalty, 0), redirect_url))
                continue

            soup = BeautifulSoup(resp.text, "html.parser")
            candidates: list[tuple[tuple[int, int, int], str]] = []
            for link in soup.find_all("a", class_="fontBlack"):
                valid_url = self._is_valid_release_link(
                    link,
                    base_ver,
                    exc_kws,
                    inc_kws,
                    target_hints=target_hints,
                    version_spec=spec,
                )
                if not valid_url:
                    continue

                href = link.get("href", "")
                priority = _release_priority(
                    href, link.text, base_ver, spec=spec
                )
                q_penalty = _qualifier_penalty(href, link.text, spec)
                penalty = _release_name_penalty(
                    href, link.text, search_term
                )
                candidates.append(((priority, q_penalty, penalty), valid_url))

            if not candidates:
                continue

            # Stable, plain uploads always win over beta uploads, with qualifier
            # and name matches breaking ties within the same priority.
            candidates.sort(key=lambda item: item[0])
            for sort_key, cand_url in candidates:
                priority = sort_key[0]
                if cand_url in seen:
                    continue
                if priority == 0:
                    seen.add(cand_url)
                    yielded += 1
                    print(
                        f"[INFO] Matched release: {_short_url(cand_url)}",
                        flush=True,
                    )
                    yield priority, cand_url
                else:
                    beta_fallbacks.append((sort_key, cand_url))

        beta_fallbacks.sort(key=lambda item: item[0])
        for sort_key, fallback_url in beta_fallbacks:
            priority = sort_key[0]
            if fallback_url in seen:
                continue
            seen.add(fallback_url)
            yielded += 1
            print(
                f"[INFO] Falling back to upload: {_short_url(fallback_url)}",
                flush=True,
            )
            yield priority, fallback_url

        if yielded == 0:
            if not saw_response:
                set_failure_reason(
                    ctx,
                    "APKMirror search failed (FlareSolverr WAF/network unavailable)",
                    transient=True,
                )
            else:
                set_failure_reason(
                    ctx,
                    f"APKMirror release {ctx.target_ver} not found",
                    transient=False,
                )

    def _iter_release_candidates(self, ctx: Context):
        """Yields matching release URLs in priority order."""
        for _priority, rel_url in self._iter_candidate_entries(ctx):
            yield rel_url

    def _find_release(self, ctx: Context) -> str | None:
        return next(self._iter_release_candidates(ctx), None)

    @staticmethod
    def _log_expected_sha256(soup: BeautifulSoup) -> None:
        modal = soup.select_one(
            "#safeDownload .modal-body, .safeDownload .modal-body"
        )
        if not modal:
            return
        block_text = modal.text
        if (
            "APK file hashes" in block_text
            and "APK certificate fingerprints" in block_text
        ):
            file_section = block_text.split("APK file hashes")[1]
            file_section = file_section.split(
                "APK certificate fingerprints"
            )[0]
            hash_match = re.search(r"[0-9a-fA-F]{64}", file_section)
            if hash_match:
                print(
                    f"[INFO] Expected SHA-256 extracted: "
                    f"{hash_match.group(0)}",
                    flush=True,
                )

    @staticmethod
    def _get_download_buttons(soup: BeautifulSoup) -> list[Any]:
        btns = []
        for btn in soup.find_all("a", href=True):
            href = btn["href"]
            classes = btn.get("class", [])
            if isinstance(classes, str):
                classes = [classes]

            if "variantsButton" in classes or href.startswith("#"):
                continue

            if "downloadButton" in classes or "/download/?key=" in href:
                btns.append(btn)
        return btns

    @staticmethod
    def _pick_variant_button(btns: list[Any], is_bundle: bool) -> Any:
        for btn in btns:
            has_force = "forcebaseapk" in btn["href"].lower()
            if (is_bundle and not has_force) or (
                not is_bundle and has_force
            ):
                return btn
        return btns[0]

    @staticmethod
    def _get_final_download_link(d_soup: BeautifulSoup) -> Any | None:
        dl_btn = d_soup.find("a", id="download-link")
        if dl_btn and dl_btn.has_attr("href"):
            return dl_btn

        return d_soup.find(
            lambda tag: tag.name == "a"
            and tag.has_attr("href")
            and (
                "download.php" in tag["href"]
                or "/download/?key=" in tag["href"]
            )
        )

    def _process_variant_page(
        self, ctx: Context, var_url: str, is_bundle: bool
    ) -> str | None:
        """Resolves and downloads from a variant page, logging each phase."""
        print(
            f"[INFO] Loading variant page: {_short_url(var_url)}",
            flush=True,
        )
        v_resp = self._safe_get(ctx, var_url)
        if not v_resp:
            print("[WARN] APKMirror variant page failed.", flush=True)
            set_failure_reason(
                ctx,
                "APKMirror variant page fetch failed (WAF/network)",
                transient=True,
            )
            time.sleep(random.uniform(4.0, 7.0))
            return None

        v_soup = BeautifulSoup(v_resp.text, "html.parser")

        btns = self._get_download_buttons(v_soup)
        if not btns:
            print(
                "[WARN] Download button not found on variant page.",
                flush=True,
            )
            set_failure_reason(
                ctx,
                "APKMirror download button missing on variant page",
                transient=True,
            )
            return None

        btn = self._pick_variant_button(btns, is_bundle)

        if not is_bundle:
            self._log_expected_sha256(v_soup)

        p_type = "APKM Bundle" if is_bundle else "Raw APK"
        print(f"[INFO] Preparing to extract: {p_type}", flush=True)

        dl_page = urljoin("https://www.apkmirror.com", btn["href"])
        ctx.source_url = dl_page
        print(
            f"[INFO] Resolving download page: {_short_url(dl_page)}",
            flush=True,
        )
        d_resp = self._safe_get(ctx, dl_page)

        if not d_resp:
            print("[WARN] APKMirror download page failed.", flush=True)
            set_failure_reason(
                ctx,
                "APKMirror download page fetch failed (WAF/network)",
                transient=True,
            )
            return None

        print("[INFO] Extracting final download link...", flush=True)
        dl_btn = self._get_final_download_link(
            BeautifulSoup(d_resp.text, "html.parser")
        )

        out_path = None
        if dl_btn and dl_btn.has_attr("href"):
            out_path = ctx.get_out_path(".apkm" if is_bundle else ".apk")
            print(
                f"[INFO] Downloading {p_type} from APKMirror...",
                flush=True,
            )
            time.sleep(random.uniform(3.0, 5.0))
            start = time.monotonic()
            if not download_file_stream(
                self._session,
                urljoin("https://www.apkmirror.com", dl_btn["href"]),
                out_path,
                dl_page,
                ctx=ctx,
            ):
                print(
                    f"[WARN] APKMirror download failed after "
                    f"{time.monotonic() - start:.1f}s.",
                    flush=True,
                )
                set_failure_reason(
                    ctx,
                    "APKMirror stream download failed or rejected by scanner/hash",
                    transient=True,
                )
                out_path = None
            else:
                clear_failure_reason(ctx)
                print(
                    f"[INFO] APKMirror download completed in "
                    f"{time.monotonic() - start:.1f}s.",
                    flush=True,
                )
        else:
            print(
                "[WARN] Final download link not found on APKMirror.",
                flush=True,
            )
            set_failure_reason(
                ctx,
                "APKMirror final download link not found on page",
                transient=True,
            )

        return out_path

    @staticmethod
    def _is_arch_match(text: str, target_arch: str, pass_idx: int) -> bool:
        text = text.lower()
        target_arch = target_arch.lower()

        target_forms = {
            target_arch,
            target_arch.replace("_", "-"),
            target_arch.replace("-", "_"),
        }
        if any(_is_arch_token(text, form) for form in target_forms):
            return True
        if _is_arch_token(text, "universal") or _is_arch_token(text, "noarch"):
            return True

        arch_list = (
            "arm64-v8a", "armeabi-v7a", "x86", "x86_64", "armeabi",
        )
        if not any(a in text for a in arch_list):
            return True

        is_multi_arm = "arm64-v8a" in text and "armeabi-v7a" in text
        if is_multi_arm and target_arch in (
            "arm64-v8a", "armeabi-v7a", "universal",
        ):
            return True

        if pass_idx >= 3 and target_arch == "universal" and (
            "arm64-v8a" in text or "armeabi-v7a" in text
        ):
            return True

        return False

    @staticmethod
    def _variant_preference_index(
        text: str, preferences: Any
    ) -> int | None:
        """Returns the first configured variant preference matching *text*.

        Preferences are ordered most- to least-preferred. Each entry may
        constrain ``arch``, ``android``, and/or ``dpi``; every supplied
        field must match. Malformed entries are ignored.
        """
        if not isinstance(preferences, list):
            return None

        lowered = text.lower()
        for index, pref in enumerate(preferences):
            if not isinstance(pref, dict):
                continue

            arch = str(pref.get("arch") or "").strip()
            android = str(pref.get("android") or "").strip().lower()
            dpi = str(pref.get("dpi") or "").strip().lower()
            if not (arch or android or dpi):
                continue
            if arch and not _is_arch_token(lowered, arch):
                continue
            if android and android not in lowered:
                continue
            if dpi and dpi not in lowered:
                continue
            return index
        return None

    @classmethod
    def _order_rows_by_preference(
        cls, rows: list[Any], preferences: Any
    ) -> list[Any]:
        """Orders variant rows by configured preference, then site order.

        Rows that match no preference keep their original relative order
        after every preferred row, so an unconfigured or partially
        available list still behaves like the previous DOM-order scan.
        """
        if not isinstance(preferences, list) or not preferences:
            return rows

        def sort_key(item: tuple[int, Any]) -> tuple[bool, int, int]:
            index, row = item
            priority = cls._variant_preference_index(
                row.get_text(" ", strip=True), preferences
            )
            return (
                priority is None,
                priority if priority is not None else 0,
                index,
            )

        ordered = sorted(enumerate(rows), key=sort_key)
        return [row for _, row in ordered]

    @staticmethod
    def _is_bundle_row(row: Any) -> bool:
        """Identifies APKM bundles strictly via APKMirror's badge elements."""
        badges = row.find_all(
            "span", class_=re.compile(r"badge", re.IGNORECASE)
        )
        for badge in badges:
            if "BUNDLE" in badge.text.upper() or "APKM" in badge.text.upper():
                return True
        return False

    @staticmethod
    def _row_matches(
        ctx: Context,
        text: str,
        opts: dict,
        is_bundle: bool,
        ver_code: str,
    ) -> bool:
        """Returns True when the row satisfies pass, arch, and version filters."""
        pass_idx = opts.get("pass_idx", 1)
        force_b = opts.get("force_b", False)
        is_mismatch = not is_bundle if force_b else is_bundle

        if pass_idx in (1, 2) and is_mismatch:
            return False
        if pass_idx in (3, 4) and not is_mismatch:
            return False
        if pass_idx in (1, 3) and ver_code and ver_code not in text:
            return False

        target_android = str(ctx.app_data.get("apkm_android", "")).lower()
        if target_android and target_android not in text:
            return False

        target_dpi = str(ctx.app_data.get("apkm_dpi", "")).lower()
        if target_dpi and target_dpi not in text:
            return False

        return ApkmirrorScraper._is_arch_match(
            text, ctx.arch.lower(), pass_idx
        )

    @staticmethod
    def _log_variant_codes(
        ctx: Context, row: Any, ver_code: str, is_bundle: bool
    ) -> None:
        """Logs expected vs detected version codes for the matched row."""
        row_text = row.get_text(" ", strip=True)
        detected_codes = ApkmirrorScraper._extract_version_codes(row_text)
        expected = ver_code or "<not specified>"

        if ver_code and ver_code in row_text.lower():
            status = "MATCH"
        elif ver_code:
            status = "MISMATCH"
        else:
            status = "candidate"

        print(
            f"[INFO] Variant {status}: "
            f"expected_code={expected} "
            f"detected_codes={detected_codes or ['?']} "
            f"arch={ctx.arch} bundle={is_bundle}",
            flush=True,
        )

        if status == "MISMATCH":
            print(
                f"[WARN] Row detected codes {detected_codes} do NOT "
                f"contain expected {ver_code}. The APK may not match "
                f"your JSON version code exactly.",
                flush=True,
            )

    def _extract_row(
        self, ctx: Context, row: Any, opts: dict
    ) -> str | None:
        text = row.get_text(" ", strip=True).lower()
        ver_code = str(opts.get("ver_code") or "").lower()
        is_bundle = self._is_bundle_row(row)

        if not self._row_matches(ctx, text, opts, is_bundle, ver_code):
            return None

        link = row.find("a", class_="accent_color")
        if not link:
            link = row.find("a", href=re.compile(r"-release/"))
        if not link:
            return None

        ver_spec = opts.get("ver_spec")
        if ver_spec and not _matches_version_qualifiers(
            link["href"], row.get_text(" ", strip=True), ver_spec
        ):
            return None

        self._log_variant_codes(ctx, row, ver_code, is_bundle)

        return self._process_variant_page(
            ctx,
            urljoin("https://www.apkmirror.com", link["href"]),
            is_bundle,
        )

    def _find_variant_in_rows(
        self,
        ctx: Context,
        rows: list[Any],
        ver_code: str,
        force_b: bool,
        *,
        passes: tuple[int, ...] = (1, 2, 3, 4),
    ) -> str | None:
        preferences = ctx.app_data.get("apkm_variants")
        rows = self._order_rows_by_preference(rows, preferences)
        if isinstance(preferences, list) and preferences:
            print(
                "[INFO] Ordered variants by configured preference "
                f"({len(preferences)} rule(s)).",
                flush=True,
            )

        ver_spec = _parse_version_spec(getattr(ctx, "target_ver", ""))
        for pass_idx in passes:
            print(
                f"[INFO] Variant pass {pass_idx}/4 "
                f"(bundle={force_b}).",
                flush=True,
            )
            opts = {
                "ver_code": ver_code,
                "pass_idx": pass_idx,
                "force_b": force_b,
                "ver_spec": ver_spec,
            }
            for row in rows:
                link = row.find("a", class_="accent_color")
                if not link:
                    link = row.find("a", href=re.compile(r"-release/"))
                if not link:
                    continue

                href = link.get("href", "")
                if href.endswith("-release/") or href.endswith("-release"):
                    continue

                out = self._extract_row(ctx, row, opts)
                if out:
                    if ver_code:
                        print(
                            f"[INFO] Download complete for version "
                            f"code {ver_code}.",
                            flush=True,
                        )
                    return out
        return None

    @staticmethod
    def _discard_bad_download(ctx: Context, path: str) -> None:
        """Removes a mismatched APK and clears provenance metadata."""
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
        if hasattr(ctx, "original_name"):
            ctx.original_name = ""
        if hasattr(ctx, "source_url"):
            ctx.source_url = ""

    @classmethod
    def _verify_downloaded_package(cls, ctx: Context, path: str) -> bool:
        """Confirms the container matches expected package and versionName."""
        if not zipfile.is_zipfile(path):
            print(
                "[WARN] APKMirror artifact is not a valid ZIP/APK container; "
                "discarding.",
                flush=True,
            )
            cls._discard_bad_download(ctx, path)
            set_failure_reason(
                ctx,
                "APKMirror artifact is not a valid ZIP/APK container",
                transient=True,
            )
            return False

        info = read_manifest_info(path)
        target_pkg = str(getattr(ctx, "pkg", "") or "").strip()
        if target_pkg:
            actual_pkg = info.package
            if not actual_pkg:
                print(
                    "[WARN] APKMirror artifact manifest package could not be "
                    "verified; discarding.",
                    flush=True,
                )
                cls._discard_bad_download(ctx, path)
                set_failure_reason(
                    ctx,
                    "APKMirror artifact package name could not be verified",
                    transient=False,
                )
                return False

            if actual_pkg != target_pkg:
                print(
                    f"[WARN] APKMirror returned wrong package {actual_pkg!r}, "
                    f"expected {target_pkg!r}; discarding.",
                    flush=True,
                )
                cls._discard_bad_download(ctx, path)
                set_failure_reason(
                    ctx,
                    f"APKMirror package mismatch (got {actual_pkg!r}, "
                    f"expected {target_pkg!r})",
                    transient=False,
                )
                return False

        targets = target_version_candidates(ctx)
        if targets:
            actual_ver = info.version_name
            if not actual_ver:
                print(
                    "[WARN] APKMirror artifact manifest versionName could "
                    "not be verified; discarding.",
                    flush=True,
                )
                cls._discard_bad_download(ctx, path)
                set_failure_reason(
                    ctx,
                    "APKMirror artifact versionName could not be verified",
                    transient=False,
                )
                return False

            if not versions_match(actual_ver, targets):
                target_ver = getattr(ctx, "target_ver", targets[0])
                print(
                    f"[WARN] APKMirror returned wrong version {actual_ver!r}, "
                    f"expected {target_ver!r}; discarding.",
                    flush=True,
                )
                cls._discard_bad_download(ctx, path)
                set_failure_reason(
                    ctx,
                    f"APKMirror version mismatch (got {actual_ver!r}, "
                    f"expected {target_ver!r})",
                    transient=False,
                )
                return False

        return True

    @staticmethod
    def _is_valid_release_page(
        ctx: Context,
        soup: BeautifulSoup,
        rel_url: str,
        final_url: str,
    ) -> bool:
        """Verifies a release page header/URL matches target version and edition."""
        spec = _parse_version_spec(getattr(ctx, "target_ver", ""))
        _, inc_kws = ApkmirrorScraper._get_filter_kws(ctx)
        target_hints = _target_hints(ctx, inc_kws)

        h1_tag = soup.find("h1")
        title_tag = soup.find("title")
        h1_text = h1_tag.get_text(" ", strip=True) if h1_tag else ""
        title_text = title_tag.get_text(" ", strip=True) if title_tag else ""
        header_text = " ".join(part for part in (h1_text, title_text) if part)

        for candidate_url in dict.fromkeys((rel_url, final_url)):
            if _has_excluded_edition(candidate_url, header_text, target_hints):
                return False
            if not _matches_version_qualifiers(candidate_url, header_text, spec):
                return False

        if h1_text and not _matches_base_version(
            final_url or rel_url, h1_text, spec.base_ver
        ):
            return False
        return True

    def _load_release_page(
        self,
        ctx: Context,
        rel_url: str,
        page_cache: (
            dict[str, tuple[BeautifulSoup, list[Any], str]] | None
        ) = None,
    ) -> tuple[BeautifulSoup, list[Any], str] | None:
        """Fetches and parses a release page once per scrape invocation."""
        if page_cache is not None and rel_url in page_cache:
            return page_cache[rel_url]

        print(
            f"[INFO] Loading release page: {_short_url(rel_url)}",
            flush=True,
        )
        resp = self._safe_get(ctx, rel_url)
        if not resp:
            print("[WARN] APKMirror release page failed.", flush=True)
            set_failure_reason(
                ctx,
                "APKMirror release page fetch failed (WAF/network)",
                transient=True,
            )
            return None

        final_url = str(getattr(resp, "url", "") or rel_url)
        soup = BeautifulSoup(resp.text, "html.parser")
        v_table = soup.find(
            "div", class_=re.compile(r"variants-table", re.IGNORECASE)
        )
        rows = (
            v_table.find_all("div", class_="table-row")
            if v_table
            else soup.find_all("div", class_="table-row")
        )
        print(
            f"[INFO] Parsed {len(rows)} variant row(s) from release table.",
            flush=True,
        )
        parsed = (soup, rows, final_url)
        if page_cache is not None:
            page_cache[rel_url] = parsed
        return parsed

    def _try_release_candidate(
        self,
        ctx: Context,
        rel_url: str,
        ver_code: str | None,
        force_b: bool,
        passes: tuple[int, ...],
        page_cache: dict[str, tuple[BeautifulSoup, list[Any], str]],
    ) -> tuple[str | None, bool, str]:
        """Attempts one release candidate and reports (path, rejected, kind)."""
        parsed = self._load_release_page(ctx, rel_url, page_cache)
        if not parsed:
            return None, False, "fetch_error"

        soup, rows, final_url = parsed
        if not self._is_valid_release_page(ctx, soup, rel_url, final_url):
            print(
                f"[WARN] Skipping mismatched APKMirror release page: "
                f"{_short_url(final_url or rel_url)}",
                flush=True,
            )
            return None, False, "page_mismatch"

        if rows:
            out = self._find_variant_in_rows(
                ctx, rows, ver_code or "", force_b, passes=passes
            )
            if not out:
                return None, False, "rows"
            if self._verify_downloaded_package(ctx, out):
                clear_failure_reason(ctx)
                return out, False, "rows"
            return None, True, "rows"

        dl_btn = soup.find(
            lambda tag: tag.name == "a"
            and "downloadButton" in tag.get("class", [])
            and "variantsButton" not in tag.get("class", [])
        )
        if not dl_btn:
            return None, False, "empty"

        ver_spec = _parse_version_spec(getattr(ctx, "target_ver", ""))
        if not _matches_version_qualifiers(
            dl_btn.get("href", ""), dl_btn.text, ver_spec
        ):
            print(
                f"[WARN] Skipping mismatched APKMirror button link: "
                f"{_short_url(rel_url)}",
                flush=True,
            )
            return None, False, "page_mismatch"

        out = self._process_variant_page(
            ctx, rel_url, "bundle" in dl_btn.text.lower()
        )
        if not out:
            return None, False, "button"
        if self._verify_downloaded_package(ctx, out):
            clear_failure_reason(ctx)
            return out, False, "button"
        return None, True, "button"

    def _download_variant(
        self, ctx: Context, rel_url: str, ver_code: str, force_b: bool
    ) -> str | None:
        parsed = self._load_release_page(ctx, rel_url)
        if not parsed:
            return None

        soup, rows, final_url = parsed
        if not self._is_valid_release_page(ctx, soup, rel_url, final_url):
            set_failure_reason(
                ctx,
                f"APKMirror release page did not match {ctx.target_ver}",
                transient=False,
            )
            return None

        if rows:
            out = self._find_variant_in_rows(ctx, rows, ver_code, force_b)
            if out and self._verify_downloaded_package(ctx, out):
                clear_failure_reason(ctx)
                return out
            if out:
                return None

            print(
                "[WARN] No matching variants found in release table.",
                flush=True,
            )
            if not getattr(ctx, "failure_reason", ""):
                set_failure_reason(
                    ctx,
                    f"APKMirror release found, but no {ctx.arch} variant "
                    f"matched (vc={ver_code or '?'})",
                    transient=False,
                )
            return None

        dl_btn = soup.find(
            lambda tag: tag.name == "a"
            and "downloadButton" in tag.get("class", [])
            and "variantsButton" not in tag.get("class", [])
        )

        if dl_btn:
            out = self._process_variant_page(
                ctx, rel_url, "bundle" in dl_btn.text.lower()
            )
            if out and self._verify_downloaded_package(ctx, out):
                clear_failure_reason(ctx)
                return out
            return None

        print(
            "[WARN] Release table and fallback download button both missing.",
            flush=True,
        )
        set_failure_reason(
            ctx,
            "APKMirror release table and fallback download button missing",
            transient=True,
        )
        return None

    def _retry_deferred_candidates(
        self,
        ctx: Context,
        deferred: list[str],
        bad_urls: set[str],
        ver_code: str | None,
        force_b: bool,
        page_cache: dict[str, tuple[BeautifulSoup, list[Any], str]],
        state: dict[str, Any],
    ) -> str | None:
        """Runs relaxed variant passes over deferred cached candidates."""
        for rel_url in deferred:
            if rel_url in bad_urls:
                continue
            out, rejected, page_kind = self._try_release_candidate(
                ctx, rel_url, ver_code, force_b, (2, 4), page_cache
            )
            if out:
                return out
            if rejected:
                bad_urls.add(rel_url)
                state["rejected_count"] += 1
                if state["rejected_count"] >= MAX_PACKAGE_MISMATCH_RETRIES:
                    return None
            elif page_kind == "rows":
                state["saw_missing_variant"] = True
        return None

    def scrape(self, ctx: Context) -> str | None:
        """Executes the scraping process from APKMirror."""
        print(f"[TIER 1] APKMirror: v{ctx.target_ver}", flush=True)
        clear_failure_reason(ctx)
        ver_code = _resolve_ver_code(ctx.app_data, ctx.arch)
        force_b = ctx.app_data.get("force_bundle", False)

        self._log_target_info(ctx, ver_code)

        try:
            page_cache: dict[str, tuple[BeautifulSoup, list[Any], str]] = {}
            deferred: list[str] = []
            bad_urls: set[str] = set()
            state: dict[str, Any] = {
                "rejected_count": 0,
                "saw_missing_variant": False,
                "saw_page_mismatch": False,
                "saw_button_failure": False,
                "saw_empty_page": False,
            }
            saw_candidate = False
            flushed_stable = False

            for priority, rel_url in self._iter_candidate_entries(ctx):
                saw_candidate = True
                # Exhaust relaxed stable candidates before considering beta/other
                # fallbacks even when a beta happens to carry an exact version code.
                if priority > 0 and not flushed_stable:
                    flushed_stable = True
                    out = self._retry_deferred_candidates(
                        ctx, deferred, bad_urls, ver_code, force_b, page_cache, state
                    )
                    if out:
                        return out
                    deferred.clear()
                    if state["rejected_count"] >= MAX_PACKAGE_MISMATCH_RETRIES:
                        return None

                strict_passes = (1, 3) if ver_code else (1, 2, 3, 4)
                out, rejected, page_kind = self._try_release_candidate(
                    ctx, rel_url, ver_code, force_b, strict_passes, page_cache
                )
                if out:
                    return out
                if rejected:
                    bad_urls.add(rel_url)
                    state["rejected_count"] += 1
                    if state["rejected_count"] >= MAX_PACKAGE_MISMATCH_RETRIES:
                        return None
                    continue
                if ver_code and page_kind == "rows":
                    deferred.append(rel_url)
                elif page_kind == "rows":
                    state["saw_missing_variant"] = True
                elif page_kind == "page_mismatch":
                    state["saw_page_mismatch"] = True
                elif page_kind == "button":
                    state["saw_button_failure"] = True
                elif page_kind == "empty":
                    state["saw_empty_page"] = True

            if deferred:
                out = self._retry_deferred_candidates(
                    ctx, deferred, bad_urls, ver_code, force_b, page_cache, state
                )
                if out:
                    return out

            rejected_count = state["rejected_count"]
            if not saw_candidate:
                print("[WARN] Release not found.", flush=True)
            elif state["saw_missing_variant"] and not rejected_count:
                print(
                    "[WARN] No matching variants found in release table.",
                    flush=True,
                )
                if not getattr(ctx, "failure_reason", ""):
                    set_failure_reason(
                        ctx,
                        f"APKMirror release found, but no {ctx.arch} variant "
                        f"matched (vc={ver_code or '?'})",
                        transient=False,
                    )
            elif (
                state["saw_page_mismatch"]
                and not rejected_count
                and not state["saw_button_failure"]
                and not getattr(ctx, "failure_reason", "")
            ):
                set_failure_reason(
                    ctx,
                    f"APKMirror candidate pages did not match {ctx.target_ver}",
                    transient=False,
                )
            elif (
                state["saw_empty_page"]
                and not state["saw_button_failure"]
                and not rejected_count
                and not getattr(ctx, "failure_reason", "")
            ):
                set_failure_reason(
                    ctx,
                    "APKMirror release table and fallback download button missing",
                    transient=True,
                )
            elif (
                state["saw_button_failure"]
                and not rejected_count
                and not getattr(ctx, "failure_reason", "")
            ):
                set_failure_reason(
                    ctx,
                    "APKMirror variant download failed",
                    transient=True,
                )
            return None
        except Exception as err:
            print(f"[ERROR] Tier 1 failed: {err}", flush=True)
            set_failure_reason(
                ctx, f"APKMirror scraper error: {err}", transient=True
            )
        return None

    @staticmethod
    def _log_target_info(ctx: Context, ver_code: str | None) -> None:
        """Logs the target package, version, arch, and expected version code."""
        print(f"[INFO] Target package: {ctx.pkg}", flush=True)
        print(f"[INFO] Target version: {ctx.target_ver}", flush=True)
        print(f"[INFO] Target arch: {ctx.arch}", flush=True)
        print(
            f"[INFO] Expected version code (from JSON): "
            f"{ver_code or '<missing>'}",
            flush=True,
        )

        if not ver_code:
            print(
                "[WARN] No version code found in app_data.version_codes "
                f"for arch '{ctx.arch}'. Cannot verify exact build.",
                flush=True,
            )

"""Minimal Android binary XML reader used to verify APK identity attributes.

The vault sync workflow must never publish a Google Play latest artifact under
an older target version or an unrelated package returned by fuzzy search.
Pulling a full APK parser into the runtime just for those checks would add a
large dependency, so this module reads the binary ``AndroidManifest.xml`` chunk
stream directly.

Only the small XML subset needed for ``manifest`` attributes is implemented.
Malformed or unusual manifests raise :class:`ManifestParseError` (or are
reported as ``None`` by :func:`read_manifest_info` and friends) instead of
guessing.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import shutil
import struct
import tempfile
from typing import Any
import zipfile

RES_XML_TYPE = 0x0003
RES_STRING_POOL_TYPE = 0x0001
RES_XML_START_ELEMENT_TYPE = 0x0102
STRING_POOL_UTF8_FLAG = 0x0100
NO_ENTRY = 0xFFFFFFFF
TYPE_STRING = 0x03
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_APK_MEMBER_BYTES = 1536 * 1024 * 1024
MAX_NESTED_APKS = 24
CHUNK_SIZE = 1024 * 1024
MANIFEST_ELEMENT = "manifest"
PACKAGE_ATTRIBUTE = "package"
VERSION_ATTRIBUTE = "versionName"


@dataclass(frozen=True)
class ManifestInfo:
    """Identity fields read from an APK's AndroidManifest.xml."""

    package: str | None = None
    version_name: str | None = None


class ManifestParseError(ValueError):
    """Raised when an AndroidManifest.xml chunk stream is malformed."""


def _u16(data: bytes, offset: int) -> int:
    """Reads a little-endian uint16 with bounds checking."""
    if offset < 0 or offset + 2 > len(data):
        raise ManifestParseError("truncated uint16")
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    """Reads a little-endian uint32 with bounds checking."""
    if offset < 0 or offset + 4 > len(data):
        raise ManifestParseError("truncated uint32")
    return struct.unpack_from("<I", data, offset)[0]


def _decode_utf8_length(data: bytes, offset: int) -> tuple[int, int]:
    """Decodes ResStringPool's one-or-two byte UTF-8 length prefix."""
    if offset >= len(data):
        raise ManifestParseError("truncated UTF-8 length")
    first = data[offset]
    if first & 0x80:
        if offset + 1 >= len(data):
            raise ManifestParseError("truncated UTF-8 length")
        return ((first & 0x7F) << 8) | data[offset + 1], offset + 2
    return first, offset + 1


def _parse_string_pool(
    data: bytes, offset: int, chunk_size: int
) -> list[str]:
    """Parses a ResStringPool chunk into a list of decoded strings."""
    if chunk_size < 28:
        raise ManifestParseError("string pool header too small")

    string_count, _style_count, flags, strings_start, _styles_start = (
        struct.unpack_from("<IIIII", data, offset + 8)
    )
    if string_count > 1_000_000:
        raise ManifestParseError("unreasonable string pool size")

    table_end = offset + 28 + (string_count * 4)
    if table_end > offset + chunk_size:
        raise ManifestParseError("string offset table exceeds chunk")

    pool_end = offset + chunk_size
    strings_base = offset + strings_start
    if strings_start and strings_base > pool_end:
        raise ManifestParseError("string data exceeds chunk")

    strings: list[str] = []
    for index in range(string_count):
        relative = _u32(data, offset + 28 + (index * 4))
        position = strings_base + relative
        if position >= pool_end:
            raise ManifestParseError("string offset outside chunk")

        if flags & STRING_POOL_UTF8_FLAG:
            _utf16_length, position = _decode_utf8_length(data, position)
            byte_length, position = _decode_utf8_length(data, position)
            end = position + byte_length
            if end > pool_end:
                raise ManifestParseError("UTF-8 string exceeds chunk")
            value = data[position:end].decode("utf-8", errors="replace")
        else:
            char_length = _u16(data, position)
            position += 2
            end = position + (char_length * 2)
            if end > pool_end:
                raise ManifestParseError("UTF-16 string exceeds chunk")
            value = data[position:end].decode("utf-16-le", errors="replace")

        strings.append(value)

    return strings


def _read_attribute_string(
    data: bytes, attribute: int, strings: list[str]
) -> str | None:
    """Decodes a string attribute value from a binary XML element."""
    raw_index = _u32(data, attribute + 8)
    if raw_index != NO_ENTRY and raw_index < len(strings):
        value = strings[raw_index]
    else:
        data_type = data[attribute + 15]
        data_value = _u32(data, attribute + 16)
        if data_type != TYPE_STRING or data_value >= len(strings):
            return None
        value = strings[data_value]

    stripped = value.strip()
    return stripped or None


def _parse_start_element(
    data: bytes, offset: int, chunk_size: int, strings: list[str]
) -> ManifestInfo:
    """Extracts package and versionName attributes from a manifest element."""
    if chunk_size < 36:
        raise ManifestParseError("start element header too small")

    tag_index = _u32(data, offset + 20)
    if tag_index >= len(strings) or strings[tag_index] != MANIFEST_ELEMENT:
        return ManifestInfo()

    attribute_start = _u16(data, offset + 24)
    attribute_size = _u16(data, offset + 26)
    attribute_count = _u16(data, offset + 28)
    if attribute_size < 20:
        raise ManifestParseError("invalid attribute size")

    chunk_end = offset + chunk_size
    attribute_base = offset + 16 + attribute_start
    package: str | None = None
    version_name: str | None = None

    for index in range(attribute_count):
        attribute = attribute_base + (index * attribute_size)
        if attribute + 20 > chunk_end:
            raise ManifestParseError("attribute exceeds chunk")

        name_index = _u32(data, attribute + 4)
        if name_index >= len(strings):
            continue
        attr_name = strings[name_index]
        if attr_name not in (PACKAGE_ATTRIBUTE, VERSION_ATTRIBUTE):
            continue

        value = _read_attribute_string(data, attribute, strings)
        if not value:
            continue
        if attr_name == PACKAGE_ATTRIBUTE and package is None:
            package = value
        elif attr_name == VERSION_ATTRIBUTE and version_name is None:
            version_name = value

        if package and version_name:
            break

    return ManifestInfo(package=package, version_name=version_name)


def find_manifest_info(data: bytes) -> ManifestInfo:
    """Extracts package and versionName from binary AndroidManifest.xml."""
    if len(data) < 8:
        raise ManifestParseError("manifest too small")

    xml_type, header_size, _total_size = struct.unpack_from("<HHI", data, 0)
    if xml_type != RES_XML_TYPE:
        raise ManifestParseError("not a binary XML document")
    if header_size < 8 or header_size > len(data):
        raise ManifestParseError("invalid XML header size")

    strings: list[str] = []
    offset = header_size
    while offset + 8 <= len(data):
        chunk_type, _chunk_header, chunk_size = struct.unpack_from(
            "<HHI", data, offset
        )
        if chunk_size < 8:
            raise ManifestParseError("invalid chunk size")
        if offset + chunk_size > len(data):
            raise ManifestParseError("chunk exceeds manifest")

        if chunk_type == RES_STRING_POOL_TYPE:
            strings = _parse_string_pool(data, offset, chunk_size)
        elif chunk_type == RES_XML_START_ELEMENT_TYPE and strings:
            info = _parse_start_element(data, offset, chunk_size, strings)
            if info.package or info.version_name:
                return info

        offset += chunk_size

    return ManifestInfo()


def find_version_name(data: bytes) -> str | None:
    """Extracts versionName from an in-memory binary AndroidManifest.xml."""
    return find_manifest_info(data).version_name


def _read_manifest_member(archive: zipfile.ZipFile) -> bytes:
    """Reads the root AndroidManifest.xml with a strict size bound."""
    info = archive.getinfo("AndroidManifest.xml")
    if info.file_size > MAX_MANIFEST_BYTES:
        raise ManifestParseError("manifest exceeds size limit")
    with archive.open(info) as manifest:
        data = manifest.read(MAX_MANIFEST_BYTES + 1)
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestParseError("manifest exceeds size limit")
    return data


def _apk_candidates(names: list[str]) -> list[str]:
    """Orders nested APKs so the base package is inspected first."""
    apks = [
        name for name in names
        if name.lower().endswith(".apk") and not name.endswith("/")
    ]

    def rank(name: str) -> tuple[int, int, str]:
        base = name.rsplit("/", 1)[-1].lower()
        if base == "base.apk":
            return (0, len(name), name)
        if ".config." in base or base.startswith("split_config"):
            return (2, len(name), name)
        return (1, len(name), name)

    return sorted(apks, key=rank)


def _read_nested_info(
    archive: zipfile.ZipFile, member: str
) -> ManifestInfo:
    """Extracts package and versionName from an APK inside a split bundle."""
    info = archive.getinfo(member)
    if info.file_size > MAX_APK_MEMBER_BYTES:
        raise ManifestParseError("nested APK exceeds size limit")

    with tempfile.TemporaryFile(prefix="apk-manifest-") as nested:
        with archive.open(info) as source:
            shutil.copyfileobj(source, nested, length=CHUNK_SIZE)
        nested.seek(0)
        with zipfile.ZipFile(nested, "r") as inner:
            if "AndroidManifest.xml" not in inner.namelist():
                return ManifestInfo()
            return find_manifest_info(_read_manifest_member(inner))


def read_manifest_info(path: str) -> ManifestInfo:
    """Returns package and versionName stored in an APK, XAPK, APKM, or APKS.

    Missing fields stay ``None``. Callers must treat missing fields as
    unverified and never relabel an unconfirmed artifact.
    """
    try:
        with zipfile.ZipFile(path, "r") as archive:
            names = archive.namelist()
            if "AndroidManifest.xml" in names:
                try:
                    info = find_manifest_info(_read_manifest_member(archive))
                except ManifestParseError:
                    info = ManifestInfo()
                if info.package or info.version_name:
                    return info

            partial: ManifestInfo | None = None
            for member in _apk_candidates(names)[:MAX_NESTED_APKS]:
                try:
                    info = _read_nested_info(archive, member)
                except ManifestParseError:
                    continue
                if info.package and info.version_name:
                    return info
                if (info.package or info.version_name) and partial is None:
                    partial = info
            if partial is not None:
                return partial
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile):
        return ManifestInfo()
    return ManifestInfo()


def read_version_name(path: str) -> str | None:
    """Returns the versionName stored in an APK, XAPK, APKM, or APKS file.

    ``None`` means the container was readable but no versionName could be
    confirmed. The caller must treat that as unverified and never relabel the
    artifact as a different version.
    """
    return read_manifest_info(path).version_name


def read_package_name(path: str) -> str | None:
    """Returns the manifest package name stored in an APK/XAPK/APKM/APKS."""
    return read_manifest_info(path).package


_VERSION_PREFIX_RE = re.compile(r"(\d+(?:\.\d+)+)")
_BUILD_SUFFIX_RE = re.compile(r"^(?P<base>.*\d)-(?P<build>\d{4,})$")
_WS_UNDERSCORE_RE = re.compile(r"[\s_]+")
_CODE_ALIAS_RE = re.compile(r"^(\d+)\s*\((v?\d+(?:\.\d+)+)\)$", re.IGNORECASE)
_EMBEDDED_VERSION_RE = re.compile(
    r"(?<![\d.])v?(\d+(?:\.\d+)+)(?![\d.])", re.IGNORECASE
)
_HAS_BUILD_WORD_RE = re.compile(
    r"(?:^|[^a-z0-9])build[-_.\s]*\d+", re.IGNORECASE
)
_TRAILING_DIST_SUFFIX_RE = re.compile(
    r"(?:"
    r"-(?:googleplay|play|gms|nogms|release|arm64-v8a|armeabi-v7a|x86_64|x86|allabis|uni|pro)"
    r"|\s*\(\d+\)"
    r")+$",
    re.IGNORECASE,
)


def _normalize_version(value: str) -> str:
    """Normalizes a version for equality checks, not for filenames."""
    text = value.strip()
    if len(text) > 1 and text[0] in "vV" and text[1].isdigit():
        text = text[1:]
    return text.casefold()


def _clean_version(value: str) -> str:
    """Normalizes a version and drops channel labels such as ``:RELEASE``."""
    return _normalize_version(value).split(":", 1)[0].strip()


def _fold_separators(value: str) -> str:
    """Normalizes underscores and whitespace runs into single spaces."""
    return _WS_UNDERSCORE_RE.sub(" ", value).strip()


def _split_build(value: str) -> tuple[str, str]:
    """Splits a trailing numeric build suffix (``1.2.3-456789``)."""
    match = _BUILD_SUFFIX_RE.fullmatch(value)
    if not match:
        return value, ""
    return match.group("base"), match.group("build")


def _numeric_prefix(value: str) -> str:
    """Returns the leading dotted version number, if the string starts with one."""
    match = _VERSION_PREFIX_RE.match(value)
    return match.group(1) if match else ""


def _strip_dist_suffixes(value: str) -> str:
    """Strips known store/ABI suffixes and parenthesized codes from manifest versions."""
    return _TRAILING_DIST_SUFFIX_RE.sub("", value).strip()


def _last_embedded_version(value: str) -> str:
    """Returns the last dotted version token inside a label-prefixed string."""
    matches = _EMBEDDED_VERSION_RE.findall(value)
    return matches[-1] if matches else ""


def versions_match(actual: str | None, targets: list[str]) -> bool:
    """Returns True when a manifest version matches any target representation."""
    if not actual:
        return False
    actual_clean = _clean_version(actual)
    if not actual_clean:
        return False
    actual_folded = _fold_separators(actual_clean)
    actual_dist_base = _strip_dist_suffixes(actual_folded)

    for target in targets:
        target_clean = _clean_version(target)
        if not target_clean:
            continue
        target_folded = _fold_separators(target_clean)
        if target_clean == actual_clean or target_folded == actual_folded:
            return True
        # A slash version (for example Teams' ``1416/1.0.0...``) must only be
        # accepted as an exact match; its tail alone identifies another build.
        if "/" in target_clean or "\\" in target_clean:
            continue

        target_base, target_build = _split_build(target_clean)
        if target_build:
            # The manifest may omit an explicit build suffix, but it must
            # never accept a different build number.
            if target_base == actual_clean:
                return True
            continue

        # Handle code-plus-version labels such as ``90200 (9.0.2)``.
        alias = _CODE_ALIAS_RE.fullmatch(target_folded)
        if alias and actual_clean in (
            alias.group(1),
            _normalize_version(alias.group(2)),
        ):
            return True

        # Descriptors such as "- Stable" or "build 25028" are not part of
        # the embedded versionName, so compare its leading numeric run.
        if _numeric_prefix(target_clean) == actual_clean:
            return True

        # Allow manifests carrying store/ABI/code suffixes (e.g. ``1.2.3-gms``,
        # ``1.2.3 (12345)``) when the target itself is a plain version.
        if (
            actual_dist_base
            and actual_dist_base != actual_folded
            and "/" not in actual_clean
            and not _HAS_BUILD_WORD_RE.search(actual_folded)
            and (
                actual_dist_base == target_folded
                or (
                    not _numeric_prefix(target_clean)
                    and not _HAS_BUILD_WORD_RE.search(target_folded)
                    and _last_embedded_version(target_folded) == actual_dist_base
                )
            )
        ):
            return True

        # Handle label-prefixed strings such as ``Android V1.79.5`` or
        # ``Cirrus Uncinus 3.0.4`` whose manifest stores only the numeric tag.
        if (
            not _numeric_prefix(target_clean)
            and not _HAS_BUILD_WORD_RE.search(target_folded)
        ):
            if _last_embedded_version(target_folded) == actual_clean:
                return True
    return False


def target_version_candidates(ctx: Any, target_ver: str = "") -> list[str]:
    """Collects sanitized and matching raw target versions from *ctx*."""
    resolved = str(target_ver or getattr(ctx, "target_ver", "") or "").strip()
    if not resolved or resolved.lower() == "any":
        return []

    candidates = [resolved]
    resolved_folded = _fold_separators(resolved)
    app_data = getattr(ctx, "app_data", None) or {}
    if isinstance(app_data, dict):
        for track in ("stable", "beta"):
            for entry in app_data.get(track) or ():
                raw = str(entry or "").strip()
                if (
                    raw
                    and raw not in candidates
                    and _fold_separators(raw) == resolved_folded
                ):
                    candidates.append(raw)
    return candidates

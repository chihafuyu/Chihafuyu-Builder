"""Regression tests for the HuggingFace source-vault sync workflow."""

from __future__ import annotations

import importlib
import importlib.util
import io
import json
import struct
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_module(name, relative_path):
    """Loads a repository module by file path, avoiding static imports."""
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


VAULT = _load_module("builder_vault_sync", ".github/scripts/vault_sync.py")
APK_MANIFEST = _load_module("builder_apk_manifest", "core/apk_manifest.py")
CONTEXT = _load_module("builder_context", "core/context.py")
hf_config = importlib.import_module("core.hf_config")
tier0 = importlib.import_module("scrapers.tier0_huggingface")
tier6 = importlib.import_module("scrapers.tier6_google_play")


def _utf8_length(value: int) -> bytes:
    """Encodes a ResStringPool UTF-8 length prefix."""
    if value > 0x7F:
        return bytes([0x80 | (value >> 8), value & 0xFF])
    return bytes([value])


def _axml_string_pool(strings):
    """Builds a UTF-8 ResStringPool chunk for the test manifest."""
    encoded = [value.encode("utf-8") for value in strings]
    string_data = b""
    offsets = []
    for value, raw in zip(strings, encoded):
        offsets.append(len(string_data))
        string_data += (
            _utf8_length(len(value))
            + _utf8_length(len(raw))
            + raw
            + b"\x00"
        )

    table_size = 28 + (4 * len(strings))
    strings_start = (table_size + 3) // 4 * 4
    chunk_size = (strings_start + len(string_data) + 3) // 4 * 4

    chunk = struct.pack("<HHI", 0x0001, 28, chunk_size)
    chunk += struct.pack(
        "<IIIII", len(strings), 0, 0x0100, strings_start, 0
    )
    chunk += b"".join(struct.pack("<I", offset) for offset in offsets)
    chunk += b"\x00" * (strings_start - len(chunk))
    chunk += string_data
    chunk += b"\x00" * (chunk_size - len(chunk))
    return chunk


def _axml_manifest(version, package=None):
    """Builds a minimal binary AndroidManifest.xml with package/version."""
    strings = [
        "manifest",
        "versionName",
        version,
        "android",
        "http://schemas.android.com/apk/res/android",
    ]
    tag_index = strings.index("manifest")
    version_name_index = strings.index("versionName")
    version_value_index = strings.index(version)
    android_index = strings.index("android")

    attrs = [
        struct.pack(
            "<IIIHBBI",
            android_index,
            version_name_index,
            0xFFFFFFFF,
            8,
            0,
            0x03,
            version_value_index,
        )
    ]
    if package is not None:
        strings.extend(["package", package])
        pkg_attr_index = strings.index("package")
        pkg_value_index = strings.index(package)
        attrs.insert(
            0,
            struct.pack(
                "<IIIHBBI",
                0xFFFFFFFF,
                pkg_attr_index,
                0xFFFFFFFF,
                8,
                0,
                0x03,
                pkg_value_index,
            ),
        )

    extension = struct.pack(
        "<IIHHHHHH",
        0xFFFFFFFF,
        tag_index,
        20,
        20,
        len(attrs),
        0,
        0,
        0,
    )
    element = struct.pack(
        "<HHIII",
        0x0102,
        16,
        16 + len(extension) + (len(attrs) * 20),
        1,
        0xFFFFFFFF,
    )
    element += extension + b"".join(attrs)

    pool = _axml_string_pool(strings)
    total_size = 8 + len(pool) + len(element)
    header = struct.pack("<HHI", 0x0003, 8, total_size)
    return header + pool + element


def _make_zip(members):
    """Builds an in-memory ZIP archive from a member mapping."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def _make_apk(version, package=None):
    """Builds a minimal APK-like ZIP containing an AndroidManifest.xml."""
    return _make_zip({
        "AndroidManifest.xml": _axml_manifest(version, package=package),
        "classes.dex": b"dex\n035\x00",
    })


def test_vault_filename_matches_tier0_sanitizer():
    """Tier 0 and the uploader must agree on slash/colon handling."""
    name = CONTEXT.vault_filename(
        "com.microsoft.teams", "1416/1.0.0.2026152302", ".apk"
    )
    assert name == "com.microsoft.teams_1.0.0.2026152302.apk"

    name = CONTEXT.vault_filename(
        "com.example.app", "2026.11-10189:RELEASE", ".apks"
    )
    assert name == "com.example.app_2026.11-10189_RELEASE.apks"


def test_versions_match_accepts_suffix_base_version():
    """APKMirror's numeric base must still match Build/Stable suffixes."""
    assert VAULT.versions_match("351.11", ["351.11 - Stable"])
    assert VAULT.versions_match("2.75.0", ["2.75.0 Build 3"])
    assert VAULT.versions_match("v1.2.3", ["1.2.3"])


def test_versions_match_rejects_slash_tail_only():
    """A slash version must not accept its tail as a different build."""
    target = ["1416/1.0.0.2026152302"]
    assert VAULT.versions_match("1416/1.0.0.2026152302", target)
    assert not VAULT.versions_match("1.0.0.2026152302", target)


def test_versions_match_handles_channel_and_build_suffixes():
    """Channel labels are metadata, but a different build number is not."""
    target = ["2026.11-10189:RELEASE"]
    assert VAULT.versions_match("2026.11-10189:RELEASE", target)
    assert VAULT.versions_match("2026.11-10189", target)
    assert VAULT.versions_match("2026.11", target)
    assert not VAULT.versions_match("2026.11-10188", target)


def test_versions_match_handles_sanitized_spaces_and_prefixed_labels():
    """Space/underscore normalization preserves strict build separation."""
    assert VAULT.versions_match("6.6 build 030", ["6.6_build_030"])
    assert not VAULT.versions_match(
        "6.6 build 026", ["6.6_build_030", "6.6 build 030"]
    )
    assert VAULT.versions_match("2.75.0", ["2.75.0_Build_3"])
    assert VAULT.versions_match("90200 (9.0.2)", ["90200_(9.0.2)"])
    assert VAULT.versions_match("9.0.2", ["90200_(9.0.2)"])
    assert VAULT.versions_match("90200", ["90200_(9.0.2)"])
    assert not VAULT.versions_match("88600", ["90200_(9.0.2)"])
    assert VAULT.versions_match("1.79.5", ["Android_V1.79.5"])
    assert not VAULT.versions_match("1.79.4", ["Android_V1.79.5"])
    assert VAULT.versions_match("1.2.3-gms", ["1.2.3"])
    assert VAULT.versions_match("1.2.3-play", ["Android_V1.2.3"])
    assert VAULT.versions_match("1.2.3 (12345)", ["1.2.3"])
    assert not VAULT.versions_match("6.6 build 026", ["6.6_build_030"])
    assert VAULT.versions_match("1.2.3", ["Android 6.0 - 1.2.3"])
    assert not VAULT.versions_match("6.0", ["Android 6.0 - 1.2.3"])
    assert APK_MANIFEST.target_version_candidates(
        type("_Ctx", (), {"target_ver": "7.9.5 G", "app_data": {"stable": ["7.9.5_G"]}})()
    ) == ["7.9.5 G", "7.9.5_G"]


def test_apk_manifest_reader_extracts_plain_apk_version(tmp_path):
    """A plain APK manifest is parsed without third-party APK libraries."""
    apk_path = tmp_path / "sample.apk"
    apk_path.write_bytes(_make_apk("8.10.0"))
    assert APK_MANIFEST.read_version_name(str(apk_path)) == "8.10.0"


def test_apk_manifest_reader_finds_base_apk_in_bundle(tmp_path):
    """Split bundles are inspected through their base APK."""
    bundle_path = tmp_path / "sample.apks"
    bundle_path.write_bytes(_make_zip({
        "split_config.arm64_v8a.apk": _make_apk("8.10.0"),
        "base.apk": _make_apk("8.10.0"),
    }))
    assert APK_MANIFEST.read_version_name(str(bundle_path)) == "8.10.0"


def test_apk_manifest_reader_returns_none_for_garbage(tmp_path):
    """Malformed containers are rejected instead of returning a guess."""
    bad_path = tmp_path / "broken.apk"
    bad_path.write_bytes(b"not a zip")
    assert APK_MANIFEST.read_version_name(str(bad_path)) is None


def test_apk_manifest_reader_extracts_package_and_version(tmp_path):
    """Plain APKs and bundles report both packageName and versionName."""
    apk_path = tmp_path / "adguard.apk"
    apk_path.write_bytes(_make_apk("4.16.1", package="com.adguard.android"))
    info = APK_MANIFEST.read_manifest_info(str(apk_path))
    assert info.package == "com.adguard.android"
    assert info.version_name == "4.16.1"
    assert APK_MANIFEST.read_package_name(str(apk_path)) == "com.adguard.android"

    bundle_path = tmp_path / "adguard.apks"
    bundle_path.write_bytes(
        _make_zip({
            "split_config.arm64_v8a.apk": _make_apk(
                "4.16.1", package="com.adguard.android"
            ),
            "base.apk": _make_apk("4.16.1", package="com.adguard.android"),
        })
    )
    bundle_info = APK_MANIFEST.read_manifest_info(str(bundle_path))
    assert bundle_info.package == "com.adguard.android"
    assert bundle_info.version_name == "4.16.1"


def _write_ecosystem(root, ecosystem, toggles, apps):
    """Creates the minimal config/ecosystem pair used by plan tests."""
    config_dir = root / "config"
    ecosystem_dir = root / "ecosystem"
    config_dir.mkdir(parents=True, exist_ok=True)
    ecosystem_dir.mkdir(parents=True, exist_ok=True)

    lines = ["[apps]"]
    for key, enabled in toggles.items():
        lines.append(f'"{key}" = {"true" if enabled else "false"}')
    (config_dir / f"apps-{ecosystem}.toml").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    (ecosystem_dir / f"{ecosystem}.json").write_text(
        json.dumps({ecosystem: {"apps": apps}}, indent=2),
        encoding="utf-8",
    )


def _app(package, stable, beta=None, **extra):
    """Builds one ecosystem app entry."""
    value = {
        "package": package,
        "stable": stable,
        "beta": beta or [],
        "archive_id": "ZeNiX",
    }
    value.update(extra)
    return value


def test_build_plans_respects_toml_and_version_selection(tmp_path):
    """Only enabled TOML apps with a concrete version become plans."""
    _write_ecosystem(
        tmp_path,
        "eco",
        {"enabled-a": True, "disabled": False, "enabled-b": True},
        {
            "enabled-a": _app("com.example.a", ["1.2.3"]),
            "disabled": _app("com.example.disabled", ["9.9.9"]),
            "enabled-b": _app("com.example.b", [], ["2.0.0"]),
            "not-in-toml": _app("com.example.notoml", ["3.0.0"]),
        },
    )

    plans, errors, matched = VAULT._build_plans(
        tmp_path, ["eco"], ["all"], "stable", {}, ""
    )
    assert [plan.package for plan in plans] == ["com.example.a"]
    assert any("enabled-b" == error.get("app") for error in errors)
    assert not any(plan.package == "com.example.disabled" for plan in plans)
    assert not any(plan.package == "com.example.notoml" for plan in plans)
    assert matched == set()


def test_build_plans_beta_and_custom_version(tmp_path):
    """Beta selection and explicit pins resolve the same way as Builder."""
    _write_ecosystem(
        tmp_path,
        "eco",
        {"enabled-b": True},
        {"enabled-b": _app("com.example.b", ["1.0.0"], ["2.0.0"])},
    )

    plans, errors, _ = VAULT._build_plans(
        tmp_path, ["eco"], ["all"], "beta", {}, ""
    )
    assert not errors
    assert plans[0].version_raw == "2.0.0"

    plans, errors, _ = VAULT._build_plans(
        tmp_path, ["eco"], ["all"], "stable", {"enabled-b": "7.7.7"}, ""
    )
    assert not errors
    assert plans[0].version_raw == "7.7.7"


def test_build_plans_dedupes_shared_package_and_prefers_bundle(tmp_path):
    """One package/version is downloaded once even across ecosystems."""
    _write_ecosystem(
        tmp_path,
        "one",
        {"shared": True},
        {"shared": _app("com.example.shared", ["5.0.0"])},
    )
    _write_ecosystem(
        tmp_path,
        "two",
        {"shared": True},
        {"shared": _app("com.example.shared", ["5.0.0"], force_bundle=True)},
    )

    plans, errors, _ = VAULT._build_plans(
        tmp_path, ["one", "two"], ["all"], "stable", {}, ""
    )
    assert not errors
    assert len(plans) == 1
    assert plans[0].related == ["one/shared", "two/shared"]
    assert plans[0].app_data["force_bundle"] is True


def test_unknown_ecosystem_lists_valid_names(tmp_path):
    """Unknown-ecosystem errors list valid names to speed up debugging."""
    _write_ecosystem(
        tmp_path,
        "legendsciber",
        {"app": True},
        {"app": _app("com.example.app", ["1.0.0"])},
    )
    _write_ecosystem(
        tmp_path,
        "hxreborn",
        {"app": True},
        {"app": _app("com.example.other", ["1.0.0"])},
    )

    with pytest.raises(VAULT.ConfigError) as exc_info:
        VAULT._resolve_ecosystems(tmp_path, "legendscriber")
    message = str(exc_info.value)
    assert "unknown ecosystem 'legendscriber'" in message
    assert "valid ecosystems are: hxreborn, legendsciber" in message
    assert "case-insensitive" in message
    assert "Did you mean 'legendsciber'?" in message

    # Correct spelling (any case) still resolves.
    assert VAULT._resolve_ecosystems(tmp_path, "LegendSciber") == [
        "legendsciber"
    ]


def test_run_blank_apps_follows_enabled_toml(tmp_path):
    """An empty workflow app filter means every true TOML entry, nothing else."""
    _write_ecosystem(
        tmp_path,
        "eco",
        {"enabled": True, "disabled": False},
        {
            "enabled": _app("com.example.enabled", ["1.0.0"]),
            "disabled": _app("com.example.disabled", ["2.0.0"]),
        },
    )
    out_dir = tmp_path / "out"
    args = VAULT.parse_arguments([
        "--ecosystems",
        "eco",
        "--apps",
        "",
        "--dry-run",
        "--repo-root",
        str(tmp_path),
        "--output-dir",
        str(out_dir),
    ])

    assert VAULT.run(args) == 0
    summary = json.loads(
        (out_dir / "vault-sync-summary.json").read_text(encoding="utf-8")
    )
    assert summary["requested"]["apps"] == ["all"]
    assert [result["app"] for result in summary["results"]] == ["enabled"]


def test_run_verified_scraper_contains_construction_crash(tmp_path):
    """A scraper whose constructor raises becomes a failed outcome."""
    plan = VAULT.ArtifactPlan(
        repo="owner/vault",
        package="com.example.app",
        version_raw="1.0.0",
        version_name="1.0.0",
        filename_stem="com.example.app_1.0.0",
        app_key="app",
        ecosystem="eco",
        app_data={"package": "com.example.app"},
    )

    class _BrokenScraper:
        """Scraper whose construction always blows up."""

        def __init__(self):
            raise RuntimeError("constructor boom")

    outcome = VAULT._run_verified_scraper(
        _BrokenScraper,
        plan,
        str(tmp_path),
        VAULT.RateLimiter(0.0),
        "arm64-v8a",
        source="apkmirror",
        label="APKMirror",
        scanner_verified=True,
    )
    assert outcome.path is None
    assert outcome.transient is True
    assert "RuntimeError" in outcome.reason


def test_run_continues_after_unexpected_plan_failure(tmp_path, monkeypatch):
    """One exploding plan is recorded failed; later plans still process."""
    _write_ecosystem(
        tmp_path,
        "eco",
        {"aaa": True, "bbb": True},
        {
            "aaa": _app("com.example.aaa", ["1.0.0"]),
            "bbb": _app("com.example.bbb", ["1.0.0"]),
        },
    )

    def fake_process_plan(plan, **_kwargs):
        if plan.app_key == "aaa":
            raise RuntimeError("simulated plan explosion")
        return (
            VAULT._result_for_plan(
                plan, status="failed", reason="simulated download failure"
            ),
            None,
        )

    monkeypatch.setattr(VAULT, "_process_plan", fake_process_plan)
    out_dir = tmp_path / "out"
    args = VAULT.parse_arguments([
        "--ecosystems", "eco",
        "--apps", "all",
        "--no-upload",
        "--delay-seconds", "0",
        "--repo-root", str(tmp_path),
        "--output-dir", str(out_dir),
    ])
    assert VAULT.run(args) == 1
    summary = json.loads(
        (out_dir / "vault-sync-summary.json").read_text(encoding="utf-8")
    )
    by_app = {result["app"]: result for result in summary["results"]}
    assert by_app["aaa"]["status"] == "failed"
    assert "unexpected RuntimeError" in by_app["aaa"]["reason"]
    assert by_app["bbb"]["status"] == "failed"
    assert by_app["bbb"]["reason"] == "simulated download failure"


def _pending_plan(app_key, package, tmp_path):
    """Builds a minimal ArtifactPlan plus its staged file for loop tests."""
    staged = tmp_path / f"{package}_1.0.0.apk"
    staged.write_bytes(b"PK\x03\x04fake")
    return VAULT.ArtifactPlan(
        repo="owner/vault",
        package=package,
        version_raw="1.0.0",
        version_name="1.0.0",
        filename_stem=f"{package}_1.0.0",
        app_key=app_key,
        ecosystem="eco",
        app_data={"package": package},
    ), staged


def test_execute_attempts_publish_failure_marks_failed_without_retry(
    tmp_path, monkeypatch
):
    """A raising publish marks its batch failed once; finally must not retry it."""
    plan_a, staged_a = _pending_plan("aaa", "com.example.aaa", tmp_path)
    plan_b, staged_b = _pending_plan("bbb", "com.example.bbb", tmp_path)
    staged = {"aaa": staged_a, "bbb": staged_b}
    publish_calls = []

    def fake_process_plan(plan, **kwargs):
        result = VAULT._result_for_plan(
            plan, status="downloaded", filename=f"{plan.package}_1.0.0.apk"
        )
        pending = VAULT.PendingUpload(
            path=str(staged[plan.app_key]),
            filename=f"{plan.package}_1.0.0.apk",
            repo=plan.repo,
            metadata={},
            result_index=kwargs["result_index"],
        )
        return result, pending

    def failing_publish(repo, records):
        publish_calls.append([record.filename for record in records])
        raise RuntimeError("publish boom")

    publisher = SimpleNamespace(
        publish=failing_publish,
        pruned_versions=lambda repo, filename: set(),
        keep_files=False,
        flush_manifests=lambda: None,
    )
    monkeypatch.setattr(VAULT, "_process_plan", fake_process_plan)
    results = []
    args = SimpleNamespace(max_runtime_seconds=0, delay_seconds=0)
    interrupted = VAULT._execute_attempts(
        [plan_a, plan_b],
        args,
        tmp_path,
        VAULT.RateLimiter(0.0),
        publisher,
        False,
        results,
        0.0,
    )
    assert interrupted is False
    # Exactly one publish attempt for the batch: the finally-flush is
    # a no-op because the failed batch was already cleared and marked.
    assert publish_calls == [
        ["com.example.aaa_1.0.0.apk", "com.example.bbb_1.0.0.apk"]
    ]
    assert [r["status"] for r in results] == ["failed", "failed"]
    assert all("publish boom" in r["reason"] for r in results)
    assert not staged_a.exists()
    assert not staged_b.exists()


def test_execute_attempts_no_duplicate_skipped_on_cap_and_flush_failure(
    tmp_path, monkeypatch
):
    """Max-runtime tail stays single even when the final flush raises."""
    plans = [
        _pending_plan(key, f"com.example.{key}", tmp_path)[0]
        for key in ("aaa", "bbb", "ccc")
    ]
    stages = {
        plan.app_key: tmp_path / f"{plan.package}_1.0.0.apk"
        for plan in plans
    }

    def fake_process_plan(plan, **kwargs):
        result = VAULT._result_for_plan(
            plan, status="downloaded", filename=f"{plan.package}_1.0.0.apk"
        )
        pending = VAULT.PendingUpload(
            path=str(stages[plan.app_key]),
            filename=f"{plan.package}_1.0.0.apk",
            repo=plan.repo,
            metadata={},
            result_index=kwargs["result_index"],
        )
        return result, pending

    def exploding_pruned(repo, filename):
        raise RuntimeError("prune lookup boom")

    publisher = SimpleNamespace(
        publish=lambda repo, records: {r.filename for r in records},
        pruned_versions=exploding_pruned,
        keep_files=True,
        flush_manifests=lambda: None,
    )
    monkeypatch.setattr(VAULT, "_process_plan", fake_process_plan)
    ticks = iter([1001.0, 1100.0])
    monkeypatch.setattr(VAULT.time, "monotonic", lambda: next(ticks))
    results = []
    args = SimpleNamespace(max_runtime_seconds=60, delay_seconds=0)
    interrupted = VAULT._execute_attempts(
        plans,
        args,
        tmp_path,
        VAULT.RateLimiter(0.0),
        publisher,
        False,
        results,
        1000.0,
    )
    assert interrupted is True
    assert [r["app"] for r in results] == ["aaa", "bbb", "ccc"]
    skipped = [r for r in results if r["status"] == "skipped"]
    assert [r["reason"] for r in skipped] == [
        "max runtime reached",
        "max runtime reached",
    ]


def test_build_plans_app_filters_and_repo_override(tmp_path):
    """App filters can be plain keys or ecosystem-qualified names."""
    _write_ecosystem(
        tmp_path,
        "one",
        {"first": True, "second": True},
        {
            "first": _app("com.example.first", ["1.0.0"]),
            "second": _app("com.example.second", ["2.0.0"]),
        },
    )

    plans, errors, matched = VAULT._build_plans(
        tmp_path, ["one"], ["one/second"], "stable", {}, ""
    )
    assert not errors
    assert [plan.app_key for plan in plans] == ["second"]
    assert matched == {"one/second"}

    plans, errors, _ = VAULT._build_plans(
        tmp_path,
        ["one"],
        ["first"],
        "stable",
        {},
        "owner/vault-test",
    )
    assert not errors
    assert plans[0].repo == "owner/vault-test"


def test_build_plans_allows_same_filename_in_different_repos(tmp_path):
    """A filename only has to be unique inside its own dataset."""
    _write_ecosystem(
        tmp_path,
        "one",
        {"shared": True},
        {"shared": _app("com.example.shared", ["5.0.0"], hf_repo="owner/one")},
    )
    _write_ecosystem(
        tmp_path,
        "two",
        {"shared": True},
        {"shared": _app("com.example.shared", ["5.0.0"], hf_repo="owner/two")},
    )

    plans, errors, _ = VAULT._build_plans(
        tmp_path, ["one", "two"], ["all"], "stable", {}, ""
    )
    assert not errors
    assert sorted(plan.repo for plan in plans) == ["owner/one", "owner/two"]


def test_parse_custom_versions_supports_global_value():
    """A pin without '=' applies globally, as in the patcher CLI."""
    assert VAULT._parse_custom_versions("7.7.7") == {"_global": "7.7.7"}
    parsed = VAULT._parse_custom_versions("app=1.2.3, other=4.5.6")
    assert parsed["app"] == "1.2.3"
    assert parsed["other"] == "4.5.6"


def test_sanitize_source_url_drops_signed_query():
    """Provenance URLs keep identifiers but never signed download keys."""
    url = "https://www.apkmirror.com/download/?key=secret&id=123"
    assert VAULT._sanitize_source_url(url) == (
        "https://www.apkmirror.com/download/?id=123"
    )
    play = "https://play.google.com/store/apps/details?id=com.example.app&hl=en"
    assert VAULT._sanitize_source_url(play) == (
        "https://play.google.com/store/apps/details?id=com.example.app&hl=en"
    )


def _plan(package="com.example.app", version="1.0.0"):
    """Builds a minimal artifact plan for staging tests."""
    return VAULT.ArtifactPlan(
        repo="owner/vault",
        package=package,
        version_raw=version,
        version_name=version,
        filename_stem=f"{package}_{version}",
        app_key="app",
        ecosystem="eco",
    )


def test_stage_artifact_preserves_container_and_renames(tmp_path):
    """A verified original container is moved, not unwrapped or repacked."""
    source = tmp_path / "downloaded.xapk"
    payload = _make_zip({"com.example.app.apk": _make_apk("1.0.0")})
    source.write_bytes(payload)

    staged = Path(VAULT._stage_artifact(_plan(), str(source), tmp_path))
    assert staged.name == "com.example.app_1.0.0.xapk"
    assert staged.read_bytes() == payload
    assert not source.exists()


def test_delivery_extension_maps_split_zip_to_apks(tmp_path):
    """apkeep ZIP output gets the extension Tier 0 knows how to find."""
    archive = tmp_path / "apkeep-output.zip"
    archive.write_bytes(_make_zip({"base.apk": _make_apk("1.0.0")}))
    assert VAULT._delivery_extension(str(archive)) == ".apks"


def test_delivery_extension_rejects_zip_without_apks(tmp_path):
    """An unrelated ZIP is rejected instead of being relabeled as a bundle."""
    archive = tmp_path / "not-an-apk.zip"
    archive.write_bytes(_make_zip({"readme.txt": b"no apk here"}))
    with pytest.raises(VAULT.ConfigError, match="no APK files"):
        VAULT._delivery_extension(str(archive))


class _FakeCommitOperation:
    """Minimal stand-in for huggingface_hub.CommitOperationAdd."""

    def __init__(self, path_in_repo, path_or_fileobj):
        self.path_in_repo = path_in_repo
        self.path_or_fileobj = path_or_fileobj
        self.is_delete = False


class _FakeCommitOperationDelete:
    """Minimal stand-in for huggingface_hub.CommitOperationDelete."""

    def __init__(self, path_in_repo):
        self.path_in_repo = path_in_repo
        self.is_delete = True


class _FakeApi:
    """Records HuggingFace calls without touching the network."""

    def __init__(
        self, exists=True, files=(), fail_commit=False, fail_uploads=False
    ):
        self.exists = exists
        self.files = set(files)
        self.fail_commit = fail_commit
        self.fail_uploads = fail_uploads
        self.created = []
        self.commits = []
        self.uploads = []
        self.deleted = []

    def repo_exists(self, repo_id, repo_type=None):
        """Reports whether the fake repository exists."""
        return self.exists

    def create_repo(self, repo_id, repo_type=None, private=False):
        """Records repository creation."""
        self.created.append(repo_id)
        self.exists = True

    def list_repo_files(self, repo_id, repo_type=None):
        """Returns the fake inventory."""
        return sorted(self.files)

    def create_commit(
        self, repo_id, operations, commit_message, repo_type=None
    ):
        """Applies a fake batch commit."""
        if self.fail_commit:
            raise RuntimeError("simulated batch failure")
        names = [operation.path_in_repo for operation in operations]
        self.commits.append(names)
        for operation in operations:
            if getattr(operation, "is_delete", False):
                self.files.discard(operation.path_in_repo)
                self.deleted.append(operation.path_in_repo)
            else:
                self.files.add(operation.path_in_repo)

    def upload_file(
        self,
        path_or_fileobj,
        path_in_repo,
        repo_id,
        repo_type=None,
        commit_message="",
    ):
        """Applies a fake single-file upload."""
        if self.fail_uploads:
            raise RuntimeError("simulated upload failure")
        self.uploads.append(path_in_repo)
        self.files.add(path_in_repo)

    def delete_file(
        self,
        path_in_repo,
        repo_id,
        repo_type=None,
        commit_message="",
    ):
        """Applies a fake single-file delete."""
        self.deleted.append(path_in_repo)
        self.files.discard(path_in_repo)


def _fake_publisher(
    monkeypatch, api, tmp_path, prune=False, protected=None
):
    """Builds a VaultPublisher backed by a fake API."""
    monkeypatch.setattr(VAULT, "HF_AVAILABLE", True)
    monkeypatch.setattr(VAULT, "_HfApi", lambda token: api)
    monkeypatch.setattr(VAULT, "_CommitOperationAdd", _FakeCommitOperation)
    monkeypatch.setattr(
        VAULT, "_CommitOperationDelete", _FakeCommitOperationDelete
    )
    return VAULT.VaultPublisher(
        token="test-token",
        enabled=True,
        keep_files=True,
        out_dir=tmp_path,
        prune_old_versions=prune,
        protected_filenames=protected,
    )


def _record(tmp_path, name, metadata=None):
    """Creates a pending upload for a fake local artifact."""
    path = tmp_path / name
    path.write_bytes(b"artifact")
    return VAULT.PendingUpload(
        path=str(path),
        filename=name,
        repo="owner/vault",
        metadata=metadata or {"sha256": "abc"},
        result_index=0,
    )


def test_publisher_skips_existing_and_uploads_manifest(tmp_path, monkeypatch):
    """Existing vault files are found before any download is attempted."""
    api = _FakeApi(exists=True, files={"com.example.app_1.0.0.apk"})
    publisher = _fake_publisher(monkeypatch, api, tmp_path)

    assert publisher.prepare("owner/vault")
    assert publisher.existing(
        "owner/vault", "com.example.app_1.0.0"
    ) == "com.example.app_1.0.0.apk"
    assert not publisher.existing("owner/vault", "com.example.app_2.0.0")

    record = _record(tmp_path, "com.example.app_2.0.0.apk")
    assert publisher.publish("owner/vault", [record]) == {
        record.filename
    }
    publisher.flush_manifests()

    assert record.filename in api.files
    assert "vault_manifest.json" in api.files
    manifest_path = tmp_path / "manifests" / "owner__vault.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["artifacts"][record.filename] == {"sha256": "abc"}


def test_publisher_merges_existing_manifest(tmp_path, monkeypatch):
    """A new run must never drop metadata for artifacts already in the vault."""
    remote_manifest = tmp_path / "remote-manifest.json"
    remote_manifest.write_text(
        json.dumps({
            "schema": 1,
            "artifacts": {"old.apk": {"sha256": "old"}},
        }),
        encoding="utf-8",
    )
    api = _FakeApi(exists=True, files={"old.apk", "vault_manifest.json"})
    publisher = _fake_publisher(monkeypatch, api, tmp_path)
    monkeypatch.setattr(
        VAULT, "_hf_hub_download", lambda **kwargs: str(remote_manifest)
    )

    assert publisher.prepare("owner/vault")
    record = _record(tmp_path, "new.apk")
    publisher.publish("owner/vault", [record])
    publisher.flush_manifests()

    manifest_path = tmp_path / "manifests" / "owner__vault.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert set(manifest["artifacts"]) == {"old.apk", "new.apk"}


def test_publisher_falls_back_to_single_file_commits(tmp_path, monkeypatch):
    """One bad batch commit must not lose the other verified artifacts."""
    api = _FakeApi(exists=True, fail_commit=True)
    publisher = _fake_publisher(monkeypatch, api, tmp_path)
    assert publisher.prepare("owner/vault")

    first = _record(tmp_path, "one.apk")
    second = _record(tmp_path, "two.apk")
    uploaded = publisher.publish("owner/vault", [first, second])

    assert uploaded == {"one.apk", "two.apk"}
    assert api.uploads == ["one.apk", "two.apk"]
    assert {"one.apk", "two.apk"} <= api.files


def test_publisher_does_not_overwrite_unreadable_manifest(tmp_path, monkeypatch):
    """If the remote manifest cannot be parsed, it is left untouched."""
    broken_manifest = tmp_path / "broken-manifest.json"
    broken_manifest.write_text("{not json", encoding="utf-8")
    api = _FakeApi(exists=True, files={"vault_manifest.json"})
    publisher = _fake_publisher(monkeypatch, api, tmp_path)
    monkeypatch.setattr(
        VAULT, "_hf_hub_download", lambda **kwargs: str(broken_manifest)
    )

    assert publisher.prepare("owner/vault")
    record = _record(tmp_path, "new.apk")
    publisher.publish("owner/vault", [record])
    publisher.flush_manifests()

    assert "vault_manifest.json" in api.files
    assert not api.uploads
    assert not (tmp_path / "manifests" / "owner__vault.json").exists()


def _manifest_api(tmp_path, monkeypatch, artifacts):
    """Creates a fake API backed by a readable remote manifest."""
    manifest_path = tmp_path / "remote-manifest.json"
    manifest_path.write_text(
        json.dumps({
            "schema": 1,
            "repo": "owner/vault",
            "artifacts": artifacts,
        }),
        encoding="utf-8",
    )
    api = _FakeApi(
        exists=True, files=set(artifacts) | {"vault_manifest.json"}
    )
    monkeypatch.setattr(
        VAULT, "_hf_hub_download", lambda **kwargs: str(manifest_path)
    )
    return api


def test_publisher_prunes_older_versions_after_upload(tmp_path, monkeypatch):
    """Only the newly uploaded version of a package remains in the vault."""
    api = _manifest_api(
        tmp_path,
        monkeypatch,
        {
            "com.example.app_1.0.0.apk": {
                "package": "com.example.app",
                "version": "1.0.0",
            },
            "com.other.app_1.0.0.apk": {
                "package": "com.other.app",
                "version": "1.0.0",
            },
        },
    )
    publisher = _fake_publisher(monkeypatch, api, tmp_path, prune=True)

    assert publisher.prepare("owner/vault")
    record = _record(
        tmp_path,
        "com.example.app_2.0.0.apk",
        metadata={"package": "com.example.app", "version": "2.0.0"},
    )
    assert publisher.publish("owner/vault", [record]) == {record.filename}
    assert publisher.pruned_versions(
        "owner/vault", record.filename
    ) == {"com.example.app_1.0.0.apk"}
    assert publisher.pruned_count == 1

    assert "com.example.app_1.0.0.apk" not in api.files
    assert "com.other.app_1.0.0.apk" in api.files

    publisher.flush_manifests()
    manifest = json.loads(
        (tmp_path / "manifests" / "owner__vault.json").read_text(
            encoding="utf-8"
        )
    )
    assert set(manifest["artifacts"]) == {
        "com.example.app_2.0.0.apk",
        "com.other.app_1.0.0.apk",
    }


def test_publisher_keeps_old_versions_when_pruning_is_off(
    tmp_path, monkeypatch
):
    """Opting out leaves existing package versions untouched."""
    api = _manifest_api(
        tmp_path,
        monkeypatch,
        {
            "com.example.app_1.0.0.apk": {
                "package": "com.example.app",
                "version": "1.0.0",
            },
        },
    )
    publisher = _fake_publisher(monkeypatch, api, tmp_path)

    assert publisher.prepare("owner/vault")
    record = _record(
        tmp_path,
        "com.example.app_2.0.0.apk",
        metadata={"package": "com.example.app", "version": "2.0.0"},
    )
    publisher.publish("owner/vault", [record])

    assert "com.example.app_1.0.0.apk" in api.files
    assert not api.deleted


def test_publisher_does_not_prune_untracked_files(tmp_path, monkeypatch):
    """Unmanifested files are left alone because ownership is unproven."""
    api = _manifest_api(tmp_path, monkeypatch, {})
    api.files.add("com.example.app_0.9.0.apk")
    publisher = _fake_publisher(monkeypatch, api, tmp_path, prune=True)

    assert publisher.prepare("owner/vault")
    record = _record(
        tmp_path,
        "com.example.app_2.0.0.apk",
        metadata={"package": "com.example.app", "version": "2.0.0"},
    )
    publisher.publish("owner/vault", [record])

    assert "com.example.app_0.9.0.apk" in api.files
    assert not api.deleted


def test_publisher_does_not_prune_other_packages_with_similar_names(
    tmp_path, monkeypatch
):
    """Package metadata wins over filename prefixes such as com.foo_."""
    api = _manifest_api(
        tmp_path,
        monkeypatch,
        {
            "com.foo_bar_1.0.0.apk": {
                "package": "com.foo_bar",
                "version": "1.0.0",
            },
        },
    )
    publisher = _fake_publisher(monkeypatch, api, tmp_path, prune=True)

    assert publisher.prepare("owner/vault")
    record = _record(
        tmp_path,
        "com.foo_2.0.0.apk",
        metadata={"package": "com.foo", "version": "2.0.0"},
    )
    publisher.publish("owner/vault", [record])

    assert "com.foo_bar_1.0.0.apk" in api.files
    assert not api.deleted


def test_publisher_does_not_prune_when_upload_fails(tmp_path, monkeypatch):
    """A failed upload must never remove the previously working artifact."""
    api = _manifest_api(
        tmp_path,
        monkeypatch,
        {
            "com.example.app_1.0.0.apk": {
                "package": "com.example.app",
                "version": "1.0.0",
            },
        },
    )
    api.fail_commit = True
    api.fail_uploads = True
    publisher = _fake_publisher(monkeypatch, api, tmp_path, prune=True)

    assert publisher.prepare("owner/vault")
    record = _record(
        tmp_path,
        "com.example.app_2.0.0.apk",
        metadata={"package": "com.example.app", "version": "2.0.0"},
    )
    assert not publisher.publish("owner/vault", [record])

    assert "com.example.app_1.0.0.apk" in api.files
    assert not api.deleted
    assert not publisher.pruned_count


def test_publisher_can_protect_other_selected_versions(tmp_path, monkeypatch):
    """Versions targeted by the same run are never treated as stale."""
    api = _manifest_api(
        tmp_path,
        monkeypatch,
        {
            "com.example.app_1.0.0.apk": {
                "package": "com.example.app",
                "version": "1.0.0",
            },
        },
    )
    publisher = _fake_publisher(
        monkeypatch,
        api,
        tmp_path,
        prune=True,
        protected={"com.example.app_1.0.0.apk"},
    )

    assert publisher.prepare("owner/vault")
    record = _record(
        tmp_path,
        "com.example.app_2.0.0.apk",
        metadata={"package": "com.example.app", "version": "2.0.0"},
    )
    publisher.publish("owner/vault", [record])

    assert "com.example.app_1.0.0.apk" in api.files
    assert not api.deleted


def test_pinned_filenames_covers_every_ecosystems_versions(tmp_path):
    """Fleet scan pins each enabled app's version across ecosystems."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True, "off": False},
        {
            "shared": _app("com.example.shared", ["3.5.0"]),
            "off": _app("com.example.off", ["9.9.9"]),
        },
    )
    _write_ecosystem(
        tmp_path,
        "eco-b",
        {"shared": True},
        {"shared": _app("com.example.shared", ["3.3.0"])},
    )
    pinned, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is True
    for version in ("3.5.0", "3.3.0"):
        for extension in VAULT.ARTIFACT_EXTENSIONS:
            assert f"com.example.shared_{version}{extension}" in pinned
    # Disabled apps pin nothing.
    assert not any("com.example.off" in name for name in pinned)


def test_publisher_never_prunes_fleet_pinned_versions(tmp_path, monkeypatch):
    """A scoped run protects versions pinned outside its ecosystems."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True},
        {"shared": _app("com.example.shared", ["3.5.0"])},
    )
    _write_ecosystem(
        tmp_path,
        "eco-b",
        {"shared": True},
        {"shared": _app("com.example.shared", ["3.3.0"])},
    )
    api = _manifest_api(
        tmp_path,
        monkeypatch,
        {
            "com.example.shared_3.3.0.apk": {
                "package": "com.example.shared",
                "version": "3.3.0",
            },
            "com.example.shared_3.0.0.apk": {
                "package": "com.example.shared",
                "version": "3.0.0",
            },
        },
    )
    protected, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is True
    publisher = _fake_publisher(
        monkeypatch,
        api,
        tmp_path,
        prune=True,
        protected=protected,
    )
    assert publisher.prepare("owner/vault")
    record = _record(
        tmp_path,
        "com.example.shared_3.5.0.apk",
        metadata={"package": "com.example.shared", "version": "3.5.0"},
    )
    publisher.publish("owner/vault", [record])
    # 3.3.0 is still pinned by eco-b and survives; only the truly
    # unpinned 3.0.0 build is pruned.
    assert "com.example.shared_3.3.0.apk" in api.files
    assert "com.example.shared_3.5.0.apk" in api.files
    assert "com.example.shared_3.0.0.apk" not in api.files
    assert publisher.pruned_versions(
        "owner/vault", record.filename
    ) == {"com.example.shared_3.0.0.apk"}


def test_pinned_filenames_protects_both_selection_tracks(tmp_path):
    """Stable-only and beta-track pins survive regardless of run mode."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True},
        {
            "shared": _app(
                "com.example.shared", ["3.5.0"], beta=["3.6.0-beta.1"]
            )
        },
    )
    pinned, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is True
    assert "com.example.shared_3.5.0.apk" in pinned
    assert "com.example.shared_3.6.0-beta.1.apk" in pinned


def test_pinned_filenames_reports_incomplete_on_broken_config(tmp_path):
    """A malformed unrelated ecosystem marks the scan incomplete."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True},
        {"shared": _app("com.example.shared", ["3.5.0"])},
    )
    broken = tmp_path / "ecosystem" / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    (tmp_path / "config" / "apps-broken.toml").write_text(
        "[apps]\napp = true\n", encoding="utf-8"
    )
    pinned, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is False
    assert "com.example.shared_3.5.0.apk" in pinned


def test_pinned_filenames_marks_unsafe_config_names_incomplete(tmp_path):
    """Unsafe apps-*.toml filenames also mark the scan incomplete."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True},
        {"shared": _app("com.example.shared", ["3.5.0"])},
    )
    (tmp_path / "config" / "apps-bad name.toml").write_text(
        "[apps]\napp = true\n", encoding="utf-8"
    )
    pinned, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is False
    assert "com.example.shared_3.5.0.apk" in pinned


def test_pinned_filenames_incomplete_on_malformed_app_entries(tmp_path):
    """Non-dict entries and invalid packages also fail the scan closed."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"good": True, "scalar": True, "badpkg": True},
        {
            "good": _app("com.example.good", ["1.0.0"]),
            "scalar": "not-a-dict",
            "badpkg": _app("not a package!", ["2.0.0"]),
        },
    )
    pinned, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is False
    assert "com.example.good_1.0.0.apk" in pinned


def test_pinned_filenames_incomplete_on_directory_toggle(tmp_path):
    """A directory named apps-*.toml fails closed, never aborts the scan."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True},
        {"shared": _app("com.example.shared", ["3.5.0"])},
    )
    (tmp_path / "config" / "apps-weird.toml").mkdir()
    pinned, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is False
    assert "com.example.shared_3.5.0.apk" in pinned


def test_pinned_filenames_incomplete_without_any_toggles(tmp_path):
    """No toggle files at all cannot prove nothing is pinned."""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    pinned, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is False
    assert pinned == set()


def test_pinned_filenames_any_pin_stays_complete_but_versionless_fails(
    tmp_path,
):
    """Explicit Any stays complete; empty/missing versions fail closed."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"anyapp": True, "good": True},
        {
            "anyapp": _app("com.example.any", ["Any"]),
            "good": _app("com.example.good", ["1.0.0"]),
        },
    )
    pinned, stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is True
    assert stem_count == 1
    assert "com.example.good_1.0.0.apk" in pinned

    _write_ecosystem(
        tmp_path,
        "eco-b",
        {"versionless": True},
        {"versionless": _app("com.example.versionless", [])},
    )
    pinned, stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is False
    assert stem_count == 1


def test_pinned_filenames_malformed_sibling_track_fails_closed(tmp_path):
    """A healthy stable track must not mask a malformed beta track."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True},
        {
            "shared": _app(
                "com.example.shared", ["3.5.0"], beta=[""]
            )
        },
    )
    pinned, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is False
    assert "com.example.shared_3.5.0.apk" in pinned


def test_pinned_filenames_malformed_stable_preserves_beta_pin(tmp_path):
    """A malformed stable track must not discard a healthy beta pin."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True},
        {
            "shared": _app(
                "com.example.shared", [""], beta=["3.6.0-beta.1"]
            )
        },
    )
    pinned, _stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is False
    assert "com.example.shared_3.6.0-beta.1.apk" in pinned


def test_pinned_filenames_absent_beta_track_stays_complete(tmp_path):
    """No beta field at all (common) is not malformedness."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True},
        {"shared": _app("com.example.shared", ["3.5.0"])},
    )
    pinned, stem_count, complete = VAULT._pinned_filenames(tmp_path)
    assert complete is True
    assert stem_count == 1
    assert "com.example.shared_3.5.0.apk" in pinned


def test_run_disables_pruning_when_pin_scan_incomplete(
    tmp_path, monkeypatch
):
    """run() fails closed: broken unrelated config disables pruning."""
    _write_ecosystem(
        tmp_path,
        "eco-a",
        {"shared": True},
        {"shared": _app("com.example.shared", ["3.5.0"])},
    )
    (tmp_path / "ecosystem" / "broken.json").write_text(
        "{not json", encoding="utf-8"
    )
    (tmp_path / "config" / "apps-broken.toml").write_text(
        "[apps]\napp = true\n", encoding="utf-8"
    )
    captured = {}

    class _CapturingPublisher:
        """Records constructor kwargs instead of talking to HF."""

        pruned_count = 0

        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.active = False

        def flush_manifests(self):
            """No-op stand-in for the real manifest flush."""

    monkeypatch.setattr(VAULT, "VaultPublisher", _CapturingPublisher)
    monkeypatch.setattr(
        VAULT, "_resolve_runtime", lambda _args: ("token", True, False)
    )
    monkeypatch.setattr(
        VAULT,
        "_process_plan",
        lambda **_kw: ({"status": "failed", "reason": "stub"}, None),
    )
    out_dir = tmp_path / "out"
    args = VAULT.parse_arguments([
        "--ecosystems", "eco-a",
        "--apps", "all",
        "--prune-old-versions",
        "--delay-seconds", "0",
        "--repo-root", str(tmp_path),
        "--output-dir", str(out_dir),
    ])
    assert VAULT.run(args) == 1
    assert captured["prune_old_versions"] is False
    assert "com.example.shared_3.5.0.apk" in captured["protected_filenames"]


def test_publisher_protects_versions_uploaded_in_same_batch(
    tmp_path, monkeypatch
):
    """Two versions uploaded together must not delete each other."""
    api = _manifest_api(
        tmp_path,
        monkeypatch,
        {
            "com.example.app_1.0.0.apk": {
                "package": "com.example.app",
                "version": "1.0.0",
            },
        },
    )
    publisher = _fake_publisher(monkeypatch, api, tmp_path, prune=True)

    assert publisher.prepare("owner/vault")
    second = _record(
        tmp_path,
        "com.example.app_2.0.0.apk",
        metadata={"package": "com.example.app", "version": "2.0.0"},
    )
    third = _record(
        tmp_path,
        "com.example.app_3.0.0.apk",
        metadata={"package": "com.example.app", "version": "3.0.0"},
    )
    publisher.publish("owner/vault", [second, third])

    assert "com.example.app_1.0.0.apk" not in api.files
    assert {"com.example.app_2.0.0.apk", "com.example.app_3.0.0.apk"} <= api.files
    assert api.deleted == ["com.example.app_1.0.0.apk"]


def test_parse_arguments_prune_old_versions_defaults_to_off():
    """Local CLI runs only prune when explicitly requested."""
    assert not VAULT.parse_arguments([]).prune_old_versions
    assert VAULT.parse_arguments(["--prune-old-versions"]).prune_old_versions


def _make_play_ctx(tmp_path, target_ver="2.4.0", arch="arm64-v8a", version_codes=None):
    """Creates a minimal Context for GooglePlayScraper fallback tests."""
    app_data = {
        "package": "com.mchutov.Quranify",
        "search_term": "Quranify",
        "force_bundle": True,
    }
    if version_codes is not None:
        app_data["version_codes"] = version_codes
    return CONTEXT.Context(
        scraper=None,
        app_data=app_data,
        target_ver=target_ver,
        arch=arch,
        out_dir=str(tmp_path / "dl"),
        limiter=CONTEXT.RateLimiter(delay=0.0),
    )


def _fake_apkeep_version(version: str, package: str | None = None):
    """Returns a fake run_apkeep stub writing an APK with *version*."""
    def _runner(cmd, tag="apkeep"):
        out_dir = Path(cmd[-1])
        apk_bytes = _make_apk(version, package=package)
        (out_dir / "com.mchutov.Quranify.apk").write_bytes(apk_bytes)
        return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    return _runner


def test_google_play_falls_back_to_gplay_downloader_on_mismatch(
    tmp_path, monkeypatch
):
    """Mismatched apkeep downloads trigger gplay-apk-downloader by versionCode."""
    tier6._AUTH_CACHE_DIRS.clear()
    fake_script = tmp_path / "gplay-apk-downloader" / "gplay-downloader.py"
    fake_script.parent.mkdir(parents=True, exist_ok=True)
    fake_script.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setenv("PLAY_EMAIL", "user@example.com")
    monkeypatch.setenv("PLAY_AAS_TOKEN", "aas_et/test-secret-token")
    monkeypatch.setenv("HF_TOKEN", "hf_super_secret")
    monkeypatch.setenv("BOT_TOKEN", "bot_super_secret")
    monkeypatch.setenv("GPLAY_DOWNLOADER_SCRIPT", str(fake_script))
    monkeypatch.setenv("GPLAY_DOWNLOADER_PYTHON", sys.executable)

    ctx = _make_play_ctx(tmp_path, version_codes={"arm64-v8a": "85"})
    calls = []

    def fake_gplay_cli(cmd, env, tag):
        calls.append((cmd, dict(env)))
        subcmd = cmd[2]
        if subcmd == "auth-account":
            (Path(env["HOME"]) / ".gplay-auth.json").write_text(
                json.dumps({"authToken": "tok", "gsfId": "1"}),
                encoding="utf-8",
            )
            return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if subcmd == "download":
            out_dir = Path(cmd[cmd.index("-o") + 1])
            (out_dir / "com.mchutov.Quranify-85.apk").write_bytes(
                _make_apk("2.4.0")
            )
            return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return None

    monkeypatch.setattr(tier6, "run_apkeep", _fake_apkeep_version("2.4.1"))
    monkeypatch.setattr(tier6, "_run_gplay_cli", fake_gplay_cli)

    with tier6.GooglePlayScraper() as scraper:
        result = scraper.scrape(ctx)

    assert result is not None
    assert APK_MANIFEST.read_version_name(result) == "2.4.0"
    pkg_dir = Path(ctx.out_dir) / ctx.pkg
    assert list(pkg_dir.iterdir()) == [Path(result)]
    assert [c[0][2] for c in calls] == ["auth-account", "download"]
    dl_cmd, dl_env = calls[1]
    assert "-v" in dl_cmd and dl_cmd[dl_cmd.index("-v") + 1] == "85"
    assert dl_cmd[dl_cmd.index("-a") + 1] == "arm64"
    assert "HF_TOKEN" not in dl_env and "BOT_TOKEN" not in dl_env
    assert "PLAY_AAS_TOKEN" not in dl_env


def test_google_play_fallback_packs_splits_and_discards_bad_fallback(
    tmp_path, monkeypatch
):
    """Split fallback downloads pack into .apks; wrong versions are rejected."""
    tier6._AUTH_CACHE_DIRS.clear()
    fake_script = tmp_path / "gplay-downloader.py"
    fake_script.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setenv("PLAY_EMAIL", "user@example.com")
    monkeypatch.setenv("PLAY_AAS_TOKEN", "aas_et/test-secret-token")
    monkeypatch.setenv("GPLAY_DOWNLOADER_SCRIPT", str(fake_script))
    monkeypatch.setenv("GPLAY_DOWNLOADER_PYTHON", sys.executable)

    fallback_version = "2.4.0"

    def fake_gplay_cli(cmd, env, tag):
        if cmd[2] == "auth-account":
            (Path(env["HOME"]) / ".gplay-auth.json").write_text(
                "{}", encoding="utf-8"
            )
            return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        out_dir = Path(cmd[cmd.index("-o") + 1])
        (out_dir / "com.mchutov.Quranify-85.apk").write_bytes(
            _make_apk(fallback_version)
        )
        (
            out_dir / "com.mchutov.Quranify-85-config.armeabi_v7a.apk"
        ).write_bytes(_make_apk(fallback_version))
        return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(tier6, "run_apkeep", _fake_apkeep_version("2.4.1"))
    monkeypatch.setattr(tier6, "_run_gplay_cli", fake_gplay_cli)

    ctx_ok = _make_play_ctx(
        tmp_path / "ok",
        arch="armeabi-v7a",
        version_codes={"armeabi_v7a": "85"},
    )
    with tier6.GooglePlayScraper() as scraper:
        ok_result = scraper.scrape(ctx_ok)
    assert ok_result is not None
    assert ok_result.endswith(".apks")
    assert APK_MANIFEST.read_version_name(ok_result) == "2.4.0"

    fallback_version = "2.4.2"
    ctx_bad = _make_play_ctx(
        tmp_path / "bad",
        arch="armeabi-v7a",
        version_codes={"armeabi-v7a": "85"},
    )
    with tier6.GooglePlayScraper() as scraper:
        bad_result = scraper.scrape(ctx_bad)
    assert bad_result is not None
    assert APK_MANIFEST.read_version_name(bad_result) == "2.4.1"


def test_google_play_fallback_skips_without_vc_or_refreshes_stale_auth(
    tmp_path, monkeypatch
):
    """Skips fallback without versionCode; refreshes expired auth cache once."""
    tier6._AUTH_CACHE_DIRS.clear()
    fake_script = tmp_path / "gplay-downloader.py"
    fake_script.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setenv("PLAY_EMAIL", "user@example.com")
    monkeypatch.setenv("PLAY_AAS_TOKEN", "ya29.aurora-auth-token")
    monkeypatch.delenv("GPLAY_DISPENSER_URL", raising=False)
    monkeypatch.setenv("GPLAY_DOWNLOADER_SCRIPT", str(fake_script))
    monkeypatch.setenv("GPLAY_DOWNLOADER_PYTHON", sys.executable)

    called = []
    monkeypatch.setattr(tier6, "run_apkeep", _fake_apkeep_version("2.4.1"))
    monkeypatch.setattr(
        tier6, "_run_gplay_cli", lambda cmd, env, tag: called.append(cmd)
    )

    with tier6.GooglePlayScraper() as scraper:
        no_vc = scraper.scrape(_make_play_ctx(tmp_path / "novc"))
        auth_no_disp = scraper.scrape(
            _make_play_ctx(tmp_path / "auth", version_codes={"arm64-v8a": "85"})
        )
    assert APK_MANIFEST.read_version_name(no_vc) == "2.4.1"
    assert APK_MANIFEST.read_version_name(auth_no_disp) == "2.4.1"
    assert not called

    monkeypatch.setenv("GPLAY_DISPENSER_URL", "https://dispenser.example/api/auth")
    cache_dir = tier6._get_auth_cache_dir(
        "user@example.com",
        "ya29.aurora-auth-token",
        "https://dispenser.example/api/auth",
    )
    (Path(cache_dir) / ".gplay-auth.json").write_text("{}", encoding="utf-8")

    attempts = {"download": 0}

    def retry_gplay_cli(cmd, env, tag):
        called.append(cmd[2])
        if cmd[2] == "auth":
            (Path(env["HOME"]) / ".gplay-auth.json").write_text(
                "{}", encoding="utf-8"
            )
            return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        attempts["download"] += 1
        if attempts["download"] == 1:
            return None
        out_dir = Path(cmd[cmd.index("-o") + 1])
        (out_dir / "com.mchutov.Quranify-85.apk").write_bytes(
            _make_apk("2.4.0", package="com.mchutov.Quranify")
        )
        return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(tier6, "_run_gplay_cli", retry_gplay_cli)
    with tier6.GooglePlayScraper() as scraper:
        refreshed = scraper.scrape(
            _make_play_ctx(tmp_path / "retry", version_codes={"arm64-v8a": "85"})
        )
    assert APK_MANIFEST.read_version_name(refreshed) == "2.4.0"
    assert called == ["download", "auth", "download"]


def test_vault_download_play_succeeds_via_version_code_fallback(
    tmp_path, monkeypatch
):
    """vault_sync._download_play verifies and accepts matched versionCode rescue."""
    tier6._AUTH_CACHE_DIRS.clear()
    fake_script = tmp_path / "gplay-downloader.py"
    fake_script.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setenv("PLAY_EMAIL", "user@example.com")
    monkeypatch.setenv("PLAY_AAS_TOKEN", "aas_et/test-secret-token")
    monkeypatch.setenv("GPLAY_DOWNLOADER_SCRIPT", str(fake_script))
    monkeypatch.setenv("GPLAY_DOWNLOADER_PYTHON", sys.executable)

    monkeypatch.setattr(tier6, "run_apkeep", lambda *_a, **_kw: None)

    def fake_gplay_cli(cmd, env, tag):
        if cmd[2] == "auth-account":
            (Path(env["HOME"]) / ".gplay-auth.json").write_text(
                "{}", encoding="utf-8"
            )
            return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        out_dir = Path(cmd[cmd.index("-o") + 1])
        (out_dir / "com.mchutov.Quranify-85.apk").write_bytes(
            _make_apk("2.4.0", package="com.mchutov.Quranify")
        )
        return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(tier6, "_run_gplay_cli", fake_gplay_cli)

    plan = VAULT.ArtifactPlan(
        repo="owner/vault",
        package="com.mchutov.Quranify",
        version_raw="2.4.0",
        version_name="2.4.0",
        filename_stem="com.mchutov.Quranify_2.4.0",
        app_key="quranify",
        ecosystem="hxreborn",
        app_data={
            "package": "com.mchutov.Quranify",
            "version_codes": {"arm64-v8a": "85"},
        },
    )
    outcome = VAULT._download_play(
        plan, str(tmp_path / "work"), VAULT.RateLimiter(0.0), "arm64-v8a"
    )
    assert outcome.path is not None
    assert outcome.source == "google_play"
    assert outcome.actual_version == "2.4.0"


def test_vault_download_play_reports_detailed_non_transient_reasons(
    tmp_path, monkeypatch
):
    """Play 404/400/mismatch reasons propagate clearly without spurious retries."""
    tier6._AUTH_CACHE_DIRS.clear()
    fake_script = tmp_path / "gplay-downloader.py"
    fake_script.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setenv("PLAY_EMAIL", "user@example.com")
    monkeypatch.setenv("PLAY_AAS_TOKEN", "aas_et/test-secret-token")
    monkeypatch.setenv("GPLAY_DOWNLOADER_SCRIPT", str(fake_script))
    monkeypatch.setenv("GPLAY_DOWNLOADER_PYTHON", sys.executable)

    plan_404 = VAULT.ArtifactPlan(
        repo="owner/vault",
        package="com.community.oneroom",
        version_raw="4.0.03.1022.03",
        version_name="4.0.03.1022.03",
        filename_stem="com.community.oneroom_4.0.03.1022.03",
        app_key="moviebox",
        ecosystem="hxreborn",
        app_data={
            "package": "com.community.oneroom",
            "version_codes": {"arm64-v8a": "50020133"},
        },
    )

    def fake_run_cli_text(error_text):
        def _runner(cmd, env, tag):
            if cmd[2] == "auth-account":
                (Path(env["HOME"]) / ".gplay-auth.json").write_text(
                    "{}", encoding="utf-8"
                )
                return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            tier6._LAST_CLI_DIAGNOSTIC["text"] = error_text
            tier6._LAST_CLI_DIAGNOSTIC["status"] = "exit:1"
            return None

        return _runner

    monkeypatch.setattr(tier6, "run_apkeep", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        tier6,
        "_run_gplay_cli",
        fake_run_cli_text(
            "Failed to get app details: 404\n"
            "The app might not be available in your region or device profile."
        ),
    )
    out_404 = VAULT._download_play(
        plan_404, str(tmp_path / "w404"), VAULT.RateLimiter(0.0), "arm64-v8a"
    )
    assert out_404.path is None
    assert out_404.transient is False
    assert "HTTP 404" in out_404.reason

    plan_400 = VAULT.ArtifactPlan(
        repo="owner/vault",
        package="com.allformatplayer.streamvideoplayer",
        version_raw="1.4",
        version_name="1.4",
        filename_stem="com.allformatplayer.streamvideoplayer_1.4",
        app_key="all-video-player-app",
        ecosystem="hxreborn",
        app_data={
            "package": "com.allformatplayer.streamvideoplayer",
            "version_codes": {"arm64-v8a": "14"},
        },
    )
    monkeypatch.setattr(
        tier6,
        "_run_gplay_cli",
        fake_run_cli_text(
            "Failed to acquire app: 400\n"
            "No download URL available.\n"
            "The app might require purchase or not be available for this device."
        ),
    )
    out_400 = VAULT._download_play(
        plan_400, str(tmp_path / "w400"), VAULT.RateLimiter(0.0), "arm64-v8a"
    )
    assert out_400.path is None
    assert out_400.transient is False
    assert "HTTP 400" in out_400.reason and "versionCode 14" in out_400.reason

    plan_mm = VAULT.ArtifactPlan(
        repo="owner/vault",
        package="app.privacynotes",
        version_raw="0.654.2",
        version_name="0.654.2",
        filename_stem="app.privacynotes_0.654.2",
        app_key="privacy-notes",
        ecosystem="hxreborn",
        app_data={
            "package": "app.privacynotes",
            "version_codes": {"arm64-v8a": "654002"},
        },
    )
    monkeypatch.setattr(
        tier6,
        "run_apkeep",
        _fake_apkeep_version("0.864.3", package="app.privacynotes"),
    )
    monkeypatch.setattr(
        tier6,
        "_run_gplay_cli",
        fake_run_cli_text(
            "No download URL available.\n"
            "The app might require purchase or not be available for this device."
        ),
    )
    out_mm = VAULT._download_play(
        plan_mm, str(tmp_path / "wmm"), VAULT.RateLimiter(0.0), "arm64-v8a"
    )
    assert out_mm.path is None
    assert out_mm.transient is False
    assert "0.864.3" in out_mm.reason and "654002" in out_mm.reason


def test_print_summary_lists_failed_reasons(capsys):
    """_print_summary appends failed app names and failure reasons."""
    VAULT._print_summary(
        {
            "counts": {"planned": 2, "attempted": 1, "failed": 1},
            "results": [
                {
                    "ecosystem": "hxreborn",
                    "app": "moviebox",
                    "package": "com.community.oneroom",
                    "version": "4.0.03.1022.03",
                    "status": "failed",
                    "reason": "app not found on Google Play (HTTP 404)",
                }
            ],
        }
    )
    out = capsys.readouterr().out
    assert "Failed artifacts (1):" in out
    assert "hxreborn/moviebox (com.community.oneroom 4.0.03.1022.03)" in out
    assert "HTTP 404" in out


def test_hf_config_env_overrides_across_tier0_and_sync(monkeypatch, tmp_path):
    """Centralized HF source-vault config honors env overrides without hardcoding."""
    artifact = _load_module("builder_artifact_sync", ".github/scripts/artifact_sync.py")
    auto_cfg = _load_module("builder_auto_update_config", ".github/scripts/auto_update_config.py")

    monkeypatch.delenv("HF_SOURCE_DATASET_ID", raising=False)
    monkeypatch.setenv("HF_SOURCE_USER", "forkuser")
    monkeypatch.setenv("HF_SOURCE_ARCHIVE_ID", "ForkVault")

    assert hf_config.default_hf_dataset() == "forkuser/ForkVault"
    assert artifact.resolve_hf_dataset() == "forkuser/ForkVault"
    assert VAULT._resolve_repo({"archive_id": "ZeNiX"}, "") == "forkuser/ZeNiX"
    def make_ctx(app_data):
        return CONTEXT.Context(
            scraper=None,
            app_data=app_data,
            target_ver="1.0",
            arch="arm64-v8a",
            out_dir=str(tmp_path),
            limiter=CONTEXT.RateLimiter(0.0),
        )

    ctx = make_ctx({"package": "com.example.app", "archive_id": "ZeNiX"})
    assert tier0.HuggingfaceScraper._resolve_repo(ctx) == "forkuser/ZeNiX"
    built_entry = auto_cfg._build_new_app_config(
        {"package": "com.example.app", "name": "Example", "patches": {}}
    )
    assert built_entry["archive_id"] == "ForkVault"

    monkeypatch.setenv("HF_SOURCE_DATASET_ID", "customorg/CustomDataset")
    assert hf_config.default_hf_user() == "customorg"
    assert hf_config.default_hf_archive_id() == "CustomDataset"
    assert hf_config.default_hf_dataset() == "customorg/CustomDataset"
    assert artifact.resolve_hf_dataset() == "customorg/CustomDataset"
    assert "or customorg/CustomDataset)." in artifact.build_parser().format_help()
    assert not hasattr(artifact, "DEFAULT_HF_DATASET")
    assert VAULT._resolve_repo({"archive_id": "ZeNiX"}, "") == "customorg/CustomDataset"
    assert tier0.HuggingfaceScraper._resolve_repo(ctx) == "customorg/CustomDataset"

    # Per-app hf_repo pin takes precedence over env HF_SOURCE_DATASET_ID,
    # whereas an explicit CLI override still wins.
    pinned = {"package": "com.example.pinned", "hf_repo": "pinned/custom"}
    assert (
        tier0.HuggingfaceScraper._resolve_repo(make_ctx(pinned))
        == "pinned/custom"
    )
    assert VAULT._resolve_repo(pinned, "") == "pinned/custom"
    assert VAULT._resolve_repo(pinned, "cli/override") == "cli/override"

    # Opt-out apps (neither hf_repo nor archive_id) stay disabled even when
    # HF_SOURCE_DATASET_ID is set.
    optout = {"package": "com.example.optout"}
    assert tier0.HuggingfaceScraper._resolve_repo(make_ctx(optout)) is None
    with pytest.raises(VAULT.ConfigError, match="missing archive_id/hf_repo"):
        VAULT._resolve_repo(optout, "")

    # End-to-end vault_sync.run keeps hf_repo when HF_SOURCE_DATASET_ID is set.
    eco_root = tmp_path / "vault_repo"
    _write_ecosystem(
        eco_root,
        "eco",
        {"pinned": True},
        {
            "pinned": {
                "package": "com.example.pinned",
                "stable": ["1.0.0"],
                "beta": [],
                "hf_repo": "pinned/custom",
            }
        },
    )
    out_dir = tmp_path / "vault_out"
    assert (
        VAULT.run(
            VAULT.parse_arguments([
                "--ecosystems",
                "eco",
                "--dry-run",
                "--repo-root",
                str(eco_root),
                "--output-dir",
                str(out_dir),
            ])
        )
        == 0
    )
    dry_summary = json.loads(
        (out_dir / "vault-sync-summary.json").read_text(encoding="utf-8")
    )
    assert dry_summary["results"][0]["repo"] == "pinned/custom"

    # Malformed HF_SOURCE_DATASET_ID must never cause default_* inconsistencies
    # or bypass dataset validation in Tier 0 / vault_sync / artifact_sync.
    for bad_repo in ("noslash", "/repo", "owner/", "a/b/c"):
        monkeypatch.setenv("HF_SOURCE_DATASET_ID", bad_repo)
        expected_fallback = (
            f"{hf_config.default_hf_user()}/{hf_config.default_hf_archive_id()}"
        )
        assert expected_fallback == "forkuser/ForkVault"
        assert hf_config.default_hf_dataset() == expected_fallback
        assert tier0.HuggingfaceScraper._resolve_repo(ctx) is None
        with pytest.raises(VAULT.ConfigError, match="invalid HuggingFace dataset"):
            VAULT._resolve_repo({"archive_id": "ZeNiX"}, "")
        with pytest.raises(artifact.ConfigError, match="Invalid HuggingFace dataset"):
            artifact.resolve_hf_dataset()

    bad_ctx = make_ctx({"package": "com.example.bad", "hf_repo": "a/b/c"})
    assert tier0.HuggingfaceScraper._resolve_repo(bad_ctx) is None


def test_tier0_extension_probe_misses_are_quiet(monkeypatch, tmp_path, capsys):
    """Vault extension search must not warn per expected 404 miss.

    Most vault files are bundle containers (e.g. .apks, last in the
    probe order), so every such app used to print three misleading
    "probe returned HTTP 404" warnings before downloading fine.
    """
    common = importlib.import_module("scrapers._common")
    monkeypatch.setattr(common, "download_file_stream", lambda *_a, **_k: True)

    class _ApksOnlyScraper:
        def head(self, url, timeout=10, allow_redirects=True):
            """Reports 200 only for the .apks vault candidate."""
            status = 200 if url.endswith(".apks") else 404
            return SimpleNamespace(status_code=status)

    class _MissingScraper:
        def head(self, url, timeout=10, allow_redirects=True):
            """Reports 404 for every vault candidate."""
            return SimpleNamespace(status_code=404)

    def make_ctx(scraper):
        return CONTEXT.Context(
            scraper=scraper,
            app_data={
                "package": "com.example.app",
                "hf_repo": "chihafuyu/ZeNiX",
            },
            target_ver="1.0",
            arch="arm64-v8a",
            out_dir=str(tmp_path),
            limiter=CONTEXT.RateLimiter(0.0),
        )

    ctx = make_ctx(_ApksOnlyScraper())
    assert tier0.HuggingfaceScraper().scrape(ctx) == ctx.get_out_path(".apks")
    out = capsys.readouterr().out
    assert "probe returned HTTP 404" not in out
    assert "Downloading from HuggingFace Vault" in out

    # A genuine all-extension miss still reports once, at tier level.
    missing_ctx = make_ctx(_MissingScraper())
    assert tier0.HuggingfaceScraper().scrape(missing_ctx) is None
    out = capsys.readouterr().out
    assert "probe returned HTTP 404" not in out
    assert "Not found in 'chihafuyu/ZeNiX'." in out


def test_vault_download_apkmirror_rejects_wrong_package_and_missing_pkg(
    tmp_path, monkeypatch
):
    """Same-version unrelated APKs or unverified manifests are rejected."""
    tier1 = importlib.import_module("scrapers.tier1_apkmirror")

    def _fake_scraper(apk_bytes):
        class _FakeApkmirror:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def scrape(self, ctx):
                """Writes the stub APK artifact and records a source URL."""
                path = Path(ctx.out_dir) / "dl.apk"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(apk_bytes)
                ctx.source_url = "https://www.apkmirror.com/apk/wrong/"
                return str(path)

        return _FakeApkmirror

    plan = VAULT.ArtifactPlan(
        repo="owner/vault",
        package="com.playz.tv",
        version_raw="2.3.1",
        version_name="2.3.1",
        filename_stem="com.playz.tv_2.3.1",
        app_key="playz-tv",
        ecosystem="ginDoki19",
        app_data={"package": "com.playz.tv", "search_term": "PlayZ TV"},
    )

    monkeypatch.setattr(
        tier1,
        "ApkmirrorScraper",
        _fake_scraper(_make_apk("2.3.1", package="hede.sparkle.tv")),
    )
    out_wrong = VAULT._download_apkmirror(
        plan, str(tmp_path / "wrong"), VAULT.RateLimiter(0.0), "arm64-v8a"
    )
    assert out_wrong.path is None
    assert out_wrong.transient is False
    assert "package mismatch" in out_wrong.reason
    assert not (tmp_path / "wrong" / "dl.apk").exists()

    monkeypatch.setattr(
        tier1, "ApkmirrorScraper", _fake_scraper(_make_apk("2.3.1"))
    )
    out_missing = VAULT._download_apkmirror(
        plan, str(tmp_path / "missing"), VAULT.RateLimiter(0.0), "arm64-v8a"
    )
    assert out_missing.path is None
    assert "package name could not be verified" in out_missing.reason
    assert not (tmp_path / "missing" / "dl.apk").exists()

    monkeypatch.setattr(
        tier1,
        "ApkmirrorScraper",
        _fake_scraper(_make_apk("2.3.1", package="com.playz.tv")),
    )
    out_ok = VAULT._download_apkmirror(
        plan, str(tmp_path / "ok"), VAULT.RateLimiter(0.0), "arm64-v8a"
    )
    assert out_ok.path is not None
    assert out_ok.actual_version == "2.3.1"


def test_vault_download_play_rejects_wrong_package(tmp_path, monkeypatch):
    """Google Play validation rejects APKs whose manifest package mismatches."""
    monkeypatch.setenv("PLAY_EMAIL", "user@example.com")
    monkeypatch.setenv("PLAY_AAS_TOKEN", "aas_et/test-secret-token")

    class _FakePlay:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def scrape(self, ctx):
            """Writes a stub APK with a mismatched package name."""
            path = Path(ctx.out_dir) / "play.apk"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(_make_apk("2.4.0", package="com.wrong.pkg"))
            return str(path)

    monkeypatch.setattr(tier6, "GooglePlayScraper", _FakePlay)
    plan = VAULT.ArtifactPlan(
        repo="owner/vault",
        package="com.mchutov.Quranify",
        version_raw="2.4.0",
        version_name="2.4.0",
        filename_stem="com.mchutov.Quranify_2.4.0",
        app_key="quranify",
        ecosystem="hxreborn",
        app_data={"package": "com.mchutov.Quranify"},
    )
    out = VAULT._download_play(
        plan, str(tmp_path / "play_wrong"), VAULT.RateLimiter(0.0), "arm64-v8a"
    )
    assert out.path is None
    assert "package mismatch" in out.reason
    assert not (tmp_path / "play_wrong" / "play.apk").exists()


def test_gindoki19_toml_keeps_adguard_enabled_and_disables_iptv_sideloads():
    """AdGuard stays enabled for APKMirror while unhosted TV apps stay off."""
    toml_lib = importlib.import_module("tomllib")
    apps = toml_lib.loads(
        (REPO_ROOT / "config" / "apps-ginDoki19.toml").read_text(
            encoding="utf-8"
        )
    )["apps"]
    assert apps["adguard"] is True
    for key in (
        "crexify-tv",
        "cricfy-tv",
        "cricz-tv",
        "playfy-tv",
        "playz-tv",
        "sk-tech-tv",
    ):
        assert apps[key] is False

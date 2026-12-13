"""Unit tests for the builder's pure parsing and matching helpers."""

from __future__ import annotations

# Test modules legitimately exercise private helpers; the production code
# keeps the protected-access check enabled.
# pylint: disable=protected-access

import importlib.util
import io
import json
import re
import struct
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

from bs4 import BeautifulSoup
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


MAIN = _load_module("builder_main", "main.py")
CORE_UTILS = _load_module("builder_core_utils", "core/utils.py")
TIER1 = _load_module("scrapers.tier1_apkmirror", "scrapers/tier1_apkmirror.py")
TIER3 = _load_module("scrapers.tier3_archive", "scrapers/tier3_archive.py")
AUTO_CONFIG = _load_module(
    "builder_auto_update_config", ".github/scripts/auto_update_config.py"
)
CONVERT_TO_TEXT = _load_module(
    "builder_convert_to_text", ".github/scripts/convert_to_text.py"
)


class _FakeArgs:
    """Minimal args stand-in for resolver tests."""

    def __init__(self, selection):
        self.version_selection = selection


def test_parse_version_key_normalizes_v_prefix():
    """Versions differing only by a leading v/V must compare equal."""
    parse = AUTO_CONFIG._parse_version_key
    assert parse("1.2.3") == parse("v1.2.3")
    assert parse("1.2.3") == parse("V1.2.3")
    assert parse("12.41.0-prod.01") == parse("v12.41.0-prod.01")


def test_parse_version_key_orders_stable_above_pre_release():
    """Stable releases sort above pre-release tags sharing the same base."""
    parse = AUTO_CONFIG._parse_version_key
    assert parse("12.41.0-prod.01") > parse("12.40.0-alpha.01")
    assert parse("2.0.0") > parse("2.0.0-beta.1")
    assert parse("2.0.0-beta.2") > parse("2.0.0-beta.1")


def test_get_target_sort_key_prefers_higher_version():
    """Newer versions with higher version codes sort above older ones."""
    old = {"version": "12.40.0", "versionCodes": {"arm64-v8a": "312400001"}}
    new = {"version": "12.41.0", "versionCodes": {"arm64-v8a": "312401001"}}
    key_fn = AUTO_CONFIG._get_target_sort_key
    assert key_fn(new) > key_fn(old)


def test_get_target_sort_key_tolerates_non_decimal_codes():
    """Non-decimal version codes are ignored during sort-key building."""
    target = {"version": "1.0", "versionCodes": {"arm64-v8a": "²"}}
    assert AUTO_CONFIG._get_target_sort_key(target)[1] == -1


def test_normalize_vcodes_list_uses_highest_digit():
    """A list of version codes collapses to its highest numeric value."""
    assert AUTO_CONFIG._normalize_vcodes(["312401001", 31100, None]) == {
        "universal": "312401001"
    }


def test_normalize_vcodes_list_without_digits_returns_empty():
    """Lists without numeric codes produce no garbage universal entry."""
    assert AUTO_CONFIG._normalize_vcodes(["latest", None]) == {}


def test_normalize_vcodes_dict_normalizes_keys():
    """Mixed-separator version code keys map to canonical arch names."""
    assert AUTO_CONFIG._normalize_vcodes(
        {"ARM64_V8A": "1", "X86-64": "2"}
    ) == {"arm64-v8a": "1", "x86_64": "2"}


def test_normalize_vcodes_ignores_non_decimal_digits():
    """Unicode digit lookalikes are skipped instead of crashing int()."""
    assert AUTO_CONFIG._normalize_vcodes(["312401001", "²"]) == {
        "universal": "312401001"
    }


def test_repo_raw_url_expands_repository_hosts():
    """Repository URLs expand to raw file URLs for each forge layout."""
    expand = AUTO_CONFIG._repo_raw_url
    assert expand("owner/repo", "main", "patches-list.json") == (
        "https://raw.githubusercontent.com/owner/repo/main/patches-list.json"
    )
    assert expand("https://github.com/owner/repo", "dev", "list.json") == (
        "https://raw.githubusercontent.com/owner/repo/dev/list.json"
    )
    assert expand(
        "https://git.kvkdns.org/kveld9/kveld-morphe-patches",
        "main",
        "patches-list.json",
    ) == (
        "https://git.kvkdns.org/kveld9/kveld-morphe-patches/"
        "raw/branch/main/patches-list.json"
    )
    assert expand(
        "https://gitlab.com/owner/repo", "main", "patches-list.json"
    ) == "https://gitlab.com/owner/repo/-/raw/main/patches-list.json"


def test_repo_raw_url_keeps_explicit_raw_urls():
    """Full raw URLs and .git repository suffixes stay valid."""
    raw = "https://example.com/owner/repo/raw/branch/main/patches-list.json"
    assert AUTO_CONFIG._repo_raw_url(raw, "main", "patches-list.json") == raw
    assert AUTO_CONFIG._repo_raw_url(
        "https://git.kvkdns.org/kveld9/repo.git",
        "main",
        "patches-list.json",
    ) == "https://git.kvkdns.org/kveld9/repo/raw/branch/main/patches-list.json"


def test_parse_fallback_urls_expands_repo_bases():
    """Mirror entries accept repo bases while invalid entries are dropped."""
    parsed = AUTO_CONFIG._parse_fallback_urls({
        "fallback_urls": [
            " https://git.kvkdns.org/kveld9/kveld-morphe-patches ",
            "https://example.com/owner/repo/raw/branch/main/patches-list.json",
            "ftp://bad",
            "",
            5,
        ]
    })
    assert parsed == [
        "https://git.kvkdns.org/kveld9/kveld-morphe-patches/"
        "raw/branch/main/patches-list.json",
        "https://example.com/owner/repo/raw/branch/main/patches-list.json",
    ]
    assert AUTO_CONFIG._parse_fallback_urls(
        {"fallback_urls": "https://git.kvkdns.org/owner/repo"}
    ) == [
        "https://git.kvkdns.org/owner/repo/raw/branch/main/patches-list.json"
    ]
    assert AUTO_CONFIG._parse_fallback_urls({}) == []


def test_process_ecosystem_falls_back_to_mirror(monkeypatch, tmp_path):
    """A failed GitHub raw fetch retries the declared mirror."""
    config_path = tmp_path / "kveld9.json"
    config_path.write_text("{}", encoding="utf-8")
    primary = (
        "https://raw.githubusercontent.com/kveld9/"
        "kveld-morphe-patches/main/patches-list.json"
    )
    fallback = (
        "https://git.kvkdns.org/kveld9/"
        "kveld-morphe-patches/raw/branch/main/patches-list.json"
    )
    calls = []

    def fake_fetch(url, **_kwargs):
        calls.append(url)
        if url == primary:
            return None
        return {"patches": []}

    monkeypatch.setattr(AUTO_CONFIG, "fetch_patches_list", fake_fetch)
    info = {
        "url": primary,
        "fallback_urls": [fallback],
        "release_patches": False,
    }
    assert AUTO_CONFIG._process_ecosystem(str(config_path), info) == (
        {"patches": []},
        None,
    )
    assert calls == [primary, fallback]


def test_process_ecosystem_keeps_primary_when_it_works(monkeypatch, tmp_path):
    """A healthy primary source must not trigger a fallback request."""
    config_path = tmp_path / "kveld9.json"
    config_path.write_text("{}", encoding="utf-8")
    calls = []

    def fake_fetch(url, **_kwargs):
        calls.append(url)
        return {"patches": []}

    monkeypatch.setattr(AUTO_CONFIG, "fetch_patches_list", fake_fetch)
    info = {
        "url": "https://raw.githubusercontent.com/owner/repo/main/patches-list.json",
        "fallback_urls": [
            "https://git.kvkdns.org/owner/repo/raw/branch/main/patches-list.json"
        ],
        "release_patches": False,
    }
    assert AUTO_CONFIG._process_ecosystem(str(config_path), info) is not None
    assert len(calls) == 1


def test_process_ecosystem_falls_back_on_invalid_payload(monkeypatch, tmp_path):
    """A JSON error object from GitHub must not block the mirror retry."""
    config_path = tmp_path / "kveld9.json"
    config_path.write_text("{}", encoding="utf-8")
    calls = []

    def fake_fetch(url, **_kwargs):
        calls.append(url)
        if len(calls) == 1:
            return {"message": "Not Found"}
        return {"patches": [{"name": "Example"}]}

    monkeypatch.setattr(AUTO_CONFIG, "fetch_patches_list", fake_fetch)
    info = {
        "url": "https://raw.githubusercontent.com/owner/repo/main/patches-list.json",
        "fallback_urls": [
            "https://git.kvkdns.org/owner/repo/raw/branch/main/patches-list.json"
        ],
        "release_patches": False,
    }
    result = AUTO_CONFIG._process_ecosystem(str(config_path), info)
    assert result == ({"patches": [{"name": "Example"}]}, None)
    assert len(calls) == 2


def test_load_ecosystems_reads_fallbacks_from_repo_map():
    """repo_map.json primaries and mirrors are expanded for the updater."""
    ecosystems = AUTO_CONFIG.load_ecosystems()
    by_name = {Path(path).stem: info for path, info in ecosystems.items()}
    assert by_name["kveld9"]["url"] == (
        "https://codeberg.org/kveld9/kveld-morphe-patches/"
        "raw/branch/main/patches-list.json"
    )
    assert by_name["kveld9"]["fallback_urls"] == [
        "https://git.kvkdns.org/kveld9/kveld-morphe-patches/"
        "raw/branch/main/patches-list.json"
    ]
    assert by_name["kveld9-extra"]["url"] == (
        "https://codeberg.org/kveld9/kveld-extra-morphe-patches/"
        "raw/branch/main/patches-list.json"
    )
    assert by_name["kveld9-extra"]["fallback_urls"] == [
        "https://git.kvkdns.org/kveld9/kveld-extra-morphe-patches/"
        "raw/branch/main/patches-list.json"
    ]
    for removed in ("hoo-dles", "Riky", "venusisjaded"):
        assert removed not in by_name

    wf_root = REPO_ROOT / ".github" / "workflows"
    assert (
        'repo_url: "https://codeberg.org/kveld9/kveld-morphe-patches"'
        in (wf_root / "kveld9-patcher.yml").read_text(encoding="utf-8")
    )
    assert (
        'repo_url: "https://codeberg.org/kveld9/kveld-extra-morphe-patches"'
        in (wf_root / "kveld9-extra-patcher.yml").read_text(encoding="utf-8")
    )


def test_load_ecosystems_without_repo_map_has_no_hidden_fallback(monkeypatch):
    """A missing repo_map must not resurrect the old hardcoded sources."""
    monkeypatch.setattr(AUTO_CONFIG, "_find_repo_map", lambda *_args: None)
    assert AUTO_CONFIG.load_ecosystems() == {}


def test_main_aborts_without_ecosystems(monkeypatch):
    """The updater must fail visibly instead of silently doing nothing."""
    monkeypatch.setattr(AUTO_CONFIG, "load_ecosystems", lambda: {})
    with pytest.raises(SystemExit) as exc_info:
        AUTO_CONFIG.main()
    assert exc_info.value.code == 1


def test_main_continues_when_one_ecosystem_update_crashes(monkeypatch):
    """Later ecosystems still process, but the run exits nonzero at the end."""
    calls = []

    def fake_update(config_path, *_args, **_kwargs):
        calls.append(config_path)
        if "broken" in config_path:
            raise RuntimeError("boom")
        return False, [], {}

    monkeypatch.setattr(
        AUTO_CONFIG,
        "load_ecosystems",
        lambda: {
            "/tmp/broken.json": {"url": "https://example/x.json"},
            "/tmp/healthy.json": {"url": "https://example/y.json"},
        },
    )
    monkeypatch.setattr(
        AUTO_CONFIG, "_process_ecosystem", lambda *_a: ({"patches": []}, None)
    )
    monkeypatch.setattr(AUTO_CONFIG, "update_config", fake_update)
    monkeypatch.setattr(
        AUTO_CONFIG, "_sync_workflow_and_toml", lambda *_a, **_k: False
    )
    with pytest.raises(SystemExit) as exc_info:
        AUTO_CONFIG.main()
    assert exc_info.value.code == 1
    assert calls == ["/tmp/broken.json", "/tmp/healthy.json"]


def test_termux_keystore_defaults_do_not_clobber_env():
    """Termux defaults must not overwrite exported alias/signer/path."""
    script = (REPO_ROOT / "termux-patch.sh").read_text(encoding="utf-8")
    assert 'KEYSTORE_ALIAS="Morphe"' not in script
    assert 'KEYSTORE_SIGNER="Morphe"' not in script
    assert 'KEYSTORE_ALIAS="${KEYSTORE_ALIAS:-}"' in script
    # Missing optional keystore.txt fields must not abort the script.
    assert "cut -d= -f2- || true" in script


def test_gitignore_covers_generated_secret_artifacts():
    """Keystore/session artifacts from documented helpers stay uncommitted."""
    patterns = {
        line.strip()
        for line in (REPO_ROOT / ".gitignore").read_text(
            encoding="utf-8"
        ).splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert {
        "custom_keystore.keystore",
        "custom_keystore_base64.txt",
        "custom.keystore",
        "keystore.txt",
        "*.session",
        "patches.mpp",
        "morphe.jar",
    } <= patterns


def test_all_patcher_workflows_pass_hf_source_dataset_id():
    """Every patcher must forward the source-vault override to core-engine."""
    patchers = sorted((REPO_ROOT / ".github/workflows").glob("*-patcher.yml"))
    assert patchers
    for workflow in patchers:
        text = workflow.read_text(encoding="utf-8")
        assert (
            "HF_SOURCE_DATASET_ID: ${{ secrets.HF_SOURCE_DATASET_ID }}" in text
        ), f"{workflow.name} does not pass HF_SOURCE_DATASET_ID"


def test_custom_patch_filenames_are_lowercase():
    """Custom bundle names are always lowercase (workflows and files)."""
    patchers = sorted((REPO_ROOT / ".github/workflows").glob("*-patcher.yml"))
    assert patchers
    for workflow in patchers:
        text = workflow.read_text(encoding="utf-8")
        for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]*\.mpp", text):
            assert token == token.lower(), f"{workflow.name}: {token}"
    for bundle in (REPO_ROOT / "Custom-Patches").iterdir():
        assert bundle.name == bundle.name.lower(), bundle.name


def test_update_app_version_syncs_codes_one_to_one():
    """Upstream code sets replace local ones, dropping removed arches."""
    app = {
        "stable": ["454.0.0.54.77"],
        "version_codes": {
            "arm64-v8a": "386014758",
            "armeabi-v7a": "386014757",
            "x86": "386014759",
            "x86_64": "386014760",
        },
    }
    pkg = {"latest_target": {
        "version": "456.0.0.53.78",
        "versionCodes": {
            "ARM64_V8A": 386214574,
            "ARMEABI_V7A": 386214562,
            "X86": 386214575,
        },
    }}
    assert AUTO_CONFIG._update_app_version("instagram", app, pkg) is True
    assert app["stable"] == ["456.0.0.53.78"]
    assert app["version_codes"] == {
        "arm64-v8a": "386214574",
        "armeabi-v7a": "386214562",
        "x86": "386214575",
    }


def test_update_app_version_keeps_codes_when_upstream_silent():
    """Upstream without a versionCodes field leaves local codes untouched."""
    app = {"stable": ["1.0.0"], "version_codes": {"arm64-v8a": "100"}}
    pkg = {"latest_target": {"version": "1.1.0"}}
    assert AUTO_CONFIG._update_app_version("app", app, pkg) is True
    assert app["version_codes"] == {"arm64-v8a": "100"}


def test_update_app_version_clears_codes_on_explicit_null():
    """An upstream null versionCodes clears stale local codes."""
    app = {"stable": ["1.0.0"], "version_codes": {"arm64-v8a": "100"}}
    pkg = {"latest_target": {"version": "1.1.0", "versionCodes": None}}
    assert AUTO_CONFIG._update_app_version("app", app, pkg) is True
    assert "version_codes" not in app


def test_update_app_version_preserves_flagged_codes():
    """preserve_version_codes keeps local codes regardless of upstream."""
    app = {
        "stable": ["1.0.0"],
        "preserve_version_codes": True,
        "version_codes": {"arm64-v8a": "100"},
    }
    pkg = {"latest_target": {
        "version": "1.1.0",
        "versionCodes": {"ARM64_V8A": "200"},
    }}
    assert AUTO_CONFIG._update_app_version("app", app, pkg) is True
    assert app["version_codes"] == {"arm64-v8a": "100"}


def test_update_app_version_skips_downgrade_by_default():
    """A stale local stable blocks the whole update, beta included."""
    app = {
        "stable": ["3.1.1"],
        "beta": ["3.0.0"],
        "version_codes": {"arm64-v8a": "1143"},
    }
    pkg = {
        "latest_target": {
            "version": "3.1.0",
            "versionCodes": {"ARM64_V8A": 1053},
        },
        "latest_experimental": {"version": "3.2.0-beta.1"},
    }
    assert AUTO_CONFIG._update_app_version("3way", app, pkg) is False
    assert app["stable"] == ["3.1.1"]
    assert app["beta"] == ["3.0.0"]
    assert app["version_codes"] == {"arm64-v8a": "1143"}


def test_update_app_version_follows_downgrade_when_allowed():
    """allow_downgrade follows a deliberate upstream rollback."""
    app = {
        "stable": ["3.1.1"],
        "beta": ["3.0.0"],
        "allow_downgrade": True,
        "version_codes": {"arm64-v8a": "1143"},
    }
    pkg = {
        "latest_target": {
            "version": "3.1.0",
            "versionCodes": {"ARM64_V8A": 1053},
        },
        "latest_experimental": {"version": "3.2.0-beta.1"},
    }
    assert AUTO_CONFIG._update_app_version("3way", app, pkg) is True
    assert app["stable"] == ["3.1.0"]
    assert app["beta"] == ["3.2.0-beta.1"]
    assert app["version_codes"] == {"arm64-v8a": "1053"}
    assert app["allow_downgrade"] is True


def test_update_app_version_syncs_universal_from_list():
    """List-style upstream codes collapse to the universal key 1:1."""
    app = {"stable": ["1.0.0"], "version_codes": {"arm64-v8a": "100"}}
    pkg = {"latest_target": {
        "version": "1.1.0",
        "versionCodes": ["300", "200"],
    }}
    assert AUTO_CONFIG._update_app_version("app", app, pkg) is True
    assert app["version_codes"] == {"universal": "300"}


def test_collect_patch_options_picks_boolean_false_defaults():
    """Only options whose default is literally false are recorded."""
    patch = {
        "options": [
            {"key": "hideShortsWidget", "default": False},
            {"key": "enabledOpt", "default": True},
            {"key": "strOpt", "default": "in-app"},
            {"key": "nullOpt", "default": None},
            {"key": "", "default": False},
            {"default": False},
            "junk",
        ]
    }
    assert AUTO_CONFIG._collect_patch_options(patch) == {"hideShortsWidget": False}


def test_extract_pkg_data_flags_experimental_and_options():
    """Experimental targets and false option defaults surface per package."""
    data = {"patches": [{
        "name": "Hide Shorts components",
        "default": True,
        "compatiblePackages": [{
            "packageName": "com.google.android.youtube",
            "targets": [
                {"version": "21.45.82", "isExperimental": True},
                {"version": "21.30.216", "isExperimental": False},
            ],
        }],
        "options": [
            {"key": "hideShortsWidget", "default": False},
            {"key": "other", "default": True},
        ],
    }]}
    pkg_data = AUTO_CONFIG._extract_pkg_data(data)
    pkg = pkg_data["com.google.android.youtube"]
    assert pkg["latest_target"]["version"] == "21.30.216"
    assert pkg["latest_experimental"]["version"] == "21.45.82"
    assert pkg["patch_options"] == {
        "Hide Shorts components": {"hideShortsWidget": False}
    }
    assert pkg["patches"] == {"Hide Shorts components": True}


def test_update_app_version_mirrors_highest_experimental_beta():
    """Beta mirrors the highest upstream experimental version."""
    app = {"stable": ["21.30.216"], "beta": ["21.46.520"]}
    pkg = {
        "latest_target": {"version": "21.30.216"},
        "latest_experimental": {"version": "21.45.82"},
    }
    assert AUTO_CONFIG._update_app_version("youtube", app, pkg) is True
    assert app["beta"] == ["21.45.82"]


def test_update_app_version_leaves_beta_without_experimental():
    """Ecosystems without experimental targets keep their beta list intact."""
    app = {"stable": ["1.0.0"], "beta": []}
    pkg = {"latest_target": {"version": "1.1.0"}}
    assert AUTO_CONFIG._update_app_version("app", app, pkg) is True
    assert not app["beta"]


def test_sync_app_patches_records_false_option_defaults():
    """Default-true patches with false options gain recorded entries."""
    app = {"options_override": {}}
    patches = {"Hide Shorts components": True, "Network proxy": False}
    patch_options = {"Hide Shorts components": {"hideShortsWidget": False}}
    changed = AUTO_CONFIG._sync_app_patches(app, patches, patch_options, "youtube")
    assert changed is True
    assert app["options_override"]["Hide Shorts components"] == {
        "enabled": True,
        "options": {"hideShortsWidget": False},
    }
    assert app["options_override"]["Network proxy"] == {"enabled": False}


def test_sync_app_patches_preserves_local_option_values():
    """Existing option values are kept; only missing keys are filled."""
    app = {"options_override": {
        "Hide Shorts components": {
            "enabled": True,
            "options": {"hideShortsWidget": True},
        },
    }}
    patches = {"Hide Shorts components": True}
    patch_options = {
        "Hide Shorts components": {
            "hideShortsWidget": False,
            "hideShortsAppShortcut": False,
        },
    }
    changed = AUTO_CONFIG._sync_app_patches(app, patches, patch_options, "youtube")
    assert changed is True
    assert app["options_override"]["Hide Shorts components"]["options"] == {
        "hideShortsWidget": True,
        "hideShortsAppShortcut": False,
    }


def test_sync_app_patches_prunes_stale_option_keys():
    """Option keys dropped upstream are removed; empty entries follow."""
    app = {"options_override": {
        "Widget patch": {"enabled": True, "options": {"gone": False}},
    }}
    patches = {"Widget patch": True}
    changed = AUTO_CONFIG._sync_app_patches(app, patches, {}, "app")
    assert changed is True
    assert "Widget patch" not in app["options_override"]


def test_sync_app_patches_keeps_explicit_disable():
    """A locally disabled default-true patch is never pruned as redundant."""
    app = {"options_override": {"Widget patch": {"enabled": False}}}
    patches = {"Widget patch": True}
    changed = AUTO_CONFIG._sync_app_patches(app, patches, {}, "app")
    assert changed is False
    assert app["options_override"]["Widget patch"] == {"enabled": False}


def test_sync_app_patches_removes_entry_on_default_flip_to_true():
    """A mirrored false entry is deleted once upstream defaults it true."""
    app = {"options_override": {"Widget patch": {"enabled": False}}}
    state = {"eco/com.example.app": {"Widget patch": False}}
    patches = {"Widget patch": True}
    changed = AUTO_CONFIG._sync_app_patches(
        app, patches, {}, "app",
        defaults_state=state, state_key="eco/com.example.app",
    )
    assert changed is True
    assert "Widget patch" not in app["options_override"]
    assert "eco/com.example.app" not in state


def test_sync_app_patches_follows_upstream_default_flips():
    """Tracked entries follow flips: enabled follows, options are kept."""
    app = {"options_override": {
        "Widget patch": {
            "enabled": False,
            "options": {"hideWidget": False},
        },
    }}
    state = {"eco/com.example.app": {"Widget patch": False}}
    patches = {"Widget patch": True}
    opts = {"Widget patch": {"hideWidget": False}}
    changed = AUTO_CONFIG._sync_app_patches(
        app, patches, opts, "app",
        defaults_state=state, state_key="eco/com.example.app",
    )
    assert changed is True
    assert app["options_override"]["Widget patch"] == {
        "enabled": True,
        "options": {"hideWidget": False},
    }
    assert state["eco/com.example.app"] == {"Widget patch": True}

    changed = AUTO_CONFIG._sync_app_patches(
        app, {"Widget patch": False}, opts, "app",
        defaults_state=state, state_key="eco/com.example.app",
    )
    assert changed is True
    assert app["options_override"]["Widget patch"] == {
        "enabled": False,
        "options": {"hideWidget": False},
    }
    assert state["eco/com.example.app"] == {"Widget patch": False}


def test_sync_app_patches_preserves_toggle_when_state_matches_current():
    """When tracked default still matches upstream, toggles stay."""
    app = {"options_override": {
        "Widget patch": {
            "enabled": False,
            "options": {"hideWidget": False},
        },
    }}
    state = {"eco/com.example.app": {"Widget patch": True}}
    patches = {"Widget patch": True}
    opts = {"Widget patch": {"hideWidget": False}}
    changed = AUTO_CONFIG._sync_app_patches(
        app, patches, opts, "app",
        defaults_state=state, state_key="eco/com.example.app",
    )
    assert changed is False
    assert app["options_override"]["Widget patch"]["enabled"] is False


def test_sync_app_patches_initializes_state_without_flipping():
    """First sight only starts tracking; existing toggles are preserved."""
    app = {"options_override": {"Widget patch": {"enabled": False}}}
    state = {}
    patches = {"Widget patch": True}
    changed = AUTO_CONFIG._sync_app_patches(
        app, patches, {}, "app",
        defaults_state=state, state_key="eco/com.example.app",
    )
    assert changed is False
    assert app["options_override"]["Widget patch"] == {"enabled": False}
    assert state == {"eco/com.example.app": {"Widget patch": True}}


def test_upstream_defaults_state_roundtrip(tmp_path):
    """Tracked defaults persist atomically; missing/corrupt starts fresh."""
    path = tmp_path / "upstream-defaults.json"
    assert AUTO_CONFIG._load_upstream_defaults(str(path)) == {}
    state = {"eco/com.example.app": {"Widget patch": False}}
    assert AUTO_CONFIG._write_upstream_defaults(str(path), state) is True
    assert AUTO_CONFIG._load_upstream_defaults(str(path)) == state
    path.write_text("not json", encoding="utf-8")
    assert AUTO_CONFIG._load_upstream_defaults(str(path)) == {}


def test_sync_app_patches_removes_obsolete_and_merges_options():
    """Obsolete patches vanish; default-false patches gain upstream options."""
    app = {"options_override": {
        "Old patch": {"enabled": False},
        "Install next to Instagram": {"enabled": False},
    }}
    patches = {"Install next to Instagram": False}
    patch_options = {"Install next to Instagram": {"markIcon": False}}
    changed = AUTO_CONFIG._sync_app_patches(app, patches, patch_options, "instagram")
    assert changed is True
    assert "Old patch" not in app["options_override"]
    assert app["options_override"]["Install next to Instagram"] == {
        "enabled": False,
        "options": {"markIcon": False},
    }


def test_sync_app_patches_replaces_malformed_entry():
    """A non-dict options_override entry is rebuilt, never crashes the sync."""
    app = {"options_override": {"SomePatch": "legacy-shape"}}
    patches = {"SomePatch": False}
    patch_options = {"SomePatch": {"opt": False}}
    changed = AUTO_CONFIG._sync_app_patches(app, patches, patch_options, "app")
    assert changed is True
    assert app["options_override"]["SomePatch"] == {
        "enabled": False,
        "options": {"opt": False},
    }


def test_build_new_app_config_prefills_beta_and_options():
    """New app configs prefill beta and record false option defaults."""
    pkg = {
        "package": "com.example.app",
        "name": "Example",
        "latest_target": {"version": "1.0.0"},
        "latest_experimental": {"version": "2.0.0-beta.1"},
        "patches": {"Premium unlock": False, "Widget toggle": True},
        "patch_options": {"Widget toggle": {"hideWidget": False}},
        "apk_file_type": "APK",
    }
    config = AUTO_CONFIG._build_new_app_config(pkg)
    assert config["stable"] == ["1.0.0"]
    assert config["beta"] == ["2.0.0-beta.1"]
    assert config["options_override"] == {
        "Premium unlock": {"enabled": False},
        "Widget toggle": {
            "enabled": True,
            "options": {"hideWidget": False},
        },
    }


def test_sync_workflow_and_toml_repairs_missing_apps(tmp_path, monkeypatch):
    """Existing TOMLs must gain config apps that predate their creation."""
    eco_name = "aidan"
    config_path = tmp_path / f"{eco_name}.json"
    config_path.write_text(
        json.dumps(
            {
                eco_name: {
                    "apps": {
                        "365-pay": {"stable": ["10.2605.0"]},
                        "adobe-scan": {"stable": ["26.09.25"]},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    toml_path = tmp_path / "config" / f"apps-{eco_name}.toml"
    toml_path.parent.mkdir()
    toml_path.write_text(
        AUTO_CONFIG.TOML_HEADER
        + '"365-pay" = false\n'
        + '"removed-app" = true\n',
        encoding="utf-8",
    )
    yaml_path = tmp_path / f"{eco_name}-patcher.yml"
    yaml_path.write_text("apps_to_patch:\n", encoding="utf-8")

    monkeypatch.setattr(AUTO_CONFIG, "_get_repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        AUTO_CONFIG, "_find_workflow_path", lambda _name: str(yaml_path)
    )

    changed = AUTO_CONFIG._sync_workflow_and_toml(
        eco_name,
        str(config_path),
        14,
        added_apps={},
        removed_apps=[],
        changed=False,
    )

    assert changed is True
    content = toml_path.read_text(encoding="utf-8")
    assert '"365-pay" = false' in content
    assert '"adobe-scan" = true' in content
    assert '"removed-app"' not in content


def test_sync_workflow_and_toml_reconciles_checkbox_drift(
    tmp_path, monkeypatch
):
    """A lagging checkbox workflow is repaired from the config delta."""
    eco_name = "eco"
    config_path = tmp_path / f"{eco_name}.json"
    config_path.write_text(
        json.dumps(
            {
                eco_name: {
                    "apps": {
                        "alpha": {"stable": ["1.0.0"]},
                        "beta": {"stable": ["2.0.0"]},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    yaml_path = tmp_path / f"{eco_name}-patcher.yml"
    yaml_path.write_text(
        "---\n"
        "name: Test Patcher\n"
        "\n"
        '"on":\n'
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      app_alpha:\n"
        "        description: 'Patch alpha'\n"
        "        required: true\n"
        "        type: boolean\n"
        "        default: true\n"
        "      app_gamma:\n"
        "        description: 'Patch gamma'\n"
        "        required: true\n"
        "        type: boolean\n"
        "        default: true\n"
        "      architecture:\n"
        "        description: 'Target Architecture'\n"
        "        required: true\n"
        "        type: choice\n"
        "        default: 'arm64-v8a'\n"
        "        options: [arm64-v8a]\n"
        "\n"
        "permissions: {}\n"
        "\n"
        "jobs:\n"
        "  prepare-apps:\n"
        "    runs-on: ubuntu-latest\n"
        "    env:\n"
        "      APP_ALPHA: ${{ inputs.app_alpha }}\n"
        "      APP_GAMMA: ${{ inputs.app_gamma }}\n"
        "    steps:\n"
        "      - id: build-list\n"
        "        run: |\n"
        '          LIST=""\n'
        '          if [[ "$APP_ALPHA" == "true" ]]; then\n'
        '            LIST="$LIST,alpha"\n'
        "          fi\n"
        '          if [[ "$APP_GAMMA" == "true" ]]; then\n'
        '            LIST="$LIST,gamma"\n'
        "          fi\n"
        '          LIST="${LIST#,}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(AUTO_CONFIG, "_get_repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        AUTO_CONFIG, "_find_workflow_path", lambda _name: str(yaml_path)
    )

    changed = AUTO_CONFIG._sync_workflow_and_toml(
        eco_name,
        str(config_path),
        2,
        added_apps={},
        removed_apps=[],
        changed=False,
    )

    assert changed is True
    content = yaml_path.read_text(encoding="utf-8")
    assert "app_beta:" in content
    assert 'LIST="$LIST,beta"' in content
    assert "app_gamma:" not in content
    assert "gamma" not in content
    assert "app_alpha:" in content


def test_sync_workflow_and_toml_creates_toml_for_text_input(
    tmp_path, monkeypatch
):
    """Text-input workflows need a TOML even when the app count is low."""
    eco_name = "small"
    config_path = tmp_path / f"{eco_name}.json"
    config_path.write_text(
        json.dumps(
            {
                eco_name: {
                    "apps": {
                        "alpha": {"stable": ["1.0.0"]},
                        "beta": {"stable": ["Any"]},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    toml_path = tmp_path / "config" / f"apps-{eco_name}.toml"
    yaml_path = tmp_path / f"{eco_name}-patcher.yml"
    yaml_path.write_text("apps_to_patch:\n", encoding="utf-8")

    monkeypatch.setattr(AUTO_CONFIG, "_get_repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        AUTO_CONFIG, "_find_workflow_path", lambda _name: str(yaml_path)
    )

    changed = AUTO_CONFIG._sync_workflow_and_toml(
        eco_name,
        str(config_path),
        2,
        added_apps={},
        removed_apps=[],
        changed=False,
    )

    assert changed is True
    content = toml_path.read_text(encoding="utf-8")
    assert '"alpha" = true' in content
    assert '"beta" = false' in content


def test_build_text_yaml_backfills_hf_source_dataset_id():
    """Legacy call blocks gain the source-vault secret pass-through once."""
    block = (
        "  call-patcher:\n"
        "    secrets:\n"
        "      HF_DATASET_ID: ${{ secrets.HF_DATASET_ID }}\n"
    )
    out = CONVERT_TO_TEXT._build_text_yaml("eco", block, "Eco Patcher")
    assert out.count("HF_SOURCE_DATASET_ID: ${{ secrets.HF_SOURCE_DATASET_ID }}") == 1
    already = block + "      HF_SOURCE_DATASET_ID: ${{ secrets.HF_SOURCE_DATASET_ID }}\n"
    out2 = CONVERT_TO_TEXT._build_text_yaml("eco", already, "Eco Patcher")
    assert out2.count("HF_SOURCE_DATASET_ID:") == 1


def test_convert_workflow_repairs_toml_for_text_input(tmp_path, monkeypatch):
    """Already-migrated workflows still reconcile apps missing from TOML."""
    eco_name = "aidan"
    config_dir = tmp_path / "ecosystem"
    config_dir.mkdir()
    (config_dir / f"{eco_name}.json").write_text(
        json.dumps(
            {
                eco_name: {
                    "apps": {
                        "365-pay": {"stable": ["10.2605.0"]},
                        "adobe-scan": {"stable": ["26.09.25"]},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    toml_path = tmp_path / "config" / f"apps-{eco_name}.toml"
    toml_path.parent.mkdir()
    toml_path.write_text(
        AUTO_CONFIG.TOML_HEADER + '"365-pay" = false\n',
        encoding="utf-8",
    )
    yaml_path = tmp_path / f"{eco_name}-patcher.yml"
    yaml_path.write_text(
        '"on":\n'
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      apps_to_patch:\n"
        "        type: string\n"
        "\n"
        "jobs:\n"
        "  call-patcher:\n"
        "    with:\n"
        f'      ecosystem: "{eco_name}"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(CONVERT_TO_TEXT, "_get_repo_root", lambda: str(tmp_path))

    assert CONVERT_TO_TEXT.convert_workflow(str(yaml_path)) is True
    content = toml_path.read_text(encoding="utf-8")
    assert '"365-pay" = false' in content
    assert '"adobe-scan" = true' in content


@pytest.mark.parametrize(
    "text,target,expected",
    [
        ("x86_64 nodpi apk", "x86", False),
        ("x86_64 nodpi apk", "x86_64", True),
        ("x86 nodpi apk", "x86", True),
        ("x86-64 nodpi", "x86", False),
        ("arm64-v8a nodpi", "arm64-v8a", True),
        ("armeabi-v7a nodpi", "arm64-v8a", False),
        ("universal", "universal", True),
        ("noarch", "arm64-v8a", True),
        ("some app 1.2.3 nodpi", "arm64-v8a", True),
    ],
)
def test_is_arch_match(text, target, expected):
    """Architecture tokens must match as standalone words only."""
    assert TIER1.ApkmirrorScraper._is_arch_match(text, target, 1) is expected


def test_is_arch_match_multi_arm_bundle():
    """Multi-arm bundle rows match both ARM targets and universal."""
    text = "app 1.0 arm64-v8a armeabi-v7a bundle"
    assert TIER1.ApkmirrorScraper._is_arch_match(text, "arm64-v8a", 3) is True
    assert TIER1.ApkmirrorScraper._is_arch_match(text, "armeabi-v7a", 3) is True
    assert TIER1.ApkmirrorScraper._is_arch_match(text, "universal", 3) is True
    assert TIER1.ApkmirrorScraper._is_arch_match(text, "x86", 3) is False


def test_is_arch_token_case_insensitive():
    """Arch token matching tolerates mixed-case text and tokens."""
    assert TIER1._is_arch_token("X86 NODPI APK", "x86") is True
    assert TIER1._is_arch_token("X86_64 NODPI APK", "x86") is False


def _make_flare_session():
    """Builds a FlareSolverr session wrapper without any network setup."""
    session = TIER1._FlareSolverrSession.__new__(TIER1._FlareSolverrSession)
    session.proxy_url = "http://localhost:8191/v1"
    session.session = TIER1.requests.Session()
    session.proxy_session_id = ""
    return session


def test_flaresolverr_create_session_tolerates_non_dict_payload(monkeypatch):
    """A list-shaped solver reply yields no session instead of crashing."""
    session = _make_flare_session()
    try:
        monkeypatch.setattr(
            TIER1.requests,
            "post",
            lambda *a, **k: SimpleNamespace(json=lambda: ["nope"]),
        )
        assert session._create_session() == ""
        monkeypatch.setattr(
            TIER1.requests,
            "post",
            lambda *a, **k: SimpleNamespace(json=lambda: {"session": "abc"}),
        )
        assert session._create_session() == "abc"
    finally:
        session.session.close()


def test_flaresolverr_get_tolerates_non_dict_and_malformed_cookies(monkeypatch):
    """Non-dict replies become a 500 dummy; junk cookies are skipped."""
    session = _make_flare_session()
    try:
        monkeypatch.setattr(
            TIER1.requests,
            "post",
            lambda *a, **k: SimpleNamespace(json=lambda: ["nope"]),
        )
        resp = session.get("https://www.apkmirror.com/x/", timeout=5)
        assert resp.status_code == 500

        payload = {
            "status": "ok",
            "solution": {
                "response": "<html>ok</html>",
                "url": "https://www.apkmirror.com/release/",
                "cookies": [
                    {"bad": True},
                    "junk",
                    {"name": "cf_clearance", "value": "token-123"},
                ],
                "userAgent": "TestAgent/1.0",
            },
        }
        monkeypatch.setattr(
            TIER1.requests,
            "post",
            lambda *a, **k: SimpleNamespace(json=lambda: payload),
        )
        resp = session.get("https://www.apkmirror.com/x/", timeout=5)
        assert resp.status_code == 200
        assert "<html>ok</html>" in resp.text
        assert session.session.headers["User-Agent"] == "TestAgent/1.0"
    finally:
        session.session.close()


REDDIT_VARIANTS = [
    {"arch": "universal", "android": "12L+"},
    {"arch": "arm64-v8a", "android": "10+"},
]


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "2026.48.0 universal Android 12L+ 120-480dpi BUNDLE",
            0,
        ),
        (
            "2026.48.0 arm64-v8a Android 10+ 480-640dpi BUNDLE",
            1,
        ),
        (
            "2026.48.0 universal Android 10+ 120-480dpi BUNDLE",
            None,
        ),
        (
            "2026.48.0 x86 Android 12L+ 120-480dpi BUNDLE",
            None,
        ),
        (
            "2026.48.0 arm64-v8a Android 12L+ 480-640dpi BUNDLE",
            None,
        ),
    ],
)
def test_variant_preference_index_requires_all_fields(text, expected):
    """A variant rule only matches when arch, Android, and DPI agree."""
    assert TIER1.ApkmirrorScraper._variant_preference_index(
        text, REDDIT_VARIANTS
    ) == expected


def _reddit_variant_row(arch, android, dpi, slug):
    """Builds a Reddit release-table row with a bundle badge."""
    return BeautifulSoup(
        (
            '<div class="table-row headerFont">'
            '<div class="table-cell">'
            '<a class="accent_color" href="/apk/redditinc/reddit/'
            f'reddit-2026-48-0-release/{slug}/">2026.48.0</a>'
            '<span class="apkm-badge success">BUNDLE</span>'
            '<span class="colorLightBlack">2648001</span>'
            "</div>"
            f'<div class="table-cell">{arch}</div>'
            f'<div class="table-cell">{android}</div>'
            f'<div class="table-cell">{dpi}</div>'
            "</div>"
        ),
        "html.parser",
    ).div


def _reddit_rows():
    """Returns Reddit's two 2026.48.0 bundles in ARM-first site order."""
    return [
        _reddit_variant_row(
            "arm64-v8a",
            "Android 10+",
            "480-640dpi",
            "reddit-2026-48-0-android-apk-download",
        ),
        _reddit_variant_row(
            "universal",
            "Android 12L+",
            "120-480dpi",
            "reddit-2026-48-0-2-android-apk-download",
        ),
    ]


def test_find_variant_prefers_universal_12l_over_site_order(monkeypatch):
    """Reddit's universal/12L+ bundle wins even when ARM is listed first."""
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.reddit.frontpage",
        app_data={
            "force_bundle": True,
            "apkm_variants": REDDIT_VARIANTS,
        },
        arch="arm64-v8a",
        target_ver="2026.48.0",
    )
    calls = []

    def fake_process(_ctx, url, is_bundle):
        calls.append((url, is_bundle))
        return "/tmp/reddit.apkm"

    monkeypatch.setattr(scraper, "_process_variant_page", fake_process)

    out = scraper._find_variant_in_rows(ctx, _reddit_rows(), "", True)

    assert out == "/tmp/reddit.apkm"
    assert len(calls) == 1
    assert "-2-android-apk-download" in calls[0][0]
    assert calls[0][1] is True


def test_find_variant_falls_back_to_arm64_when_universal_fails(
    monkeypatch,
):
    """A failed universal download falls through to arm64/Android 10+."""
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.reddit.frontpage",
        app_data={
            "force_bundle": True,
            "apkm_variants": REDDIT_VARIANTS,
        },
        arch="arm64-v8a",
        target_ver="2026.48.0",
    )
    calls = []

    def fake_process(_ctx, url, is_bundle):
        calls.append((url, is_bundle))
        if "-2-android-apk-download" in url:
            return None
        return "/tmp/reddit-arm64.apkm"

    monkeypatch.setattr(scraper, "_process_variant_page", fake_process)

    out = scraper._find_variant_in_rows(ctx, _reddit_rows(), "", True)

    assert out == "/tmp/reddit-arm64.apkm"
    assert len(calls) == 2
    assert "-2-android-apk-download" in calls[0][0]
    assert "-2-android-apk-download" not in calls[1][0]


def _release_link(title, href):
    """Builds a minimal APKMirror search-result anchor."""
    return BeautifulSoup(
        f'<a class="fontBlack" href="{href}">{title}</a>', "html.parser"
    ).a


@pytest.mark.parametrize(
    "title,href,expected",
    [
        (
            "YouTube 21.45.82",
            "/apk/google-inc/youtube/youtube-21-45-82-release/",
            True,
        ),
        (
            "YouTube 21.45.82-BETA",
            "/apk/google-inc/youtube/youtube-21-45-82-beta-release/",
            True,
        ),
        (
            "YouTube 21.45.82-EXTENDED",
            "/apk/google-inc/youtube/youtube-21-45-82-extended-release/",
            False,
        ),
        (
            "YouTube 21.45.82-SECONDARY",
            "/apk/google-inc/youtube/youtube-21-45-82-secondary-release/",
            False,
        ),
    ],
)
def test_is_valid_release_link_filters_upload_tags(title, href, expected):
    """Extended and secondary uploads are skipped; beta uploads stay eligible."""
    exc_kws, inc_kws = TIER1.ApkmirrorScraper._get_filter_kws(
        SimpleNamespace(app_data={})
    )
    result = TIER1.ApkmirrorScraper._is_valid_release_link(
        _release_link(title, href), "21.45.82", exc_kws, inc_kws
    )
    assert (result is not None) is expected


def test_get_filter_kws_merges_default_and_custom_exclusions():
    """Per-app exclusions are appended to the default release tags."""
    exc_kws, _ = TIER1.ApkmirrorScraper._get_filter_kws(
        SimpleNamespace(app_data={
            "apkm_exclude": ["Fire TV", "tablet"],
        })
    )
    assert exc_kws == ["extended", "secondary", "fire tv", "tablet"]


def test_find_release_skips_newer_extended_upload(monkeypatch):
    """A newer extended upload must not shadow the exact version release."""
    html = (
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-extended-release/">YouTube 21.45.82-EXTENDED</a>'
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-release/">YouTube 21.45.82</a>'
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-secondary-release/">YouTube 21.45.82-SECONDARY</a>'
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-beta-release/">YouTube 21.45.82-BETA</a>'
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.google.android.youtube",
        app_data={"search_term": "YouTube"},
        target_ver="21.45.82",
    )

    def fake_get(_ctx, url):
        return SimpleNamespace(url=url, text=html)

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    url = scraper._find_release(ctx)
    assert url == (
        "https://www.apkmirror.com/apk/google-inc/youtube/"
        "youtube-21-45-82-release/"
    )


def test_find_release_falls_back_to_beta_upload(monkeypatch):
    """Beta uploads remain valid when no plain release exists."""
    html = (
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-extended-release/">YouTube 21.45.82-EXTENDED</a>'
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-beta-release/">YouTube 21.45.82-BETA</a>'
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.google.android.youtube",
        app_data={"search_term": "YouTube"},
        target_ver="21.45.82",
    )

    def fake_get(_ctx, url):
        return SimpleNamespace(url=url, text=html)

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    url = scraper._find_release(ctx)
    assert url == (
        "https://www.apkmirror.com/apk/google-inc/youtube/"
        "youtube-21-45-82-beta-release/"
    )


def test_release_priority_ranks_plain_before_beta():
    """Plain and stable uploads outrank beta, which outranks other tags."""
    assert TIER1._release_priority(
        "/apk/x/app-1-0-release/", "App 1.0", "1.0"
    ) == 0
    assert TIER1._release_priority(
        "/apk/x/app-1-0-stable-release/", "App 1.0 - Stable", "1.0"
    ) == 0
    assert TIER1._release_priority(
        "/apk/x/app-1-0-beta-release/", "App 1.0-BETA", "1.0"
    ) == 1
    assert TIER1._release_priority(
        "/apk/x/app-1-0-alpha-release/", "App 1.0-ALPHA", "1.0"
    ) == 2


def test_find_release_prefers_plain_over_beta_regardless_of_order(monkeypatch):
    """A beta listed first must not outrank an existing plain release."""
    html = (
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-beta-release/">YouTube 21.45.82-BETA</a>'
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-release/">YouTube 21.45.82</a>'
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.google.android.youtube",
        app_data={"search_term": "YouTube"},
        target_ver="21.45.82",
    )

    def fake_get(_ctx, url):
        return SimpleNamespace(url=url, text=html)

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    url = scraper._find_release(ctx)
    assert url == (
        "https://www.apkmirror.com/apk/google-inc/youtube/"
        "youtube-21-45-82-release/"
    )


def test_find_release_keeps_searching_for_plain_after_beta(monkeypatch):
    """A beta-only result page must not stop the search for a plain build."""
    pages = [
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-beta-release/">YouTube 21.45.82-BETA</a>',
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-45-82-release/">YouTube 21.45.82</a>',
    ]
    responses = iter(pages)
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.google.android.youtube",
        app_data={"search_term": "YouTube"},
        target_ver="21.45.82",
    )

    def fake_get(_ctx, url):
        return SimpleNamespace(url=url, text=next(responses))

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    url = scraper._find_release(ctx)
    assert url == (
        "https://www.apkmirror.com/apk/google-inc/youtube/"
        "youtube-21-45-82-release/"
    )


def test_find_release_rejects_longer_version_prefix(monkeypatch):
    """A target version must not match a longer numeric version."""
    html = (
        '<a class="fontBlack" href="/apk/google-inc/youtube/'
        'youtube-21-46-524-release/">YouTube 21.46.524</a>'
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.google.android.youtube",
        app_data={"search_term": "YouTube"},
        target_ver="21.46.52",
    )

    def fake_get(_ctx, url):
        return SimpleNamespace(url=url, text=html)

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    assert scraper._find_release(ctx) is None


def test_find_release_rejects_hyphenated_subversion_and_records_reason(
    monkeypatch,
):
    """Target 1.4 must not match 1-4-1-140 in URL slugs and sets exact reason."""
    sub_html = (
        '<a class="fontBlack" href="/apk/arc-video-player/video-player-all-format-4/'
        'video-player-all-format-4-1-4-1-140-release/">Video Player All Format</a>'
    )
    exact_html = (
        '<a class="fontBlack" href="/apk/arc-video-player/video-player-all-format-4/'
        'video-player-all-format-4-1-4-release/">All Video Player App 1.4</a>'
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)

    ctx_miss = SimpleNamespace(
        pkg="com.allformatplayer.streamvideoplayer",
        app_data={"search_term": "All Video Player App"},
        target_ver="1.4",
    )
    monkeypatch.setattr(
        scraper, "_safe_get", lambda _ctx, url: SimpleNamespace(url=url, text=sub_html)
    )
    assert scraper._find_release(ctx_miss) is None
    assert ctx_miss.failure_reason == "APKMirror release 1.4 not found"
    assert ctx_miss.failure_transient is False

    monkeypatch.setattr(
        scraper, "_safe_get", lambda _ctx, url: SimpleNamespace(url=url, text=exact_html)
    )
    assert scraper._find_release(ctx_miss).endswith(
        "video-player-all-format-4-1-4-release/"
    )

    ctx_waf = SimpleNamespace(
        pkg="com.allformatplayer.streamvideoplayer",
        app_data={"search_term": "All Video Player App"},
        target_ver="1.4",
    )
    monkeypatch.setattr(scraper, "_safe_get", lambda _ctx, url: None)
    assert scraper._find_release(ctx_waf) is None
    assert "WAF" in ctx_waf.failure_reason
    assert ctx_waf.failure_transient is True


def test_find_release_rejects_excluded_auto_redirect(monkeypatch):
    """An auto-redirect to a secondary upload must not be downloaded."""
    redirect = (
        "https://www.apkmirror.com/apk/google-inc/youtube/"
        "youtube-21-45-82-secondary-release/"
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.google.android.youtube",
        app_data={"search_term": "YouTube"},
        target_ver="21.45.82",
    )

    def fake_get(_ctx, url):
        return SimpleNamespace(url=redirect, text="")

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    assert scraper._find_release(ctx) is None


def test_find_release_accepts_plain_auto_redirect(monkeypatch):
    """A redirect to the exact plain release remains valid."""
    redirect = (
        "https://www.apkmirror.com/apk/google-inc/youtube/"
        "youtube-21-45-82-release/"
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.google.android.youtube",
        app_data={"search_term": "YouTube"},
        target_ver="21.45.82",
    )

    def fake_get(_ctx, url):
        return SimpleNamespace(url=redirect, text="")

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    assert scraper._find_release(ctx) == redirect


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://archive.org/download/ZeNiX/app.apk", ".apk"),
        ("https://archive.org/download/ZeNiX/app.apk?dl=1", ".apk"),
        ("https://archive.org/download/ZeNiX/app.xapk#frag", ".xapk"),
        ("https://archive.org/download/ZeNiX/app.zip", ".apk"),
        ("https://archive.org/download/ZeNiX/app", ".apk"),
    ],
)
def test_resolve_download_ext(url, expected):
    """Download URLs resolve their extension ignoring queries/fragments."""
    assert TIER3._resolve_download_ext(url) == expected


def test_parse_custom_versions_global():
    """A bare value without '=' becomes the global custom version."""
    assert MAIN._parse_custom_versions("1.2.3") == {"_global": "1.2.3"}


def test_parse_custom_versions_pairs():
    """Comma-separated key=value pairs map app keys to versions."""
    assert MAIN._parse_custom_versions("a=1.0,b=2.0") == {"a": "1.0", "b": "2.0"}


def test_parse_custom_versions_malformed_ignored():
    """Malformed entries are skipped instead of corrupting the mapping."""
    assert MAIN._parse_custom_versions("a=1.0,broken,x=2.0") == {
        "a": "1.0",
        "x": "2.0",
    }


def test_apply_custom_version_code_overrides_all_arch_variants():
    """An explicit code overrides every separator variant of the arch."""
    app = {"package": "p", "version_codes": {"arm64-v8a": 1, "universal": 9}}
    merged = MAIN._apply_custom_version_code(app, "312401001", "arm64-v8a")
    assert merged["version_codes"]["arm64-v8a"] == 312401001
    assert merged["version_codes"]["arm64_v8a"] == 312401001
    assert merged["version_codes"]["universal"] == 9
    assert app["version_codes"]["arm64-v8a"] == 1


def test_apply_custom_version_code_rejects_non_numeric():
    """Non-numeric codes fall back to the JSON value untouched."""
    app = {"package": "p"}
    assert MAIN._apply_custom_version_code(app, "abc", "arm64-v8a") is app


def test_apply_custom_version_code_rejects_non_decimal_digits():
    """Superscript digit lookalikes are rejected like non-numeric codes."""
    app = {"package": "p"}
    assert MAIN._apply_custom_version_code(app, "²", "arm64-v8a") is app


def test_apply_custom_version_code_empty_passthrough():
    """Empty custom codes leave the original app data unchanged."""
    app = {"package": "p"}
    assert MAIN._apply_custom_version_code(app, "", "arm64-v8a") is app


def test_build_patch_command_omits_removed_bytecode_mode(tmp_path):
    """Morphe 2.5.0 removed --bytecode-mode, so the CLI command must not pass it."""
    args = SimpleNamespace(
        cli=str(tmp_path / "morphe.jar"),
        patches=str(tmp_path / "patches.mpp"),
        version_selection="Latest",
        continue_on_error="false",
        keystore=None,
        ks_alias=None,
        ks_pass=None,
        signer=None,
    )
    cmd = MAIN.build_patch_command(
        args,
        {"strip": False},
        ("app.apk", "options.json", "out.apk"),
        "arm64-v8a",
    )
    assert "--bytecode-mode" not in cmd
    assert "STRIP_SAFE" not in cmd
    assert "FULL" not in cmd


@pytest.mark.parametrize(
    ("patches_track", "expect_force"),
    [
        ("Stable", False),
        ("Experimental", True),
        ("Pre-release", True),
        ("Custom Local", True),
        ("Test Artifact", True),
    ],
)
def test_build_patch_command_forces_non_stable_patches_track(
    tmp_path, patches_track, expect_force
):
    """Every non-stable patches track enables --force even on Latest Recommended."""
    args = SimpleNamespace(
        cli=str(tmp_path / "morphe.jar"),
        patches=str(tmp_path / "patches.mpp"),
        version_selection="Latest Recommended",
        patches_track=patches_track,
        continue_on_error="false",
        keystore=None,
        ks_alias=None,
        ks_pass=None,
        signer=None,
    )
    cmd = MAIN.build_patch_command(
        args,
        {"strip": False},
        ("app.apk", "options.json", "out.apk"),
        "arm64-v8a",
    )
    assert ("--force" in cmd) is expect_force


def test_build_patch_command_rejects_partial_keystore(tmp_path):
    """Partial keystore settings fail instead of silently using defaults."""
    args = SimpleNamespace(
        cli=str(tmp_path / "morphe.jar"),
        patches=str(tmp_path / "patches.mpp"),
        version_selection="Latest Recommended",
        continue_on_error="false",
        keystore=str(tmp_path / "custom.keystore"),
        ks_alias="",
        ks_pass="secret",
        signer="Morphe",
    )
    with pytest.raises(ValueError, match="incomplete keystore"):
        MAIN.build_patch_command(
            args,
            {"strip": False},
            ("app.apk", "options.json", "out.apk"),
            "arm64-v8a",
        )


def test_run_patcher_rejects_partial_keystore_before_workspace():
    """run_patcher fails fast on partial keystore config, before any work."""
    args = SimpleNamespace(
        ecosystem="morphe",
        keystore="custom.keystore",
        ks_alias=None,
        ks_pass=None,
        signer=None,
    )
    with pytest.raises(SystemExit, match="incomplete keystore"):
        MAIN.run_patcher(args)


def test_download_apk_falls_back_when_tier_constructor_crashes(
    tmp_path, monkeypatch
):
    """A crashing scraper constructor must not abort the fallback chain."""
    calls = []

    class _BrokenScraper:
        """Scraper whose construction always blows up."""

        def __init__(self):
            raise RuntimeError("constructor boom")

    class _RecordingScraper:
        """Fallback scraper that records it was reached."""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def scrape(self, ctx):
            """Records the attempt and yields nothing."""
            calls.append(ctx.pkg)

    monkeypatch.setattr(
        MAIN,
        "AVAILABLE_SCRAPERS",
        {"apkmirror": _BrokenScraper, "direct": _RecordingScraper},
    )
    ctx = MAIN.Context(
        scraper=object(),
        app_data={"package": "com.example.app"},
        target_ver="1.0.0",
        arch="arm64-v8a",
        out_dir=str(tmp_path),
        limiter=MAIN.RateLimiter(delay=0.0),
    )
    args = SimpleNamespace(download_source="apkmirror")
    assert MAIN.download_apk(ctx, args) is None
    assert calls == ["com.example.app"]


def test_resolve_target_version_prefers_beta():
    """Beta selection picks the newest beta when one is configured."""
    app = {"stable": ["1.0.0"], "beta": ["2.0.0-beta.1"]}
    assert MAIN._resolve_target_version(app, _FakeArgs("Beta"), "") == (
        "2.0.0-beta.1"
    )


def test_resolve_target_version_sanitizes_spaces():
    """Spaces in resolved versions become underscores for filenames."""
    app = {"stable": ["351.11 - Stable"]}
    assert MAIN._resolve_target_version(
        app, _FakeArgs("Latest Recommended"), ""
    ) == "351.11_-_Stable"


def test_resolve_target_version_custom_overrides():
    """An explicit custom version beats the configured stable entry."""
    app = {"stable": ["1.0.0"]}
    assert MAIN._resolve_target_version(
        app, _FakeArgs("Latest Recommended"), "9.9.9"
    ) == "9.9.9"


def test_resolve_app_list_all_expands():
    """The reserved 'all' token selects every configured app in order."""
    eco = {"a": {}, "b": {}, "c": {}}
    assert MAIN._resolve_app_list("all", eco) == ["a", "b", "c"]


def test_resolve_app_list_dedupes_and_keeps_order():
    """App lists tolerate whitespace and deduplicate preserving order."""
    eco = {"a": {}, "b": {}}
    assert MAIN._resolve_app_list(" b,a,b ,a", eco) == ["b", "a"]


def test_resolve_app_list_empty():
    """Blank app selections resolve to an empty list."""
    assert MAIN._resolve_app_list(" ,", {"a": {}}) == []


def test_normalize_repo_url_owner_repo():
    """owner/repo identifiers expand into full GitHub URLs."""
    assert MAIN._normalize_repo_url("owner/repo/") == "https://github.com/owner/repo"


def test_normalize_repo_url_accepts_https_forge_urls():
    """Full HTTPS repository URLs are kept for non-GitHub forges."""
    assert MAIN._normalize_repo_url(
        "https://git.kvkdns.org/kveld9/kveld-morphe-patches"
    ) == "https://git.kvkdns.org/kveld9/kveld-morphe-patches"
    assert MAIN._normalize_repo_url(
        "https://github.com/owner/repo.git"
    ) == "https://github.com/owner/repo"
    assert MAIN._normalize_repo_url(
        "https://www.github.com/owner/repo"
    ) == "https://github.com/owner/repo"


def test_normalize_repo_url_rejects_unsafe_urls():
    """Credentials, queries, extra paths, and non-HTTPS URLs are rejected."""
    assert MAIN._normalize_repo_url("http://git.kvkdns.org/owner/repo") == ""
    assert MAIN._normalize_repo_url(
        "https://user:pass@git.kvkdns.org/owner/repo"
    ) == ""
    assert MAIN._normalize_repo_url(
        "https://git.kvkdns.org/owner/repo?tab=readme"
    ) == ""
    assert MAIN._normalize_repo_url(
        "https://git.kvkdns.org/owner/repo/extra"
    ) == ""
    assert MAIN._normalize_repo_url("https://git.kvkdns.org/owner") == ""
    assert MAIN._normalize_repo_url("https://git.kvkdns.org:/owner/repo") == ""
    assert MAIN._normalize_repo_url("owner/repo/extra") == ""
    assert MAIN._normalize_repo_url("owner/..") == ""


def test_repo_url_cli_resolves_forges(capsys):
    """core.repo_url CLI outputs host, path, forge, and normalized URL."""
    repo_url_mod = _load_module("builder_repo_url", "core/repo_url.py")
    assert repo_url_mod.main(
        ["https://git.kvkdns.org:443/kveld9/kveld-morphe-patches.git"]
    ) == 0
    assert capsys.readouterr().out.splitlines() == [
        "git.kvkdns.org",
        "kveld9/kveld-morphe-patches",
        "gitea",
        "https://git.kvkdns.org/kveld9/kveld-morphe-patches",
    ]
    assert repo_url_mod.main(["MorpheApp/morphe-patches"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "github.com",
        "MorpheApp/morphe-patches",
        "github",
        "https://github.com/MorpheApp/morphe-patches",
    ]
    assert repo_url_mod.main(["https://git.kvkdns.org/kveld9/repo/releases"]) == 1


def test_sandboxed_env_strips_credentials(monkeypatch):
    """Subprocess sandboxes never leak tokens, IDs, or session strings."""
    secrets = (
        "BOT_TOKEN",
        "API_ID",
        "API_HASH",
        "CHAT_ID",
        "SESSION_STRING",
        "PLAY_AAS_TOKEN",
        "KEYSTORE_PASSWORD",
    )
    for secret in secrets:
        monkeypatch.setenv(secret, "x")
    monkeypatch.setenv("PYTHONHASHSEED", "0")
    env = CORE_UTILS._sandboxed_env()
    for secret in secrets:
        assert secret not in env
    assert env["PYTHONHASHSEED"] == "0"
    assert env["PATH"]


def test_extract_download_name_unquotes_redirect_basename():
    """APKMirror redirect basenames decode into the original artifact name."""
    resp = SimpleNamespace(
        headers={},
        url=(
            "https://r2.example.com/downloadprod/com.zhiliaoapp.musically_47.7.3-"
            "2024707030_minAPI23%28arm64-v8a%2Carmeabi-v7a%29%28nodpi%29_"
            "apkmirror.com.apk?X-Amz-Signature=secret"
        ),
    )
    name = CORE_UTILS._extract_download_name(
        resp, "https://www.apkmirror.com/download.php?id=1"
    )
    assert name == (
        "com.zhiliaoapp.musically_47.7.3-2024707030_"
        "minAPI23(arm64-v8a,armeabi-v7a)(nodpi)_apkmirror.com.apk"
    )


def test_extract_download_name_prefers_content_disposition():
    """A server-provided filename wins over the URL basename."""
    resp = SimpleNamespace(
        headers={"Content-Disposition": 'attachment; filename="app-1.2.3.apk"'},
        url="https://example.com/download?id=1",
    )
    assert (
        CORE_UTILS._extract_download_name(resp, "https://example.com/download")
        == "app-1.2.3.apk"
    )


def test_extract_download_name_falls_back_to_original_url():
    """Opaque CDN keys still resolve to the original request's filename."""
    resp = SimpleNamespace(
        headers={},
        url="https://cdn.example.com/opaque/abc123?X-Amz-Signature=secret",
    )
    assert (
        CORE_UTILS._extract_download_name(
            resp, "https://github.com/o/r/releases/download/v1/app.apk"
        )
        == "app.apk"
    )


def test_extract_download_name_decodes_rfc5987_language_tag():
    """Charset and language prefixes decode into a plain filename."""
    resp = SimpleNamespace(
        headers={
            "Content-Disposition": (
                "attachment; filename*=iso-8859-1'it'caf%E9.apk"
            )
        },
        url="https://example.com/download",
    )
    assert (
        CORE_UTILS._extract_download_name(resp, resp.url)
        == "caf\u00e9.apk"
    )


def test_extract_download_name_skips_empty_candidates():
    """Unusable header filenames fall through to the URL basename."""
    resp = SimpleNamespace(
        headers={
            "Content-Disposition": (
                "attachment; filename*=UTF-8''; filename=\"..\""
            )
        },
        url="https://example.com/files/app-1.2.3.apk",
    )
    assert (
        CORE_UTILS._extract_download_name(resp, resp.url)
        == "app-1.2.3.apk"
    )


def test_finalize_download_clears_provenance_on_failure(monkeypatch):
    """A failed post-processing step cannot leave stale source metadata."""
    ctx = SimpleNamespace(
        original_name="artifact.apk",
        source_name="APKMirror",
        source_url="https://www.apkmirror.com/apk/x/y/download/",
    )
    monkeypatch.setattr(MAIN, "process_downloaded_file", lambda _: None)
    assert MAIN._finalize_download(ctx, "artifact.apk") is None
    assert ctx.original_name == ""
    assert ctx.source_name == ""
    assert ctx.source_url == ""


def test_build_log_block_reports_provenance(tmp_path):
    """Per-app headers expose the original filename and sanitized source."""
    entry = {
        "name": "youtube",
        "package": "com.google.android.youtube",
        "version": "21.45.82",
        "arch": "arm64-v8a",
        "status": "success",
        "original_name": "com.google.android.youtube_21.45.82-1_apkmirror.com.apk",
        "source_name": "APKMirror",
        "source_url": "https://www.apkmirror.com/apk/google-inc/youtube/?key=secret#frag",
    }
    block = MAIN._build_log_block(entry, {"staging_dir": str(tmp_path)})
    assert "App: youtube (com.google.android.youtube)" in block
    assert (
        "Original app name: "
        "com.google.android.youtube_21.45.82-1_apkmirror.com.apk"
    ) in block
    assert (
        "Downloaded from: APKMirror "
        "(https://www.apkmirror.com/apk/google-inc/youtube/)"
    ) in block
    assert "key=secret" not in block


def test_aggregate_exports_streams_log_blocks_in_order(tmp_path):
    """Aggregated log joins per-app blocks with single newline separators."""
    staging = tmp_path / "Staging"
    staging.mkdir()
    entries = []
    for name in ("alpha", "beta"):
        (staging / f"{name}.log").write_text(f"log-{name}\n", encoding="utf-8")
        (staging / f"{name}.options").write_text(
            json.dumps({"patches": {name: {"enabled": True}}}),
            encoding="utf-8",
        )
        entries.append(
            {
                "name": name,
                "package": f"com.example.{name}",
                "version": "1.0.0",
                "arch": "arm64-v8a",
                "status": "success",
            }
        )
    state = {
        "attempted": entries,
        "staging_dir": str(staging),
        "out_dir": str(tmp_path),
    }
    args = SimpleNamespace(ecosystem="eco")
    MAIN._aggregate_exports(args, state)
    expected = "\n".join(MAIN._build_log_block(e, state) for e in entries)
    assert (tmp_path / "eco_log.txt").read_text(encoding="utf-8") == expected
    merged = json.loads(
        (tmp_path / "eco_options.json").read_text(encoding="utf-8")
    )
    assert set(merged) == {"alpha", "beta"}


def test_format_download_source_preserves_play_store_id():
    """Google Play links keep their package id while tokens are dropped."""
    entry = {
        "source_name": "Google Play",
        "source_url": (
            "https://play.google.com/store/apps/details"
            "?id=com.google.android.youtube&hl=en&token=secret"
        ),
    }
    assert MAIN._format_download_source(entry) == (
        "Google Play (https://play.google.com/store/apps/details"
        "?id=com.google.android.youtube&hl=en)"
    )


def test_format_download_source_drops_one_time_apkmirror_key():
    """APKMirror one-time keys and routing params never reach the log."""
    entry = {
        "source_name": "APKMirror",
        "source_url": (
            "https://www.apkmirror.com/apk/x/y/download/"
            "?key=secret&forcebaseapk=true"
        ),
    }
    assert MAIN._format_download_source(entry) == (
        "APKMirror (https://www.apkmirror.com/apk/x/y/download/)"
    )


def test_pr_reviewer_keeps_paid_neon_as_last_resort():
    """The paid-only Neon model is tried only after free-tier candidates."""
    reviewer = _load_module(
        "builder_pr_reviewer", ".github/scripts/pr_reviewer.py"
    )
    assert reviewer.GEMINI_MODEL_CANDIDATES[-1] == "gemini-4-neon"
    assert "gemini-4-hydrogen" in reviewer.GEMINI_MODEL_CANDIDATES


def test_pr_reviewer_sanitizes_attributed_pr_diff_tags():
    """Spoofed pr_diff tags are neutralized even when carrying attributes."""
    reviewer = _load_module(
        "builder_pr_reviewer", ".github/scripts/pr_reviewer.py"
    )
    diff = '<pr_diff lang="xml">evil</pr_diff> and <pr_diff>plain</pr_diff>'
    sanitized = reviewer._sanitize_diff(diff)
    assert "<pr_diff" not in sanitized
    assert sanitized.count("[REDACTED_TAG]") == 4
    # Replacement (not removal) means nested spoofs cannot reassemble.
    assert "<pr_diff" not in reviewer._sanitize_diff("<pr_<pr_diff>diff>")
    # An unterminated tag mention must not swallow following lines.
    multiline = "see <pr_diff\nand > here"
    assert reviewer._sanitize_diff(multiline) == multiline


def test_pr_reviewer_429_on_final_attempt_does_not_sleep(monkeypatch):
    """A 429 on the last attempt advances without burning sleep time."""
    reviewer = _load_module(
        "builder_pr_reviewer", ".github/scripts/pr_reviewer.py"
    )
    sleeps = []
    monkeypatch.setattr(reviewer.time, "sleep", sleeps.append)
    resp = SimpleNamespace(json=lambda: {})
    action = reviewer._handle_429(
        "gemini-test", resp, reviewer.MAX_RETRIES
    )
    assert action == "advance"
    assert not sleeps


def test_is_patch_allowed_filters_case_insensitively():
    """Prefix and exact-name allowlists permit matching patches and block others."""
    prefixes = ["NewX:"]
    names = ["Disable Play Store updates"]
    assert CORE_UTILS.is_patch_allowed("NewX: Theme", prefixes, names) is True
    assert CORE_UTILS.is_patch_allowed("newx: custom font", prefixes, names) is True
    assert CORE_UTILS.is_patch_allowed("Disable Play Store updates", prefixes, names) is True
    assert CORE_UTILS.is_patch_allowed("Dynamic color", prefixes, names) is False
    assert CORE_UTILS.is_patch_allowed("Bring back twitter", prefixes, names) is False
    assert CORE_UTILS.is_patch_allowed("Anything") is True


def test_update_options_json_enforces_allowlist_and_blocks_stale_overrides(tmp_path):
    """Non-allowed patches are disabled and cannot be re-enabled by overrides."""
    opt_path = tmp_path / "twitter-newx-options.json"
    opt_path.write_text(
        json.dumps([
            {
                "patches": {
                    "NewX: Theme": {"enabled": True, "options": {}},
                    "NewX: Clone": {"enabled": False, "options": {}},
                    "Disable Play Store updates": {"enabled": True, "options": {}},
                    "Dynamic color": {"enabled": False, "options": {}},
                    "Add ability to copy media link": {"enabled": True, "options": {}},
                }
            }
        ]),
        encoding="utf-8",
    )
    CORE_UTILS.update_options_json(
        str(opt_path),
        overrides={
            "Dynamic color": {"enabled": True},
            "NewX: Clone": {"enabled": True},
        },
        allowed_patch_prefixes=["NewX:"],
        allowed_patch_names=["Disable Play Store updates"],
    )
    loaded = json.loads(opt_path.read_text(encoding="utf-8"))[0]["patches"]
    assert loaded["NewX: Theme"]["enabled"] is True
    assert loaded["NewX: Clone"]["enabled"] is True
    assert loaded["Disable Play Store updates"]["enabled"] is True
    assert loaded["Dynamic color"]["enabled"] is False
    assert loaded["Add ability to copy media link"]["enabled"] is False


def test_sync_app_patches_ignores_disallowed_legacy_patches():
    """Auto-updater prunes legacy patches and never re-adds them on allowlisted apps."""
    app = {
        "allowed_patch_prefixes": ["NewX:"],
        "allowed_patch_names": ["Disable Play Store updates"],
        "options_override": {
            "Dynamic color": {"enabled": True},
            "NewX: Clone": {"enabled": True},
        },
    }
    patches = {
        "Dynamic color": False,
        "Handle custom twitter links": True,
        "Disable Play Store updates": True,
    }
    patch_options = {
        "Handle custom twitter links": {"unofficialInstanceLinks": False},
    }
    changed = AUTO_CONFIG._sync_app_patches(app, patches, patch_options, "twitter-newx")
    assert changed is True
    assert "Dynamic color" not in app["options_override"]
    assert "Handle custom twitter links" not in app["options_override"]
    assert app["options_override"]["NewX: Clone"] == {"enabled": True}


def test_parse_list_patches_and_cover_check():
    """Parsed list-patches output detects whether allowed patches cover target_ver."""
    sample = (
        "Index: 0\n"
        "Name: Dynamic color\n"
        "Description: Legacy theming patch\n"
        "Enabled: false\n"
        "Compatible packages:\n"
        "\tPackage name: com.twitter.android\n"
        "\tCompatible versions:\n"
        "\t\t12.19.1-release.0\n\n"
        "Index: 1\n"
        "Name: Add ability to copy media link\n"
        "Description: Legacy patch enabled by default\n"
        "Enabled: true\n"
        "Compatible packages:\n"
        "\tPackage name: com.twitter.android\n"
        "\tCompatible versions:\n"
        "\t\t12.19.1-release.0\n\n"
        "Index: 2\n"
        "Name: Disable Play Store updates\n"
        "Description: Disable updates\n"
        "Enabled: true\n"
        "Compatible packages:\n"
        "\tPackage name: com.twitter.android\n"
        "\tCompatible versions:\n"
        "\t\t12.19.1-release.0\n"
        "\tPackage name: com.twitter.android\n"
        "\tCompatible versions:\n"
        "\t\t12.43.0-prod.01\n"
        "\t\t12.45.1-prod.01\n"
        "\tPackage name: com.instagram.android\n"
        "\tCompatible versions:\n"
        "\t\t456.0.0.53.78\n\n"
        "Index: 3\n"
        "Name: NewX: Theme\n"
        "Description: NewX theme\n"
        "Enabled: true\n"
        "Compatible packages:\n"
        "\tPackage name: com.twitter.android\n"
        "\tCompatible versions:\n"
        "\t\t12.43.0-prod.01\n"
        "\t\t12.45.1-prod.01\n"
        "\tVersion codes:\n"
        "\t\t12.45.1-prod.01: ARM64_V8A=312451001\n"
    )
    parsed = MAIN._parse_list_patches_output(sample)
    assert len(parsed) == 4
    app_data = {
        "package": "com.twitter.android",
        "allowed_patch_prefixes": ["NewX:"],
        "allowed_patch_names": ["Disable Play Store updates"],
        "options_override": {},
    }
    assert MAIN._patches_cover_target_version(parsed, app_data, "12.45.1-prod.01") is True
    assert MAIN._patches_cover_target_version(parsed, app_data, "12.46.0-prod.01") is False


def test_resolve_force_compat_probes_bundle(tmp_path, monkeypatch):
    """Non-stable track skips --force when list-patches already covers target_ver."""
    cli = tmp_path / "morphe.jar"
    mpp = tmp_path / "patches.mpp"
    cli.write_bytes(b"jar")
    mpp.write_bytes(b"mpp")
    args = SimpleNamespace(
        cli=str(cli),
        patches=str(mpp),
        version_selection="Latest Recommended",
        patches_track="Custom Local",
        continue_on_error="false",
        keystore=None,
        ks_alias=None,
        ks_pass=None,
        signer=None,
    )
    app_data = {
        "package": "com.twitter.android",
        "allowed_patch_prefixes": ["NewX:"],
        "allowed_patch_names": ["Disable Play Store updates"],
        "options_override": {},
    }

    def fake_run(cmd, tag):
        out_path = cmd[cmd.index("--out") + 1]
        Path(out_path).write_text(
            "Index: 0\nName: NewX: Theme\nEnabled: true\n"
            "Compatible packages:\n\tPackage name: com.twitter.android\n"
            "\tCompatible versions:\n\t\t12.45.1-prod.01\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(MAIN, "run_java_tool", fake_run)
    assert MAIN._resolve_force_compat(args, app_data, "12.45.1-prod.01") is False
    assert MAIN._resolve_force_compat(args, app_data, "12.46.0-prod.01") is True

    args.version_selection = "Custom"
    assert MAIN._resolve_force_compat(args, app_data, "12.45.1-prod.01") is True


def test_build_patch_command_respects_force_compat_override(tmp_path):
    """Explicit force_compat overrides track-based --force heuristics."""
    args = SimpleNamespace(
        cli=str(tmp_path / "morphe.jar"),
        patches=str(tmp_path / "patches.mpp"),
        version_selection="Latest Recommended",
        patches_track="Custom Local",
        continue_on_error="false",
        keystore=None,
        ks_alias=None,
        ks_pass=None,
        signer=None,
    )
    cmd_no_force = MAIN.build_patch_command(
        args,
        {"strip": False},
        ("app.apk", "options.json", "out.apk"),
        "arm64-v8a",
        force_compat=False,
    )
    assert "--force" not in cmd_no_force

    cmd_forced = MAIN.build_patch_command(
        args,
        {"strip": False},
        ("app.apk", "options.json", "out.apk"),
        "arm64-v8a",
        force_compat=True,
    )
    assert "--force" in cmd_forced


def test_piko_twitter_newx_config_blocks_legacy_patches():
    """twitter-newx config must scope patches to NewX and exclude legacy 12.19.1 patches."""
    piko_cfg = json.loads(
        (REPO_ROOT / "ecosystem" / "piko.json").read_text(encoding="utf-8")
    )
    tw = piko_cfg["piko"]["apps"]["twitter-newx"]
    assert tw["allowed_patch_prefixes"] == ["NewX:"]
    assert "Disable Play Store updates" in tw["allowed_patch_names"]
    assert "Dynamic color" not in tw.get("options_override", {})
    assert "Handle custom twitter links" not in tw.get("options_override", {})


def _tiny_apk(version, package):
    """Builds a minimal binary-manifest APK archive for package gate tests."""
    strings = [
        "manifest",
        "package",
        package,
        "versionName",
        version,
        "android",
        "http://schemas.android.com/apk/res/android",
    ]
    encoded = [s.encode("utf-8") for s in strings]
    string_data = b""
    offsets = []
    for s, raw in zip(strings, encoded):
        offsets.append(len(string_data))
        string_data += bytes([len(s), len(raw)]) + raw + b"\x00"
    table_size = 28 + (4 * len(strings))
    strings_start = (table_size + 3) // 4 * 4
    chunk_size = (strings_start + len(string_data) + 3) // 4 * 4
    pool = struct.pack(
        "<HHIIIIII",
        0x0001,
        28,
        chunk_size,
        len(strings),
        0,
        0x0100,
        strings_start,
        0,
    )
    pool += b"".join(struct.pack("<I", off) for off in offsets)
    pool += b"\x00" * (strings_start - len(pool))
    pool += string_data + (b"\x00" * (chunk_size - strings_start - len(string_data)))

    attrs = struct.pack(
        "<IIIHBBI", 0xFFFFFFFF, 1, 0xFFFFFFFF, 8, 0, 0x03, 2
    ) + struct.pack("<IIIHBBI", 5, 3, 0xFFFFFFFF, 8, 0, 0x03, 4)
    ext = struct.pack("<IIHHHHHH", 0xFFFFFFFF, 0, 20, 20, 2, 0, 0, 0)
    elem = struct.pack(
        "<HHIII", 0x0102, 16, 16 + len(ext) + len(attrs), 1, 0xFFFFFFFF
    )
    total_manifest = 8 + len(pool) + len(elem) + len(ext) + len(attrs)
    manifest = (
        struct.pack("<HHI", 0x0003, 8, total_manifest)
        + pool
        + elem
        + ext
        + attrs
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as arc:
        arc.writestr("AndroidManifest.xml", manifest)
        arc.writestr("classes.dex", b"dex\n035\x00")
    return buf.getvalue()


def test_find_release_skips_android_tv_for_mobile_adguard(monkeypatch):
    """AdGuard mobile search must skip AdGuard (Android TV) and pick For Android."""
    html = (
        '<a class="fontBlack" href="/apk/adguard-software-limited/adguard-android-tv/'
        'adguard-android-tv-4-16-1-release/">AdGuard (Android TV) 4.16.1</a>'
        '<a class="fontBlack" href="/apk/adguard-software-limited/adguard/'
        'adguard-for-android-4-16-1-release/">AdGuard for Android 4.16.1</a>'
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.adguard.android",
        app_data={"search_term": "AdGuard for Android"},
        target_ver="4.16.1",
    )
    monkeypatch.setattr(
        scraper, "_safe_get", lambda _c, url: SimpleNamespace(url=url, text=html)
    )
    assert scraper._find_release(ctx) == (
        "https://www.apkmirror.com/apk/adguard-software-limited/adguard/"
        "adguard-for-android-4-16-1-release/"
    )


def test_find_release_keeps_android_tv_when_target_requests_tv(monkeypatch):
    """Android TV ecosystems and Amazon-dev mobile apps must keep matching."""
    scraper = object.__new__(TIER1.ApkmirrorScraper)

    tv_html = (
        '<a class="fontBlack" href="/apk/disney/disney-android-tv/'
        'disney-26-16-0-android-tv-release/">Disney+ (Android TV) 26.16.0</a>'
    )
    tv_ctx = SimpleNamespace(
        pkg="com.disney.disneyplus",
        app_data={"search_term": "Disney+", "apkm_include": ["android tv"]},
        target_ver="26.16.0",
    )
    monkeypatch.setattr(
        scraper, "_safe_get", lambda _c, url: SimpleNamespace(url=url, text=tv_html)
    )
    assert scraper._find_release(tv_ctx).endswith("disney-26-16-0-android-tv-release/")

    prime_html = (
        '<a class="fontBlack" href="/apk/amazon-mobile-llc/prime-video/'
        'prime-video-6-24-7-release/">Prime Video 6.24.7</a>'
    )
    prime_ctx = SimpleNamespace(
        pkg="com.amazon.amazonvideo.livingroom",
        app_data={"search_term": "Prime Video"},
        target_ver="6.24.7",
    )
    monkeypatch.setattr(
        scraper, "_safe_get", lambda _c, url: SimpleNamespace(url=url, text=prime_html)
    )
    assert scraper._find_release(prime_ctx).endswith("prime-video-6-24-7-release/")


def test_scrape_prefers_exact_version_code_across_candidates(tmp_path, monkeypatch):
    """When two releases match version, exact version_code wins without bad download."""
    search_html = (
        '<a class="fontBlack" href="/apk/dev/app-alt/app-alt-4-16-1-release/">'
        "App Alt 4.16.1</a>"
        '<a class="fontBlack" href="/apk/dev/app/app-4-16-1-release/">'
        "App 4.16.1</a>"
    )
    rel_alt_html = (
        '<div class="variants-table"><div class="table-row">'
        '<a class="accent_color" href="/apk/dev/app-alt/app-alt-4-16-1-release/v1/">4.16.1</a>'
        " arm64-v8a 42421002 nodpi</div></div>"
    )
    rel_ok_html = (
        '<div class="variants-table"><div class="table-row">'
        '<a class="accent_color" href="/apk/dev/app/app-4-16-1-release/v1/">4.16.1</a>'
        " arm64-v8a 42421001 nodpi</div></div>"
    )

    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.example.app",
        app_data={"search_term": "App", "version_codes": {"arm64-v8a": "42421001"}},
        target_ver="4.16.1",
        arch="arm64-v8a",
        out_dir=str(tmp_path),
    )
    fetched = []

    def fake_get(_c, url):
        fetched.append(url)
        if "post_type=app_release" in url:
            return SimpleNamespace(url=url, text=search_html)
        if "/app-alt/" in url:
            return SimpleNamespace(url=url, text=rel_alt_html)
        return SimpleNamespace(url=url, text=rel_ok_html)

    downloaded_from = []

    def fake_process(_c, var_url, _is_bundle):
        downloaded_from.append(var_url)
        out = tmp_path / "good.apk"
        out.write_bytes(_tiny_apk("4.16.1", "com.example.app"))
        return str(out)

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    monkeypatch.setattr(scraper, "_process_variant_page", fake_process)

    result = scraper.scrape(ctx)
    assert result == str(tmp_path / "good.apk")
    assert len(downloaded_from) == 1
    assert "/app/" in downloaded_from[0]
    assert fetched.count("https://www.apkmirror.com/apk/dev/app-alt/app-alt-4-16-1-release/") == 1


def test_scrape_rejects_wrong_package_and_uses_next_candidate(tmp_path, monkeypatch):
    """An APK with wrong manifest package is deleted so the next release is tried."""
    search_html = (
        '<a class="fontBlack" href="/apk/other/sparkle/sparkle-2-3-1-release/">'
        "Sparkle TV 2.3.1</a>"
        '<a class="fontBlack" href="/apk/real/playz/playz-tv-2-3-1-release/">'
        "PlayZ TV 2.3.1</a>"
    )
    row_html = (
        '<div class="variants-table"><div class="table-row">'
        '<a class="accent_color" href="/apk/v/1/">v1</a> arm64-v8a nodpi</div></div>'
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.playz.tv",
        app_data={"search_term": "OtherName"},
        target_ver="2.3.1",
        arch="arm64-v8a",
        out_dir=str(tmp_path),
    )
    monkeypatch.setattr(
        scraper,
        "_safe_get",
        lambda _c, url: SimpleNamespace(
            url=url, text=search_html if "post_type=app_release" in url else row_html
        ),
    )
    attempts = {"n": 0}

    def fake_process(c, _var_url, _is_bundle):
        attempts["n"] += 1
        out = tmp_path / f"cand-{attempts['n']}.apk"
        pkg = "hede.sparkle" if attempts["n"] == 1 else "com.playz.tv"
        out.write_bytes(_tiny_apk("2.3.1", pkg))
        c.source_url = f"https://www.apkmirror.com/cand/{attempts['n']}"
        c.original_name = out.name
        return str(out)

    monkeypatch.setattr(scraper, "_process_variant_page", fake_process)
    result = scraper.scrape(ctx)
    assert result == str(tmp_path / "cand-2.apk")
    assert not (tmp_path / "cand-1.apk").exists()
    assert not getattr(ctx, "failure_reason", "")


def test_scrape_rejects_corrupt_non_zip_and_clears_button_error(
    tmp_path, monkeypatch
):
    """Non-ZIP downloads fall through; direct-button failures stay accurate."""
    search_html = (
        '<a class="fontBlack" href="/apk/dev/one/one-1-0-release/">One 1.0</a>'
        '<a class="fontBlack" href="/apk/dev/two/two-1-0-release/">Two 1.0</a>'
    )
    row_html = (
        '<div class="variants-table"><div class="table-row">'
        '<a class="accent_color" href="/apk/v/1/">v1</a> arm64-v8a nodpi</div></div>'
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.example.two",
        app_data={"search_term": "One"},
        target_ver="1.0",
        arch="arm64-v8a",
        out_dir=str(tmp_path),
    )
    monkeypatch.setattr(
        scraper,
        "_safe_get",
        lambda _c, url: SimpleNamespace(
            url=url, text=search_html if "post_type=app_release" in url else row_html
        ),
    )
    calls = {"n": 0}

    def fake_process(_c, _var_url, _is_bundle):
        calls["n"] += 1
        out = tmp_path / f"dl-{calls['n']}.apk"
        if calls["n"] == 1:
            out.write_bytes(b"<html>WAF page</html>")
        else:
            out.write_bytes(_tiny_apk("1.0", "com.example.two"))
        return str(out)

    monkeypatch.setattr(scraper, "_process_variant_page", fake_process)
    assert scraper.scrape(ctx) == str(tmp_path / "dl-2.apk")
    assert not (tmp_path / "dl-1.apk").exists()
    assert not getattr(ctx, "failure_reason", "")

    btn_html = '<a class="downloadButton" href="/apk/dev/two/dl/">Download</a>'
    btn_search = '<a class="fontBlack" href="/apk/dev/two/two-1-0-release/">Two 1.0</a>'
    ctx_btn = SimpleNamespace(
        pkg="com.example.two",
        app_data={"search_term": "Two"},
        target_ver="1.0",
        arch="arm64-v8a",
        out_dir=str(tmp_path),
    )
    monkeypatch.setattr(
        scraper,
        "_safe_get",
        lambda _c, url: SimpleNamespace(
            url=url, text=btn_search if "post_type=app_release" in url else btn_html
        ),
    )
    monkeypatch.setattr(scraper, "_process_variant_page", lambda *_a: None)
    assert scraper.scrape(ctx_btn) is None
    assert "button missing" not in ctx_btn.failure_reason


def test_edition_rules_respect_underscores_and_auto_app_names():
    """Underscore packages allow lite editions; auto words don't falsely exclude."""
    has_excluded = TIER1._has_excluded_edition
    assert not has_excluded(
        "/apk/dev/app-lite/app-lite-1-0-release/",
        "App Lite 1.0",
        "com.example.app_lite 1.0",
    )
    assert not has_excluded(
        "/apk/dev/auto-backup/auto-backup-1-0-release/",
        "Auto Backup 1.0",
        "com.example.backup 1.0",
    )
    assert has_excluded(
        "/apk/dev/maps-android-auto/maps-android-auto-1-0-release/",
        "Maps (Android Auto) 1.0",
        "com.autodesk.app 1.0",
    )
    assert not has_excluded(
        "/apk/dev/app-android-tv/app-1-0-android-tv-release/",
        "Example (Android TV) 1.0",
        "com.example.tv.app 1.0",
    )
    assert (
        TIER1._release_name_penalty(
            "/apk/dev/dl/dl-1-0-release/", "Download Activity 1.0", "Ad TV"
        )
        == 1
    )


def test_scrape_prefers_deferred_stable_over_beta_with_exact_ver_code(
    tmp_path, monkeypatch
):
    """Deferred plain stable release beats a beta carrying the exact ver_code."""
    search_html = (
        '<a class="fontBlack" href="/apk/dev/app/app-1-0-beta-release/">'
        "App 1.0-BETA</a>"
        '<a class="fontBlack" href="/apk/dev/app/app-1-0-release/">'
        "App 1.0</a>"
    )
    stable_html = (
        '<div class="variants-table"><div class="table-row">'
        '<a class="accent_color" href="/apk/dev/app/app-1-0-release/s1/">1.0</a>'
        " arm64-v8a 42421099 nodpi</div></div>"
    )
    beta_html = (
        '<div class="variants-table"><div class="table-row">'
        '<a class="accent_color" href="/apk/dev/app/app-1-0-beta-release/b1/">1.0</a>'
        " arm64-v8a 42421001 nodpi</div></div>"
    )

    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="com.example.app",
        app_data={"search_term": "App", "version_codes": {"arm64-v8a": "42421001"}},
        target_ver="1.0",
        arch="arm64-v8a",
        out_dir=str(tmp_path),
    )

    def fake_get(_c, url):
        if "post_type=app_release" in url:
            return SimpleNamespace(url=url, text=search_html)
        if "-beta-release" in url:
            return SimpleNamespace(url=url, text=beta_html)
        return SimpleNamespace(url=url, text=stable_html)

    downloaded_from = []

    def fake_process(_c, var_url, _is_bundle):
        downloaded_from.append(var_url)
        out = tmp_path / "stable.apk"
        out.write_bytes(_tiny_apk("1.0", "com.example.app"))
        return str(out)

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    monkeypatch.setattr(scraper, "_process_variant_page", fake_process)

    assert scraper.scrape(ctx) == str(tmp_path / "stable.apk")
    assert len(downloaded_from) == 1
    assert "-beta-release" not in downloaded_from[0]


def test_finalize_download_rejects_wrong_package(tmp_path, monkeypatch):
    """main._finalize_download discards wrong-package or non-ZIP downloads."""
    bad = tmp_path / "wrong.apk"
    bad.write_bytes(_tiny_apk("4.16.1", "hede.sparkle"))
    ctx = SimpleNamespace(
        pkg="com.playz.tv",
        original_name="wrong.apk",
        source_name="APKMirror",
        source_url="https://www.apkmirror.com/apk/x/",
        failure_reason="",
        failure_transient=True,
    )
    assert MAIN._finalize_download(ctx, str(bad)) is None
    assert not bad.exists()
    assert ctx.original_name == ""
    assert ctx.source_name == ""
    assert ctx.source_url == ""
    assert "!= com.playz.tv" in ctx.failure_reason
    assert ctx.failure_transient is False

    raw = tmp_path / "notzip.apk"
    raw.write_bytes(b"corrupt")
    monkeypatch.setattr(MAIN, "process_downloaded_file", lambda path: path)
    assert MAIN._finalize_download(ctx, str(raw)) is None
    assert "valid ZIP/APK container" in ctx.failure_reason
    assert ctx.failure_transient is True


def test_apkmirror_cancels_before_download_on_build_mismatch(tmp_path, monkeypatch):
    """Conflicting build numbers are rejected before opening or downloading pages."""
    old_slug = "smart-launcher-6-%e2%80%a7-home-screen-6-6-build-026-release"
    search_html = (
        f'<a class="fontBlack" href="/apk/smart-launcher-team/smart-launcher/{old_slug}/">'
        "Smart Launcher 6 ‧ Home Screen 6.6 build 026</a>"
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx = SimpleNamespace(
        pkg="ginlemon.flowerfree",
        app_data={"search_term": "Smart Launcher", "stable": ["6.6 build 030"]},
        target_ver="6.6_build_030",
        arch="arm64-v8a",
        out_dir=str(tmp_path),
    )
    fetched = []

    def fake_get(_c, url):
        fetched.append(url)
        return SimpleNamespace(url=url, text=search_html)

    monkeypatch.setattr(scraper, "_safe_get", fake_get)
    monkeypatch.setattr(
        scraper,
        "_process_variant_page",
        lambda *_a: pytest.fail("should cancel before downloading"),
    )

    assert scraper.scrape(ctx) is None
    assert fetched and all("post_type=app_release" in u for u in fetched)
    assert ctx.failure_reason == "APKMirror release 6.6_build_030 not found"
    assert ctx.failure_transient is False


def test_apkmirror_cancels_on_page_or_row_mismatch_and_ranks_exact_build(
    tmp_path, monkeypatch
):
    """Mismatched page headers or variant rows cancel download; exact build is priority 0."""
    scraper = object.__new__(TIER1.ApkmirrorScraper)

    ambiguous_search = (
        '<a class="fontBlack" href="/apk/dev/sl/sl-6-6-release/">Smart Launcher 6 6.6</a>'
    )
    wrong_page = (
        "<html><head><title>Smart Launcher 6.6 build 026</title></head>"
        "<body><h1>Smart Launcher 6.6 build 026</h1>"
        '<div class="variants-table"><div class="table-row">'
        '<a class="accent_color" href="/apk/dev/sl/v1/">6.6</a> arm64-v8a nodpi'
        "</div></div></body></html>"
    )
    ctx_hdr = SimpleNamespace(
        pkg="ginlemon.flowerfree",
        app_data={"search_term": "Smart Launcher", "stable": ["6.6 build 030"]},
        target_ver="6.6_build_030",
        arch="arm64-v8a",
        out_dir=str(tmp_path / "hdr"),
    )
    monkeypatch.setattr(
        scraper,
        "_safe_get",
        lambda _c, url: SimpleNamespace(
            url=url,
            text=ambiguous_search if "post_type=app_release" in url else wrong_page,
        ),
    )
    monkeypatch.setattr(
        scraper,
        "_process_variant_page",
        lambda *_a: pytest.fail("should reject wrong header before variant download"),
    )
    assert scraper.scrape(ctx_hdr) is None
    assert ctx_hdr.failure_transient is False

    # Variant row URL mentioning build-026 cancels without calling _process_variant_page.
    clean_page = (
        "<html><body><h1>Smart Launcher 6 6.6</h1>"
        '<div class="variants-table"><div class="table-row">'
        '<a class="accent_color" href="/apk/dev/sl/sl-6-6-release/'
        'sl-6-6-build-026-arm64-download/">6.6</a> arm64-v8a nodpi'
        "</div></div></body></html>"
    )
    monkeypatch.setattr(
        scraper,
        "_safe_get",
        lambda _c, url: SimpleNamespace(
            url=url,
            text=ambiguous_search if "post_type=app_release" in url else clean_page,
        ),
    )
    assert scraper.scrape(ctx_hdr) is None

    # Exact matching build receives priority 0 (not demoted to beta fallback).
    exact_search = (
        '<a class="fontBlack" href="/apk/dev/sl/sl-6-6-build-026-release/">'
        "Smart Launcher 6 6.6 build 026</a>"
        '<a class="fontBlack" href="/apk/dev/sl/sl-6-6-build-030-release/">'
        "Smart Launcher 6 6.6 build 030</a>"
    )
    spec = TIER1._parse_version_spec("6.6_build_030")
    assert TIER1._release_priority(
        "/apk/dev/sl/sl-6-6-build-030-release/",
        "Smart Launcher 6 6.6 build 030",
        spec.base_ver,
        spec=spec,
    ) == 0
    ctx_exact = SimpleNamespace(
        pkg="ginlemon.flowerfree",
        app_data={"search_term": "Smart Launcher", "stable": ["6.6 build 030"]},
        target_ver="6.6_build_030",
    )
    queries_seen = []

    def exact_get(_c, url):
        queries_seen.append(url)
        return SimpleNamespace(url=url, text=exact_search)

    monkeypatch.setattr(scraper, "_safe_get", exact_get)
    assert scraper._find_release(ctx_exact).endswith("sl-6-6-build-030-release/")
    assert len(queries_seen) == 1


def test_apkmirror_rejects_post_download_version_mismatch_and_rev_conflict(
    tmp_path, monkeypatch
):
    """Post-download manifest checks catch wrong versions even when page labels omit them."""
    search_html = (
        '<a class="fontBlack" href="/apk/dev/app/app-2026-11-10188-release/">'
        "App 2026.11-10188</a>"
        '<a class="fontBlack" href="/apk/dev/app/app-2026-11-10189-release/">'
        "App 2026.11-10189</a>"
    )
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    ctx_rev = SimpleNamespace(
        pkg="dk.tv2.app",
        app_data={"search_term": "App"},
        target_ver="2026.11-10189:RELEASE",
    )
    monkeypatch.setattr(
        scraper,
        "_safe_get",
        lambda _c, url: SimpleNamespace(url=url, text=search_html),
    )
    assert scraper._find_release(ctx_rev).endswith("app-2026-11-10189-release/")

    sl_search = (
        '<a class="fontBlack" href="/apk/dev/sl/sl-6-6-release/">Smart Launcher 6 6.6</a>'
    )
    sl_rows = (
        '<div class="variants-table"><div class="table-row">'
        '<a class="accent_color" href="/apk/dev/sl/v1/">v1</a> arm64-v8a nodpi'
        "</div></div>"
    )
    ctx_bad = SimpleNamespace(
        pkg="ginlemon.flowerfree",
        app_data={"search_term": "Smart Launcher", "stable": ["6.6 build 030"]},
        target_ver="6.6_build_030",
        arch="arm64-v8a",
        out_dir=str(tmp_path),
    )
    monkeypatch.setattr(
        scraper,
        "_safe_get",
        lambda _c, url: SimpleNamespace(
            url=url,
            text=sl_search if "post_type=app_release" in url else sl_rows,
        ),
    )

    def fake_wrong_ver(c, _var_url, _is_bundle):
        out = tmp_path / "wrong-ver.apk"
        out.write_bytes(_tiny_apk("6.6 build 026", "ginlemon.flowerfree"))
        c.source_url = "https://www.apkmirror.com/wrong"
        c.original_name = out.name
        return str(out)

    monkeypatch.setattr(scraper, "_process_variant_page", fake_wrong_ver)
    assert scraper.scrape(ctx_bad) is None
    assert not (tmp_path / "wrong-ver.apk").exists()
    assert "6.6 build 026" in ctx_bad.failure_reason
    assert ctx_bad.failure_transient is False


def test_finalize_download_rejects_wrong_version_and_continues_fallback(
    tmp_path, monkeypatch
):
    """main._finalize_download discards wrong version and download_apk falls back cleanly."""
    bad = tmp_path / "wrong-ver.apk"
    bad.write_bytes(_tiny_apk("6.6 build 026", "ginlemon.flowerfree"))
    ctx = SimpleNamespace(
        pkg="ginlemon.flowerfree",
        app_data={"package": "ginlemon.flowerfree", "stable": ["6.6 build 030"]},
        target_ver="6.6_build_030",
        original_name="wrong-ver.apk",
        source_name="APKMirror",
        source_url="https://www.apkmirror.com/apk/x/",
        failure_reason="",
        failure_transient=True,
    )
    assert MAIN._finalize_download(ctx, str(bad)) is None
    assert not bad.exists()
    assert "6.6 build 026" in ctx.failure_reason
    assert ctx.failure_transient is False

    good_dir = tmp_path / "dl"

    def _scraper_cls(apk_ver, filename):
        class _FakeScraper:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def scrape(self, s_ctx):
                """Writes a stub APK with the configured version."""
                p = Path(s_ctx.pkg_dir) / filename
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(_tiny_apk(apk_ver, "ginlemon.flowerfree"))
                return str(p)

        return _FakeScraper

    monkeypatch.setitem(
        MAIN.AVAILABLE_SCRAPERS,
        "apkmirror",
        _scraper_cls("6.6 build 026", "bad.apk"),
    )
    monkeypatch.setitem(
        MAIN.AVAILABLE_SCRAPERS,
        "google_play",
        _scraper_cls("6.6 build 030", "good.apk"),
    )
    for disabled in ("direct", "github", "huggingface", "archive", "apkpure"):
        monkeypatch.setitem(
            MAIN.AVAILABLE_SCRAPERS,
            disabled,
            type("_Skip", (), {
                "__enter__": lambda self: self,
                "__exit__": lambda self, *a: False,
                "scrape": lambda self, _c: None,
            }),
        )

    dl_ctx = MAIN.Context(
        scraper=None,
        app_data={"package": "ginlemon.flowerfree", "stable": ["6.6 build 030"]},
        target_ver="6.6_build_030",
        arch="arm64-v8a",
        out_dir=str(good_dir),
        limiter=MAIN.RateLimiter(delay=0.0),
    )
    args = SimpleNamespace(download_source="default")
    final_path = MAIN.download_apk(dl_ctx, args)
    assert final_path is not None
    assert MAIN.read_manifest_info(final_path).version_name == "6.6 build 030"
    assert not Path(dl_ctx.pkg_dir, "bad.apk").exists()


def test_apkmirror_handles_v_prefixes_strict_builds_and_missing_row_href(
    monkeypatch,
):
    """v-prefixed versions match unprefixed APKMirror pages; build numbers stay exact."""
    scraper = object.__new__(TIER1.ApkmirrorScraper)
    rise_html = (
        '<a class="fontBlack" href="/apk/rise/rise-sleep/rise-sleep-1-79-5-release/">'
        "RISE 1.79.5</a>"
    )
    rise_ctx = SimpleNamespace(
        pkg="com.risescience.risesleeptracker",
        app_data={"search_term": "RISE"},
        target_ver="Android_V1.79.5",
    )
    monkeypatch.setattr(
        scraper, "_safe_get", lambda _c, url: SimpleNamespace(url=url, text=rise_html)
    )
    assert scraper._find_release(rise_ctx).endswith("rise-sleep-1-79-5-release/")

    fddb_html = (
        '<a class="fontBlack" href="/apk/fddb/fddb/fddb-7-9-0-build-1-release/">'
        "FDDB 7.9.0 Build 1</a>"
    )
    fddb_ctx = SimpleNamespace(
        pkg="com.fddb",
        app_data={"search_term": "FDDB"},
        target_ver="v7.9.0-Build-1-gms-release",
    )
    monkeypatch.setattr(
        scraper, "_safe_get", lambda _c, url: SimpleNamespace(url=url, text=fddb_html)
    )
    assert scraper._find_release(fddb_ctx).endswith("fddb-7-9-0-build-1-release/")

    # Trailing 4-digit year after build-030 must not match target build 2026.
    spec_2026 = TIER1._parse_version_spec("1.0_build_2026")
    assert not TIER1._matches_version_qualifiers(
        "/apk/dev/app/app-1-0-build-030-2026-release/",
        "App 1.0 build 030 2026",
        spec_2026,
    )

    # Row with <a class="accent_color"> missing href must return None without KeyError.
    no_href_row = BeautifulSoup(
        '<div class="table-row"><a class="accent_color">6.6</a> arm64-v8a</div>',
        "html.parser",
    ).div
    assert (
        scraper._extract_row(
            SimpleNamespace(app_data={}, arch="arm64-v8a"),
            no_href_row,
            {"pass_idx": 1, "force_b": False, "ver_code": ""},
        )
        is None
    )

    # Revision-suffixed page putting version only in <title> must stay valid.
    title_only_soup = BeautifulSoup(
        "<html><head><title>TV 2 2026.11-10189</title></head>"
        "<body><h1>TV 2 News</h1></body></html>",
        "html.parser",
    )
    rev_ctx = SimpleNamespace(
        pkg="dk.tv2.app",
        app_data={"search_term": "TV 2"},
        target_ver="2026.11-10189:RELEASE",
    )
    rev_url = "https://www.apkmirror.com/apk/tv2/tv2-2026-11-10189-release/"
    assert TIER1.ApkmirrorScraper._is_valid_release_page(
        rev_ctx, title_only_soup, rev_url, rev_url
    )

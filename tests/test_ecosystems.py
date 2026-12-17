"""Wiring tests for hand-added ecosystem configs.

These assert the ecosystem JSON, TOML toggles, patcher workflows,
and repo_map entries agree for ecosystems whose identity was
corrected or added by hand.
"""


from __future__ import annotations

import importlib.util
import json
import tomllib
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]

def _load_module(name, relative_path):
    """Loads a repository module by file path, avoiding static imports."""
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


AUTO_CONFIG = _load_module(
    "builder_auto_update_config_eco", ".github/scripts/auto_update_config.py"
)


def test_awtmods_adguard_uses_android_name_not_vpn_label():
    """AWTMODS AdGuard targets com.adguard.android, not the VPN app.

    Upstream's patches-list mislabels the package as "AdGuard VPN";
    the config key, search term, TOML toggle, and workflow input must
    all use the AdGuard for Android identity instead.
    """
    eco = json.loads(
        (REPO_ROOT / "ecosystem/AWTMODS.json").read_text(encoding="utf-8")
    )["AWTMODS"]["apps"]
    assert "adguard-vpn" not in eco
    assert eco["adguard"]["package"] == "com.adguard.android"
    assert eco["adguard"]["search_term"] == "AdGuard for Android"
    toml_text = (REPO_ROOT / "config/apps-AWTMODS.toml").read_text(
        encoding="utf-8"
    )
    assert '"adguard" = true' in toml_text
    workflow = (
        REPO_ROOT / ".github/workflows/AWTMODS-patcher.yml"
    ).read_text(encoding="utf-8")
    assert "app_adguard:" in workflow
    assert "adguard-vpn" not in workflow
    assert "adguard_vpn" not in workflow


def test_bettercord_discord_keeps_account_risk_patches_disabled():
    """Bettercord mirrors its patches-list; Account Risk patches stay off.

    Upstream categorizes six patches as "Account Risk (Use at own
    risk)"; every one must remain explicitly disabled in the config
    so a future auto-update cannot silently enable them.
    """
    eco = json.loads(
        (REPO_ROOT / "ecosystem/Bettercord.json").read_text(encoding="utf-8")
    )["Bettercord"]["apps"]
    assert list(eco) == ["discord"]
    app = eco["discord"]
    assert app["package"] == "com.discord"
    assert app["search_term"] == "Discord"
    assert app["stable"] and all(
        isinstance(value, str) and value for value in app["stable"]
    )
    assert set(app["version_codes"]) == {
        "arm64-v8a",
        "armeabi-v7a",
        "x86_64",
        "x86",
    }
    assert all(value.isdecimal() for value in app["version_codes"].values())
    assert app["force_bundle"] is True
    for name in (
        "Complete Quests automatically",
        "Complete badges automatically",
        "Delete without a trace",
        'Edit without "(edited)"',
        "Fast delete channels",
    ):
        assert app["options_override"][name]["enabled"] is False, name
        assert "_upstream_default" not in app["options_override"][name], name
    # Upstream renamed "Platform spoof" to "Platform & device spoof";
    # either spelling must stay explicitly disabled. If both names
    # vanish (another rename or removal), this fails so the new
    # spelling can be reviewed and added here.
    spoof_entry = app["options_override"].get(
        "Platform & device spoof"
    ) or app["options_override"].get("Platform spoof")
    assert spoof_entry is not None
    assert spoof_entry["enabled"] is False
    assert "_upstream_default" not in spoof_entry
    toml_apps = tomllib.loads(
        (REPO_ROOT / "config/apps-Bettercord.toml").read_text(
            encoding="utf-8"
        )
    )["apps"]
    assert set(toml_apps) == set(eco)
    workflow = (
        REPO_ROOT / ".github/workflows/Bettercord-patcher.yml"
    ).read_text(encoding="utf-8")
    assert "app_discord:" in workflow
    assert 'LIST="$LIST,discord"' in workflow
    assert 'repo_url: "Kevz-ozz/Bettercord-Patches"' in workflow
    repo_map = json.loads(
        (REPO_ROOT / "repo_map.json").read_text(encoding="utf-8")
    )
    assert repo_map["Bettercord"]["repo_url"] == "Kevz-ozz/Bettercord-Patches"


def test_fyfix_ecosystems_match_patches_list_wiring():
    """fyfixCOM configs, TOMLs, workflows, and repo_map entries agree."""
    repo_map = json.loads(
        (REPO_ROOT / "repo_map.json").read_text(encoding="utf-8")
    )
    expectations = {
        "fyfixCOM-vidio": "fyfixCOM/vidio-morphe-patches",
        "fyfixCOM-fyfix": "fyfixCOM/fyfix-patches",
    }
    for eco, repo_url in expectations.items():
        apps = json.loads(
            (REPO_ROOT / f"ecosystem/{eco}.json").read_text(encoding="utf-8")
        )[eco]["apps"]
        assert apps
        for app in apps.values():
            assert app["package"] and app["search_term"] and app["stable"]
            for value in (app.get("version_codes") or {}).values():
                assert str(value).isdecimal()
            for entry in (app.get("options_override") or {}).values():
                assert "_upstream_default" not in entry
        toml_apps = tomllib.loads(
            (REPO_ROOT / f"config/apps-{eco}.toml").read_text(
                encoding="utf-8"
            )
        )["apps"]
        assert set(toml_apps) == set(apps)
        workflow = (
            REPO_ROOT / f".github/workflows/{eco}-patcher.yml"
        ).read_text(encoding="utf-8")
        assert f'repo_url: "{repo_url}"' in workflow
        assert repo_map[eco]["repo_url"] == repo_url

    vidio_apps = json.loads(
        (REPO_ROOT / "ecosystem/fyfixCOM-vidio.json").read_text(
            encoding="utf-8"
        )
    )["fyfixCOM-vidio"]["apps"]
    assert vidio_apps["vidio"]["package"] == "com.vidio.android"
    assert vidio_apps["vidio"]["force_bundle"] is True
    vidio_workflow = (
        REPO_ROOT / ".github/workflows/fyfixCOM-vidio-patcher.yml"
    ).read_text(encoding="utf-8")
    assert "app_vidio:" in vidio_workflow
    assert 'LIST="$LIST,vidio"' in vidio_workflow
    assert 'custom_patch_filename: "fyfixcom-vidio-custom.mpp"' in vidio_workflow

    fyfix_apps = json.loads(
        (REPO_ROOT / "ecosystem/fyfixCOM-fyfix.json").read_text(
            encoding="utf-8"
        )
    )["fyfixCOM-fyfix"]["apps"]
    assert fyfix_apps["telegram"]["package"] == "org.telegram.messenger.web"
    assert fyfix_apps["plus-messenger"]["package"] == "org.telegram.plus"
    assert (
        fyfix_apps["x-plore-file-manager"]["options_override"][
            "GmsCore support"
        ]
        == {"enabled": False}
    )
    fyfix_workflow = (
        REPO_ROOT / ".github/workflows/fyfixCOM-fyfix-patcher.yml"
    ).read_text(encoding="utf-8")
    assert "apps_to_patch:" in fyfix_workflow
    assert 'ECO_NAME: "fyfixCOM-fyfix"' in fyfix_workflow
    assert 'custom_patch_filename: "fyfixcom-fyfix-custom.mpp"' in fyfix_workflow


def test_haigh_space_matches_patches_list_wiring():
    """HaiGH-Space config, TOML, workflow, and repo_map entries agree.

    The ecosystem mirrors HaiGH-Space/morphe-patches; with more apps
    than the checkbox limit the workflow must be the text-input style
    driven by config/apps-HaiGH-Space.toml.
    """
    eco_name = "HaiGH-Space"
    repo_map = json.loads(
        (REPO_ROOT / "repo_map.json").read_text(encoding="utf-8")
    )
    assert repo_map[eco_name]["repo_url"] == "HaiGH-Space/morphe-patches"

    apps = json.loads(
        (REPO_ROOT / f"ecosystem/{eco_name}.json").read_text(encoding="utf-8")
    )[eco_name]["apps"]
    assert apps
    for app in apps.values():
        assert app["package"] and app["search_term"] and app["stable"]
        assert all(
            isinstance(value, str) and value for value in app["stable"]
        )
        for value in (app.get("version_codes") or {}).values():
            assert str(value).isdecimal()
        for entry in (app.get("options_override") or {}).values():
            assert "_upstream_default" not in entry
    assert apps["duolingo"]["package"] == "com.duolingo"
    assert apps["wps-office"]["package"] == "cn.wps.moffice_eng"
    assert apps["locus-map"]["package"] == "menion.android.locus"
    assert apps["maps-me"]["package"] == "com.mapswithme.maps.pro"

    toml_apps = tomllib.loads(
        (REPO_ROOT / f"config/apps-{eco_name}.toml").read_text(
            encoding="utf-8"
        )
    )["apps"]
    assert set(toml_apps) == set(apps)

    workflow = (
        REPO_ROOT / f".github/workflows/{eco_name}-patcher.yml"
    ).read_text(encoding="utf-8")
    assert "apps_to_patch:" in workflow
    assert 'ECO_NAME: "HaiGH-Space"' in workflow
    assert 'ecosystem: "HaiGH-Space"' in workflow
    assert 'repo_url: "HaiGH-Space/morphe-patches"' in workflow
    assert 'custom_patch_filename: "haigh-space-custom.mpp"' in workflow
    assert 'release_tag_prefix: "HaiGH-Space"' in workflow

    defaults = json.loads(
        (REPO_ROOT / ".github/scripts/upstream-defaults.json").read_text(
            encoding="utf-8"
        )
    )
    assert any(key.startswith("HaiGH-Space/") for key in defaults)


def test_kasimeka_replaces_archived_akash_sriram():
    """kasimeka replaces the archived Akash-Sriram ecosystem wholesale.

    The archived repo's files are gone (config, TOML, workflow,
    repo_map, and upstream-defaults state), the new ecosystem mirrors
    its patches-list, and the workflow keeps Akash-Sriram's camera
    emoji and universal-arch default.
    """
    repo_map = json.loads(
        (REPO_ROOT / "repo_map.json").read_text(encoding="utf-8")
    )
    assert "Akash-Sriram" not in repo_map
    assert repo_map["kasimeka"]["repo_url"] == "kasimeka/morphe-patches"
    for relative in (
        "ecosystem/Akash-Sriram.json",
        "config/apps-Akash-Sriram.toml",
        ".github/workflows/Akash-Sriram-patcher.yml",
    ):
        assert not (REPO_ROOT / relative).exists(), relative
    state = json.loads(
        (REPO_ROOT / ".github/scripts/upstream-defaults.json").read_text(
            encoding="utf-8"
        )
    )
    assert not any(key.startswith("Akash-Sriram/") for key in state)

    apps = json.loads(
        (REPO_ROOT / "ecosystem/kasimeka.json").read_text(encoding="utf-8")
    )["kasimeka"]["apps"]
    assert apps["busuu"]["package"] == "com.busuu.android.enc"
    assert apps["busuu"]["stable"] == ["32.44.1(1717099)"]
    assert apps["google-photos"]["package"] == (
        "com.google.android.apps.photos"
    )
    assert apps["google-photos"]["stable"] == ["8.3.0.1032258758"]
    assert apps["google-photos"]["options_override"] == {
        "Custom branding": {"enabled": False},
        "Timeline folder filter": {"enabled": False},
    }
    for entry in (
        entry
        for app in apps.values()
        for entry in app.get("options_override", {}).values()
    ):
        assert "_upstream_default" not in entry

    toml_apps = tomllib.loads(
        (REPO_ROOT / "config/apps-kasimeka.toml").read_text(encoding="utf-8")
    )["apps"]
    assert set(toml_apps) == set(apps)
    workflow = (
        REPO_ROOT / ".github/workflows/kasimeka-patcher.yml"
    ).read_text(encoding="utf-8")
    assert workflow.startswith("---\nname: 📸 kasimeka Ecosystem Patcher")
    assert "app_busuu:" in workflow
    assert "app_google_photos:" in workflow
    assert 'LIST="$LIST,busuu"' in workflow
    assert 'LIST="$LIST,google-photos"' in workflow
    assert "default: 'universal'" in workflow
    assert 'ecosystem: "kasimeka"' in workflow
    assert 'repo_url: "kasimeka/morphe-patches"' in workflow
    assert 'custom_patch_filename: "kasimeka-custom.mpp"' in workflow


def test_parse_experimental_url_expands_dev_branch():
    """The experimental branch expands against the primary repo URL."""
    assert AUTO_CONFIG._parse_experimental_url({
        "repo_url": "MorpheApp/morphe-patches",
        "experimental_branch": "dev",
    }) == (
        "https://raw.githubusercontent.com/MorpheApp/"
        "morphe-patches/dev/patches-list.json"
    )
    assert AUTO_CONFIG._parse_experimental_url(
        {"repo_url": "MorpheApp/morphe-patches"}
    ) is None
    assert AUTO_CONFIG._parse_experimental_url({}) is None
    # An explicit null file_path falls back to the default filename.
    assert AUTO_CONFIG._parse_experimental_url({
        "repo_url": "MorpheApp/morphe-patches",
        "experimental_branch": "dev",
        "file_path": None,
    }) == (
        "https://raw.githubusercontent.com/MorpheApp/"
        "morphe-patches/dev/patches-list.json"
    )
    # Unsafe branch names are rejected, never interpolated raw.
    for unsafe in (
        "dev branch",
        "../dev",
        "dev/../main",
        "dev?x=1",
        "dev#frag",
        "dev\\x",
        "dev%2f..",
        "foo//bar",
        "./dev",
        "dev\x01x",
    ):
        assert AUTO_CONFIG._parse_experimental_url({
            "repo_url": "MorpheApp/morphe-patches",
            "experimental_branch": unsafe,
        }) is None
    # Non-string branch values are ignored, never str()-coerced.
    for unsafe in (True, 123):
        assert AUTO_CONFIG._parse_experimental_url({
            "repo_url": "MorpheApp/morphe-patches",
            "experimental_branch": unsafe,
        }) is None
    # A non-string file_path falls back to the default filename.
    assert AUTO_CONFIG._parse_experimental_url({
        "repo_url": "MorpheApp/morphe-patches",
        "experimental_branch": "dev",
        "file_path": 123,
    }) == (
        "https://raw.githubusercontent.com/MorpheApp/"
        "morphe-patches/dev/patches-list.json"
    )
    # Non-string repo_url values are ignored, never str()-coerced.
    for unsafe_repo in (True, 123):
        assert AUTO_CONFIG._parse_experimental_url({
            "repo_url": unsafe_repo,
            "experimental_branch": "dev",
        }) is None
    # Unsafe file_path values are rejected like unsafe branches.
    for unsafe_path in ("a?b.json", "a#b.json", "../x.json", "a\\b.json", "a%20b.json"):
        assert AUTO_CONFIG._parse_experimental_url({
            "repo_url": "MorpheApp/morphe-patches",
            "experimental_branch": "dev",
            "file_path": unsafe_path,
        }) is None
    # Mirror URLs expand against the experimental branch on request.
    assert AUTO_CONFIG._parse_fallback_urls(
        {
            "fallback_urls": ["https://mirror.example/owner/repo"],
            "branch": "main",
        },
        "dev",
    ) == [
        "https://mirror.example/owner/repo/raw/branch/dev/patches-list.json"
    ]


def test_repo_raw_url_rejects_unsafe_components():
    """Unsafe/non-string branch or file_path values never interpolate raw."""
    expand = AUTO_CONFIG._repo_raw_url
    for unsafe_branch in ("dev?x=1", "dev#frag", "../dev", "foo//bar", "a b"):
        assert expand("owner/repo", unsafe_branch, "patches-list.json") == ""
    for unsafe_path in ("../x.json", "a?b.json", "a\\b.json", "a%20b.json"):
        assert expand("owner/repo", "main", unsafe_path) == ""
    # Non-string repository URLs fail closed instead of crashing.
    assert expand(123, "main", "patches-list.json") == ""
    assert expand(True, "main", "patches-list.json") == ""
    # Non-string branch/file_path fall back to the documented defaults,
    # never to str()-coerced segments like "True"/"123".
    assert expand("owner/repo", True, "patches-list.json") == (
        "https://raw.githubusercontent.com/owner/repo/main/patches-list.json"
    )
    assert expand("owner/repo", "main", 123) == (
        "https://raw.githubusercontent.com/owner/repo/main/patches-list.json"
    )


def test_parse_fallback_urls_rejects_unsafe_branch_and_path():
    """Mirror expansion shares the primary unsafe-component validation."""
    mirror = ["https://mirror.example/owner/repo"]
    assert AUTO_CONFIG._parse_fallback_urls(
        {"fallback_urls": mirror, "branch": "dev?x=1"}
    ) == []
    assert AUTO_CONFIG._parse_fallback_urls(
        {"fallback_urls": mirror, "file_path": "../x.json"}
    ) == []
    assert AUTO_CONFIG._parse_fallback_urls(
        {"fallback_urls": mirror}, "dev/../main"
    ) == []
    # A non-string primary branch falls back to "main", not "123".
    assert AUTO_CONFIG._parse_fallback_urls(
        {"fallback_urls": mirror, "branch": 123}
    ) == [
        "https://mirror.example/owner/repo/raw/branch/main/patches-list.json"
    ]


def test_parse_repo_info_rejects_unsafe_primary_components():
    """The primary URL gets the same validation as the experimental one."""
    parse = AUTO_CONFIG._parse_repo_info
    assert parse("x", {"repo_url": "owner/repo", "branch": "dev?x=1"}, ".")[1] == ""
    assert parse(
        "x", {"repo_url": "owner/repo", "file_path": "../x.json"}, "."
    )[1] == ""
    # Non-string repo_url fails closed instead of raising AttributeError.
    assert parse("x", {"repo_url": 123}, ".") == (
        None, None, False, None, None, [], []
    )
    # Non-string branch defaults to "main" rather than becoming "True".
    assert parse("x", {"repo_url": "owner/repo", "branch": True}, ".")[1] == (
        "https://raw.githubusercontent.com/owner/repo/main/patches-list.json"
    )
    # A non-list aggregate_repos degrades to no URLs, never char iteration.
    assert parse("x", {"aggregate_repos": "owner/repo"}, ".")[1] == []
    assert parse(
        "x", {"aggregate_repos": ["owner/repo", 5, ""]}, "."
    )[1] == [
        "https://raw.githubusercontent.com/owner/repo/main/patches-list.json"
    ]


def test_non_string_versions_are_treated_as_missing():
    """Numeric/boolean versions are malformed data, never coerced pins."""
    empty_key = AUTO_CONFIG._get_target_sort_key({"version": ""})
    for bad_version in (123, 1.5, True):
        assert AUTO_CONFIG._get_target_sort_key(
            {"version": bad_version}
        ) == empty_key
        assert AUTO_CONFIG._parse_version_key(
            bad_version
        ) == AUTO_CONFIG._parse_version_key("")
    # _update_app_version must neither crash nor pin a coerced version.
    cfg = {"stable": ["1.0"]}
    pkg_info = {
        "latest_target": {"version": 2},
        "latest_experimental": {"version": True},
    }
    assert AUTO_CONFIG._update_app_version("app", cfg, pkg_info) is False
    assert cfg == {"stable": ["1.0"]}
    # A valid stable still updates while a boolean beta is ignored.
    cfg = {"stable": ["1.0"]}
    pkg_info = {
        "latest_target": {"version": "2.0"},
        "latest_experimental": {"version": True},
    }
    assert AUTO_CONFIG._update_app_version("app", cfg, pkg_info) is True
    assert cfg["stable"] == ["2.0"]
    assert "beta" not in cfg
    # New-app building falls back to "Any"/no beta for non-string versions.
    new_cfg = AUTO_CONFIG._build_new_app_config({
        "package": "com.example.app",
        "name": "Example",
        "latest_target": {"version": 42},
        "latest_experimental": {"version": True},
        "patches": {},
    })
    assert new_cfg["stable"] == ["Any"]
    assert new_cfg["beta"] == []


def test_process_ecosystem_tolerates_missing_optional_keys(monkeypatch, tmp_path):
    """Missing release_patches/fallback keys degrade, never KeyError."""
    config_path = tmp_path / "kveld9.json"
    config_path.write_text("{}", encoding="utf-8")
    calls = []

    def fake_fetch(url, **_kwargs):
        calls.append(url)
        return {"patches": []}

    monkeypatch.setattr(AUTO_CONFIG, "fetch_patches_list", fake_fetch)
    primary = "https://raw.githubusercontent.com/owner/repo/main/patches-list.json"
    assert AUTO_CONFIG._process_ecosystem(
        str(config_path), {"url": primary}
    ) == ({"patches": []}, None)
    assert calls == [primary]
    # No primary URL at all: skip cleanly without fetching anything.
    assert AUTO_CONFIG._process_ecosystem(str(config_path), {}) is None
    assert AUTO_CONFIG._process_ecosystem(
        str(config_path), {"url": 123}
    ) is None
    assert calls == [primary]


def test_extract_pkg_data_uses_strict_experimental_flag():
    """Primary bucketing shares _target_is_experimental with the dev merge."""
    payload = {
        "patches": [{
            "name": "Example patch",
            "default": True,
            "compatiblePackages": [{
                "packageName": "com.example.app",
                "name": "Example",
                "targets": [
                    {"version": "1.0.0", "isExperimental": "false"},
                    {
                        "version": "2.0.0",
                        "isExperimental": None,
                        "experimental": True,
                    },
                ],
            }],
        }]
    }
    info = AUTO_CONFIG._extract_pkg_data(payload)["com.example.app"]
    # The truthy string "false" is a stable target, not experimental...
    assert info["latest_target"]["version"] == "1.0.0"
    # ...and the null flag falls back to the legacy experimental key.
    assert info["latest_experimental"]["version"] == "2.0.0"


def test_experimental_targets_skip_non_string_versions():
    """Numeric/boolean dev versions can never become beta pins."""
    payload = {
        "patches": [{
            "name": "Example patch",
            "compatiblePackages": [{
                "packageName": "com.example.app",
                "targets": [
                    {"version": 999, "isExperimental": True},
                    {"version": True, "isExperimental": True},
                    {"version": "3.0.0", "isExperimental": True},
                ],
            }],
        }]
    }
    best = AUTO_CONFIG._experimental_targets_by_package(payload)
    assert best["com.example.app"]["version"] == "3.0.0"


def _exp_patch(pkg, version, experimental=True):
    """Builds a minimal patch carrying one target for merge tests."""
    return {
        "name": "Example patch",
        "default": True,
        "compatiblePackages": [{
            "packageName": pkg,
            "name": "Example",
            "targets": [
                {"version": version, "isExperimental": experimental}
            ],
        }],
    }


def test_merge_experimental_targets_only_raises_beta():
    """Dev experimental raises the beta pin; stable/patches untouched."""
    primary = {
        "patches": [
            _exp_patch("com.example.app", "1.0.0", experimental=False),
            _exp_patch("com.example.app", "2.0.0", experimental=True),
        ]
    }
    pkgs = AUTO_CONFIG._extract_pkg_data(primary)
    info = pkgs["com.example.app"]
    assert info["latest_target"]["version"] == "1.0.0"
    assert info["latest_experimental"]["version"] == "2.0.0"
    primary_patches_before = dict(info["patches"])

    dev_data = {
        "patches": [
            _exp_patch("com.example.app", "3.0.0", experimental=True),
            _exp_patch("com.example.other", "9.9.9", experimental=True),
        ]
    }
    raised = AUTO_CONFIG._merge_experimental_targets(pkgs, dev_data)
    assert raised == 1
    assert info["latest_experimental"]["version"] == "3.0.0"
    assert info["latest_target"]["version"] == "1.0.0"
    assert info["patches"] == primary_patches_before
    assert "com.example.other" not in pkgs

    # A lower dev experimental never regresses the primary beta.
    older_dev = {"patches": [_exp_patch("com.example.app", "2.5.0")]}
    assert AUTO_CONFIG._merge_experimental_targets(pkgs, older_dev) == 0
    assert info["latest_experimental"]["version"] == "3.0.0"

    # An ignored patch cannot raise beta through the dev branch.
    ignored_dev = {"patches": [_exp_patch("com.example.app", "9.9.9")]}
    assert AUTO_CONFIG._merge_experimental_targets(
        pkgs, ignored_dev, ignore_patches=["Example patch"]
    ) == 0
    assert info["latest_experimental"]["version"] == "3.0.0"

    # A dev beta below the primary stable never pins beta < stable,
    # and an explicit null isExperimental falls back to "experimental".
    fresh = AUTO_CONFIG._extract_pkg_data(primary)
    fresh_info = fresh["com.example.app"]
    fresh_info["latest_experimental"] = {}
    below_stable = {
        "patches": [{
            "name": "Example patch",
            "default": True,
            "compatiblePackages": [{
                "packageName": "com.example.app",
                "name": "Example",
                "targets": [
                    {
                        "version": "0.9.0",
                        "isExperimental": None,
                        "experimental": True,
                    }
                ],
            }],
        }]
    }
    assert AUTO_CONFIG._merge_experimental_targets(fresh, below_stable) == 0
    assert fresh_info["latest_experimental"] == {}
    above_stable_null = {
        "patches": [{
            "name": "Example patch",
            "default": True,
            "compatiblePackages": [{
                "packageName": "com.example.app",
                "name": "Example",
                "targets": [
                    {
                        "version": "4.0.0",
                        "isExperimental": None,
                        "experimental": True,
                    }
                ],
            }],
        }]
    }
    assert AUTO_CONFIG._merge_experimental_targets(fresh, above_stable_null) == 1
    assert fresh_info["latest_experimental"]["version"] == "4.0.0"

    # Versionless dev targets are skipped, never assigned as pins.
    versionless_dev = {"patches": [_exp_patch("com.example.app", "")]}
    bare = AUTO_CONFIG._extract_pkg_data(primary)
    bare["com.example.app"]["latest_experimental"] = {}
    assert AUTO_CONFIG._merge_experimental_targets(bare, versionless_dev) == 0
    assert bare["com.example.app"]["latest_experimental"] == {}

    # Only a literal True counts as experimental; truthy strings do not.
    assert AUTO_CONFIG._target_is_experimental(
        {"isExperimental": "false"}
    ) is False
    assert AUTO_CONFIG._target_is_experimental(
        {"isExperimental": None, "experimental": "yes"}
    ) is False
    assert AUTO_CONFIG._target_is_experimental(
        {"isExperimental": None, "experimental": True}
    ) is True

    # Malformed non-list shapes degrade to no targets, never crash.
    for malformed in (
        {"patches": {"name": "x"}},
        {"patches": "oops"},
        {
            "patches": [{
                "name": "Example patch",
                "compatiblePackages": [{
                    "packageName": "com.example.app",
                    "targets": "oops",
                }],
            }]
        },
        {
            "patches": [{
                "name": "Example patch",
                "compatiblePackages": [{
                    "packageName": "com.example.app",
                    "targets": {"version": "9.9.9", "isExperimental": True},
                }],
            }]
        },
    ):
        assert AUTO_CONFIG._experimental_targets_by_package(malformed) == {}


def test_process_ecosystem_attaches_experimental_payload(
    monkeypatch, tmp_path
):
    """A declared experimental branch is fetched and carried along."""
    config_path = tmp_path / "morphe.json"
    config_path.write_text("{}", encoding="utf-8")
    primary = (
        "https://raw.githubusercontent.com/MorpheApp/"
        "morphe-patches/main/patches-list.json"
    )
    experimental = (
        "https://raw.githubusercontent.com/MorpheApp/"
        "morphe-patches/dev/patches-list.json"
    )
    calls = []

    def fake_fetch(url, **_kwargs):
        calls.append(url)
        return {"patches": []}

    monkeypatch.setattr(AUTO_CONFIG, "fetch_patches_list", fake_fetch)
    info = {
        "url": primary,
        "fallback_urls": [],
        "experimental_url": experimental,
        "release_patches": False,
    }
    result = AUTO_CONFIG._process_ecosystem(str(config_path), info)
    assert result is not None
    assert result == ({"patches": []}, {"patches": []})
    assert calls == [primary, experimental]


def test_process_ecosystem_experimental_failure_keeps_primary(
    monkeypatch, tmp_path
):
    """Experimental fetch errors degrade to primary-only beta data."""
    config_path = tmp_path / "morphe.json"
    config_path.write_text("{}", encoding="utf-8")
    primary = "https://raw.githubusercontent.com/owner/repo/main/patches-list.json"
    experimental = (
        "https://raw.githubusercontent.com/owner/repo/dev/patches-list.json"
    )

    def raising_fetch(url, **_kwargs):
        if url == experimental:
            raise RuntimeError("dev branch unavailable")
        return {"patches": [{"name": "Example"}]}

    monkeypatch.setattr(AUTO_CONFIG, "fetch_patches_list", raising_fetch)
    info = {
        "url": primary,
        "fallback_urls": [],
        "experimental_url": experimental,
        "release_patches": False,
    }
    result = AUTO_CONFIG._process_ecosystem(str(config_path), info)
    assert result == ({"patches": [{"name": "Example"}]}, None)

    def invalid_fetch(url, **_kwargs):
        if url == experimental:
            return {"message": "Not Found"}
        return {"patches": []}

    monkeypatch.setattr(AUTO_CONFIG, "fetch_patches_list", invalid_fetch)
    result = AUTO_CONFIG._process_ecosystem(str(config_path), info)
    assert result == ({"patches": []}, None)


def test_process_ecosystem_experimental_falls_back_to_mirror(
    monkeypatch, tmp_path
):
    """A dead primary experimental URL retries declared mirrors."""
    config_path = tmp_path / "morphe.json"
    config_path.write_text("{}", encoding="utf-8")
    primary = "https://raw.githubusercontent.com/owner/repo/main/patches-list.json"
    experimental = (
        "https://raw.githubusercontent.com/owner/repo/dev/patches-list.json"
    )
    mirror = "https://mirror.example/owner/repo/raw/branch/dev/patches-list.json"
    calls = []

    def fake_fetch(url, **_kwargs):
        calls.append(url)
        if url == experimental:
            raise RuntimeError("primary dev unavailable")
        return {"patches": []}

    monkeypatch.setattr(AUTO_CONFIG, "fetch_patches_list", fake_fetch)
    info = {
        "url": primary,
        "fallback_urls": [],
        "experimental_url": experimental,
        "experimental_fallback_urls": [mirror],
        "release_patches": False,
    }
    result = AUTO_CONFIG._process_ecosystem(str(config_path), info)
    assert result == ({"patches": []}, {"patches": []})
    assert calls == [primary, experimental, mirror]


def test_mobile_enhancement_matches_patches_list_wiring():
    """Mobile-Enhancement config, TOML, workflow, and repo_map agree.

    The ecosystem mirrors semicoloncolonel/mobile-enhancement-patches
    under the hyphenated slug (a literal space would break release
    tags); with far more apps than the checkbox limit the workflow
    is the text-input style driven by the TOML.
    """
    eco_name = "Mobile-Enhancement"
    repo_map = json.loads(
        (REPO_ROOT / "repo_map.json").read_text(encoding="utf-8")
    )
    assert repo_map[eco_name]["repo_url"] == (
        "semicoloncolonel/mobile-enhancement-patches"
    )

    apps = json.loads(
        (REPO_ROOT / f"ecosystem/{eco_name}.json").read_text(encoding="utf-8")
    )[eco_name]["apps"]
    assert apps
    for app in apps.values():
        assert app["package"] and app["search_term"] and app["stable"]
        assert all(
            isinstance(value, str) and value for value in app["stable"]
        )
        for value in (app.get("version_codes") or {}).values():
            assert str(value).isdecimal()
        for entry in (app.get("options_override") or {}).values():
            assert "_upstream_default" not in entry
    assert apps["netflix"]["package"] == "com.netflix.mediaclient"
    assert apps["disney"]["package"] == "com.disney.disneyplus"
    assert apps["hulu"]["package"] == "com.hulu.plus"
    assert apps["plex"]["package"] == "com.plexapp.android"

    toml_apps = tomllib.loads(
        (REPO_ROOT / f"config/apps-{eco_name}.toml").read_text(
            encoding="utf-8"
        )
    )["apps"]
    assert set(toml_apps) == set(apps)

    workflow = (
        REPO_ROOT / f".github/workflows/{eco_name}-patcher.yml"
    ).read_text(encoding="utf-8")
    assert "apps_to_patch:" in workflow
    assert 'ECO_NAME: "Mobile-Enhancement"' in workflow
    assert 'ecosystem: "Mobile-Enhancement"' in workflow
    assert 'repo_url: "semicoloncolonel/mobile-enhancement-patches"' in workflow
    assert 'custom_patch_filename: "mobile-enhancement-custom.mpp"' in workflow
    assert 'release_tag_prefix: "Mobile-Enhancement"' in workflow

    defaults = json.loads(
        (REPO_ROOT / ".github/scripts/upstream-defaults.json").read_text(
            encoding="utf-8"
        )
    )
    assert any(key.startswith("Mobile-Enhancement/") for key in defaults)

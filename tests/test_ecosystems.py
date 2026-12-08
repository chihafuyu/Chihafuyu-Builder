"""Wiring tests for hand-added ecosystem configs.

These assert the ecosystem JSON, TOML toggles, patcher workflows,
and repo_map entries agree for ecosystems whose identity was
corrected or added by hand.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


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
        "Platform spoof",
    ):
        assert app["options_override"][name]["enabled"] is False, name
        assert "_upstream_default" not in app["options_override"][name], name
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

"""Tests for compact external upstream-defaults state tracking."""

from __future__ import annotations

# Test modules legitimately exercise internal helpers cleanly.
# pylint: disable=protected-access

import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_auto_config():
    """Loads `.github/scripts/auto_update_config.py` by file path."""
    spec = importlib.util.spec_from_file_location(
        "builder_auto_update_config",
        REPO_ROOT / ".github/scripts/auto_update_config.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


AUTO_CONFIG = _load_auto_config()


def test_sync_app_patches_tracks_only_options_override_and_prunes_bloat():
    """Default-true optionless patches stay out of state; stale keys prune."""
    app = {
        "options_override": {
            "Option patch": {"enabled": True, "options": {"opt": False}},
        }
    }
    state = {
        "eco/com.example.app": {
            "Default true A": True,
            "Default true B": True,
            "Option patch": True,
        }
    }
    patches = {
        "Default true A": True,
        "Default true B": True,
        "Option patch": True,
        "Default false": False,
    }
    opts = {"Option patch": {"opt": False}}

    changed = AUTO_CONFIG._sync_app_patches(
        app, patches, opts, "app",
        defaults_state=state, state_key="eco/com.example.app",
    )
    assert changed is True
    assert state == {
        "eco/com.example.app": {
            "Option patch": True,
            "Default false": False,
        }
    }

    # Flipping a previously untracked default-true patch to false adds & tracks
    # it; flipping it back removes it from both options_override and state.
    changed = AUTO_CONFIG._sync_app_patches(
        app,
        {**patches, "Default true A": False},
        opts,
        "app",
        defaults_state=state,
        state_key="eco/com.example.app",
    )
    assert changed is True
    assert app["options_override"]["Default true A"] == {"enabled": False}
    assert state["eco/com.example.app"]["Default true A"] is False

    changed = AUTO_CONFIG._sync_app_patches(
        app, patches, opts, "app",
        defaults_state=state, state_key="eco/com.example.app",
    )
    assert changed is True
    assert "Default true A" not in app["options_override"]
    assert "Default true A" not in state["eco/com.example.app"]


def test_process_existing_apps_tracks_new_app_only_for_options_override():
    """New apps with no options_override add nothing to defaults_state."""
    apps = {}
    state = {}
    stable_pkgs = {
        "com.clean.app": {
            "package": "com.clean.app",
            "name": "Clean",
            "latest_target": {"version": "1.0.0"},
            "patches": {"Patch A": True, "Patch B": True},
            "patch_options": {},
        },
        "com.opt.app": {
            "package": "com.opt.app",
            "name": "Opt",
            "latest_target": {"version": "1.0.0"},
            "patches": {"Patch A": True, "Patch Off": False},
            "patch_options": {},
        },
    }
    changed, removed, added = AUTO_CONFIG._process_existing_apps(
        apps, stable_pkgs, eco_name="eco", defaults_state=state,
    )
    assert changed is True
    assert not removed
    assert set(added) == {"clean", "opt"}
    assert state == {"eco/com.opt.app": {"Patch Off": False}}


def test_update_config_shrinks_bloated_defaults_state_without_empty_apps(tmp_path):
    """update_config strips untracked patches and empty app dicts from state."""
    cfg_path = tmp_path / "eco.json"
    cfg_path.write_text(
        json.dumps(
            {
                "eco": {
                    "apps": {
                        "clean": {
                            "package": "com.clean.app",
                            "stable": ["1.0.0"],
                            "beta": [],
                            "options_override": {},
                        },
                        "tuned": {
                            "package": "com.tuned.app",
                            "stable": ["1.0.0"],
                            "beta": [],
                            "options_override": {"Off patch": {"enabled": False}},
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    stable_data = {
        "patches": [
            {
                "name": f"Default Patch {i}",
                "use": True,
                "compatiblePackages": {"com.clean.app": ["1.0.0"], "com.tuned.app": ["1.0.0"]},
            }
            for i in range(50)
        ]
        + [
            {
                "name": "Off patch",
                "use": False,
                "compatiblePackages": {"com.tuned.app": ["1.0.0"]},
            }
        ]
    }
    bloated_state = {
        "eco/com.clean.app": {f"Default Patch {i}": True for i in range(50)},
        "eco/com.tuned.app": {
            **{f"Default Patch {i}": True for i in range(50)},
            "Off patch": False,
        },
    }
    changed, _, _ = AUTO_CONFIG.update_config(
        str(cfg_path), stable_data, defaults_state=bloated_state
    )
    assert changed is False
    assert bloated_state == {"eco/com.tuned.app": {"Off patch": False}}

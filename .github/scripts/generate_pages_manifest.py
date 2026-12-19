"""Generates the static manifest consumed by the GitHub Pages dashboard.

The manifest catalogs every ecosystem in ``repo_map.json`` together with
its patcher workflow, dispatch inputs, and apps, so the browser UI in
``docs/`` never has to scrape workflow YAML at runtime. Regenerate after
ecosystem or workflow changes:

    python .github/scripts/generate_pages_manifest.py
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
MANIFEST_PATH = REPO_ROOT / "docs" / "manifest.json"


def _find_workflow_path(ecosystem_name):
    """Finds the patcher workflow for an ecosystem, mirroring the updater."""
    direct = WORKFLOWS_DIR / f"{ecosystem_name}-patcher.yml"
    if direct.is_file():
        return direct
    pattern = re.compile(
        rf'^\s+ecosystem:\s*["\']?{re.escape(ecosystem_name)}["\']?',
        re.MULTILINE,
    )
    for candidate in sorted(WORKFLOWS_DIR.glob("*-patcher.yml")):
        if pattern.search(candidate.read_text(encoding="utf-8")):
            return candidate
    return None


def _workflow_inputs(document):
    """Returns the workflow_dispatch inputs mapping from a parsed workflow."""
    on_section = document.get("on", document.get(True, {})) or {}
    dispatch = on_section.get("workflow_dispatch") or {}
    return dispatch.get("inputs") or {}


def _release_tag_prefix(document):
    """Extracts the core-engine release tag prefix from a parsed workflow."""
    for job in (document.get("jobs") or {}).values():
        if not isinstance(job, dict):
            continue
        with_values = job.get("with") or {}
        prefix = with_values.get("release_tag_prefix")
        if isinstance(prefix, str) and prefix:
            return prefix
    return ""


def _input_default(spec):
    """Serializes a workflow input default to the manifest string form."""
    value = (spec or {}).get("default", "")
    if isinstance(value, bool):
        return "true" if value else "false"
    return "" if value is None else str(value)


def _load_toml_apps(ecosystem_name):
    """Returns the TOML toggle mapping for an ecosystem, if present."""
    toml_path = REPO_ROOT / "config" / f"apps-{ecosystem_name}.toml"
    if not toml_path.is_file():
        return {}
    data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    return data.get("apps") or {}


def _default_enabled(app_key, fresh, toml_apps, workflow_inputs):
    """Resolves whether an app starts selected in the web UI."""
    if app_key in toml_apps:
        return toml_apps[app_key] is True
    normalized = app_key.lower().replace("-", "_").replace(".", "_")
    input_spec = workflow_inputs.get(f"app_{normalized}")
    if input_spec is not None:
        return _input_default(input_spec) == "true"
    stable = fresh.get("stable") or []
    return any(
        isinstance(value, str) and value and value.lower() != "any"
        for value in stable
    )


def _apps_for_ecosystem(ecosystem_name, repo_info, workflow_inputs):
    """Builds the manifest app list for one ecosystem."""
    config_rel = repo_info.get("config_path", f"ecosystem/{ecosystem_name}.json")
    config_path = REPO_ROOT / config_rel
    if not config_path.is_file():
        return []
    config = json.loads(config_path.read_text(encoding="utf-8"))
    section = config.get(ecosystem_name)
    if not isinstance(section, dict):
        section = next(
            (value for value in config.values() if isinstance(value, dict)),
            {},
        )
    apps = section.get("apps") or {}
    toml_apps = _load_toml_apps(ecosystem_name)
    manifest_apps = []
    for app_key, app_cfg in apps.items():
        if not isinstance(app_cfg, dict):
            continue
        manifest_apps.append(
            {
                "key": app_key,
                "package": app_cfg.get("package", ""),
                "searchTerm": app_cfg.get("search_term", ""),
                "stable": app_cfg.get("stable") or [],
                "beta": app_cfg.get("beta") or [],
                "defaultEnabled": _default_enabled(
                    app_key, app_cfg, toml_apps, workflow_inputs
                ),
            }
        )
    return manifest_apps


def _classify(workflow_text, inputs):
    """Classifies a patcher workflow as matrix, text, checkbox, or fixed."""
    if "prepare-matrix" in workflow_text:
        return "matrix"
    if "apps_to_patch" in inputs:
        return "text"
    if any(name.startswith("app_") for name in inputs):
        return "checkbox"
    return "fixed"


def build_manifest():
    """Builds the full manifest mapping from repo_map and workflow files."""
    repo_map = json.loads(
        (REPO_ROOT / "repo_map.json").read_text(encoding="utf-8")
    )
    ecosystems = []
    for ecosystem_name, repo_info in repo_map.items():
        if not isinstance(repo_info, dict):
            continue
        workflow_path = _find_workflow_path(ecosystem_name)
        if workflow_path is None:
            continue
        workflow_text = workflow_path.read_text(encoding="utf-8")
        document = yaml.safe_load(workflow_text) or {}
        inputs = _workflow_inputs(document)
        manifest_inputs = []
        for input_name, spec in inputs.items():
            spec = spec if isinstance(spec, dict) else {}
            manifest_inputs.append(
                {
                    "name": input_name,
                    "type": spec.get("type", "string"),
                    "default": _input_default(spec),
                    "options": [str(option) for option in (spec.get("options") or [])],
                    "required": bool(spec.get("required", False)),
                }
            )
        ecosystems.append(
            {
                "name": ecosystem_name,
                "workflow": workflow_path.name,
                "workflowName": str(document.get("name", "")),
                "repoUrl": str(repo_info.get("repo_url", "")),
                "releaseTagPrefix": _release_tag_prefix(document),
                "type": _classify(workflow_text, inputs),
                "apps": _apps_for_ecosystem(ecosystem_name, repo_info, inputs),
                "inputs": manifest_inputs,
            }
        )
    return {"version": 1, "ecosystems": ecosystems}


def main():
    """Generates docs/manifest.json and reports the ecosystem count."""
    manifest = build_manifest()
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(MANIFEST_PATH, "w", encoding="utf-8", newline="\n") as file_obj:
        json.dump(manifest, file_obj, indent=2, ensure_ascii=False)
        file_obj.write("\n")
    print(
        f"Wrote {MANIFEST_PATH.relative_to(REPO_ROOT)} "
        f"({len(manifest['ecosystems'])} ecosystems)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Unit tests for artifact_sync."""

from __future__ import annotations

# Test modules legitimately exercise internal helpers cleanly; production code
# keeps protected-access enabled.
# pylint: disable=protected-access

import hashlib
import importlib.util
import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_artifact_sync():
    """Loads `.github/scripts/artifact_sync.py` by file path."""
    spec = importlib.util.spec_from_file_location(
        "builder_artifact_sync",
        REPO_ROOT / ".github/scripts/artifact_sync.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["builder_artifact_sync"] = module
    spec.loader.exec_module(module)
    return module


artifact_sync = _load_artifact_sync()


class _MockHfApi:
    """Shared fake HuggingFace Hub client for publisher and sync unit tests."""

    def __init__(
        self,
        remote_files: list[str],
        *,
        fail_batch_commit: bool = False,
        fail_upload_suffix: str = "",
    ):
        self.remote_files = list(remote_files)
        self.fail_batch_commit = fail_batch_commit
        self.fail_upload_suffix = fail_upload_suffix
        self.commits: list[tuple[str, list[str]]] = []
        self.uploaded_files: list[str] = []
        self.deleted_paths: list[str] = []

    def repo_exists(self, repo_id: str, repo_type: str) -> bool:
        """Pretends the dataset already exists."""
        del repo_id, repo_type
        return True

    def list_repo_files(self, repo_id: str, repo_type: str) -> list[str]:
        """Returns configured remote repository file paths."""
        del repo_id, repo_type
        return list(self.remote_files)

    def create_commit(
        self,
        repo_id: str,
        operations: list[SimpleNamespace],
        commit_message: str,
        repo_type: str,
    ) -> None:
        """Records batched add/delete commits or simulates batch failures."""
        del repo_id, repo_type
        paths = [op.path_in_repo for op in operations]
        if "prune" in commit_message:
            self.deleted_paths.extend(paths)
            return
        if self.fail_batch_commit:
            raise RuntimeError("Simulated batch commit failure")
        self.commits.append((commit_message, paths))

    def upload_file(
        self,
        path_or_fileobj: str,
        path_in_repo: str,
        repo_id: str,
        repo_type: str,
        commit_message: str,
    ) -> None:
        """Records per-file uploads and simulates selective failures."""
        del path_or_fileobj, repo_id, repo_type, commit_message
        if self.fail_upload_suffix and path_in_repo.endswith(
            self.fail_upload_suffix
        ):
            raise RuntimeError(f"Simulated upload failure for {path_in_repo}")
        self.uploaded_files.append(path_in_repo)


def _patch_fake_hf(
    monkeypatch, api: _MockHfApi, manifest_path: Path | None = None
) -> None:
    """Wires _MockHfApi and manifest download stub into artifact_sync."""
    monkeypatch.setattr(artifact_sync, "_HfApi", lambda token: api)
    if manifest_path is not None:
        monkeypatch.setattr(
            artifact_sync,
            "_hf_hub_download",
            lambda **kwargs: str(manifest_path),
        )
    monkeypatch.setattr(
        artifact_sync,
        "_CommitOperationAdd",
        lambda path_in_repo, path_or_fileobj: SimpleNamespace(
            path_in_repo=path_in_repo
        ),
    )
    monkeypatch.setattr(
        artifact_sync,
        "_CommitOperationDelete",
        lambda path_in_repo: SimpleNamespace(path_in_repo=path_in_repo),
    )
    monkeypatch.setattr(artifact_sync, "HF_AVAILABLE", True)


def _make_zip_bytes(entry_name: str = "classes.dex", body: bytes = b"dex") -> bytes:
    """Builds small valid ZIP bytes in memory for archive tests."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(entry_name, body)
    return buf.getvalue()


def _release(
    tag: str,
    *,
    prerelease: bool = False,
    draft: bool = False,
    assets: list[dict] | None = None,
    body: str = "",
) -> dict:
    """Creates a minimal release payload matching GitHub/Gitea API shapes."""
    return {
        "id": f"{tag}-{prerelease}",
        "tag_name": tag,
        "prerelease": prerelease,
        "draft": draft,
        "published_at": "2026-11-29T00:00:00Z",
        "body": body,
        "assets": assets or [],
    }


def _asset(name: str, url: str = "", size: int = 128, digest: str = "") -> dict:
    """Creates a minimal release asset dict."""
    dl = url or f"https://example.com/releases/download/{name}"
    entry = {"name": name, "browser_download_url": dl, "size": size}
    if digest:
        entry["digest"] = digest
    return entry


def test_build_targets_filters_raw_fallbacks_and_validates_selectors(tmp_path):
    """Raw file fallbacks are skipped and aggregate_repos expand cleanly."""
    repo_map = tmp_path / "repo_map.json"
    repo_map.write_text(
        json.dumps(
            {
                "raw-fallback": {
                    "repo_url": "example/raw-fallback-patches",
                    "fallback_urls": [
                        "https://example.org/mirror/patches/-/raw/main/patches-list.json"
                    ],
                },
                "hushfacebook": {
                    "repo_url": "SysAdminDoc/HushFacebook",
                },
                "kveld9": {
                    "repo_url": "kveld9/kveld-morphe-patches",
                    "fallback_urls": [
                        "https://git.kvkdns.org/kveld9/kveld-morphe-patches"
                    ],
                },
                "SysAdminDoc": {
                    "repo_url": "SysAdminDoc/SysAdminDoc",
                    "aggregate_repos": [
                        "SysAdminDoc/HushFacebook",
                        "SysAdminDoc/HushExtra",
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    targets = artifact_sync.build_ecosystem_targets(repo_map, "all")
    by_name = {t.name: t for t in targets}

    assert len(by_name["raw-fallback"].repos) == 1
    assert [r.forge for r in by_name["kveld9"].repos] == ["github", "gitea"]
    assert by_name["kveld9"].folder == "Patches/kveld9"
    assert by_name["hushfacebook"].folder == "Patches/hushfacebook"
    assert by_name["HushExtra"].folder == "Patches/SysAdminDoc/HushExtra"
    assert "SysAdminDoc" not in by_name

    sysadmin_only = artifact_sync.build_ecosystem_targets(repo_map, "SysAdminDoc")
    assert [t.name for t in sysadmin_only] == ["hushfacebook", "HushExtra"]

    with pytest.raises(artifact_sync.ConfigError):
        artifact_sync.build_ecosystem_targets(repo_map, "does-not-exist")

    assert artifact_sync.build_tool_targets("microg-re")[0].name == "MicroG-RE"
    assert not artifact_sync.build_tool_targets("none")

    real_kveld = {
        t.name: t
        for t in artifact_sync.build_ecosystem_targets(
            artifact_sync.REPO_MAP_PATH, "kveld9,kveld9-extra"
        )
    }
    assert [r.url for r in real_kveld["kveld9"].repos] == [
        "https://codeberg.org/kveld9/kveld-morphe-patches",
        "https://git.kvkdns.org/kveld9/kveld-morphe-patches",
    ]
    assert [r.url for r in real_kveld["kveld9-extra"].repos] == [
        "https://codeberg.org/kveld9/kveld-extra-morphe-patches",
        "https://git.kvkdns.org/kveld9/kveld-extra-morphe-patches",
    ]


def test_pick_track_release_for_mpp_jar_and_microg_all_apks():
    """Tracks resolve latest stable and dev independently for every asset mode."""
    ref = artifact_sync.parse_repo_url("MorpheApp/morphe-desktop")

    jar_releases = [
        _release("v2.3.0", prerelease=False, assets=[_asset("morphe-desktop-2.3.0-all.jar")]),
        _release(
            "v2.4.0",
            prerelease=False,
            assets=[
                _asset("morphe-desktop-2.4.0-sources.jar"),
                _asset("morphe-desktop-2.4.0-all.jar"),
            ],
        ),
        _release(
            "v2.5.0-dev.4",
            prerelease=True,
            assets=[_asset("morphe-desktop-2.5.0-dev.4-all.jar")],
        ),
        _release(
            "v2.6.0-dev.1",
            prerelease=True,
            draft=True,
            assets=[_asset("morphe-desktop-2.6.0-dev.1-all.jar")],
        ),
    ]
    stable_jar = artifact_sync.pick_track_release(jar_releases, "stable", ref, "jar")
    dev_jar = artifact_sync.pick_track_release(jar_releases, "dev", ref, "jar")
    assert stable_jar is not None and stable_jar.tag == "v2.4.0"
    assert [a.name for a in stable_jar.assets] == ["morphe-desktop-2.4.0-all.jar"]
    assert dev_jar is not None and dev_jar.tag == "v2.5.0-dev.4"

    microg_ref = artifact_sync.parse_repo_url("MorpheApp/MicroG-RE")
    apk_names = [
        "microg-7.4.0.apk",
        "microg-7.4.0-noicon.apk",
        "microg-7.4.0-icon-arm64-v8a.apk",
        "microg-7.4.0-icon-armeabi-v7a.apk",
        "microg-7.4.0-noicon-arm64-v8a.apk",
        "microg-7.4.0-noicon-armeabi-v7a.apk",
    ]
    microg_releases = [
        _release("7.4.0", prerelease=False, assets=[_asset(n) for n in apk_names])
    ]
    picked_microg = artifact_sync.pick_track_release(
        microg_releases, "stable", microg_ref, "apk_all"
    )
    assert picked_microg is not None
    assert len(picked_microg.assets) == 6
    assert artifact_sync.pick_track_release(
        microg_releases, "dev", microg_ref, "apk_all"
    ) is None


def test_pick_track_release_selects_only_newest_mpp_in_multi_asset_release():
    """Releases bundling two .mpp files (e.g. browzomje) keep only the newest."""
    ref = artifact_sync.parse_repo_url("browzomje/browzomje-patches")
    releases = [
        _release(
            "v1.21.3",
            prerelease=False,
            assets=[
                _asset("patches-1.21.2.mpp", size=759),
                _asset("patches-1.21.3.mpp", size=759),
            ],
        )
    ]
    picked = artifact_sync.pick_track_release(releases, "stable", ref, "mpp")
    assert picked is not None
    assert [a.name for a in picked.assets] == ["patches-1.21.3.mpp"]


def test_pick_track_release_captures_release_body():
    """The release body rides along on TrackRelease for changelog files."""
    ref = artifact_sync.parse_repo_url("example/repo")
    releases = [
        _release(
            "v1.2.3",
            assets=[_asset("patches-1.2.3.mpp")],
            body="## What's new\n\n- shiny thing",
        ),
        _release("v1.2.4-dev.1", prerelease=True, assets=[_asset("patches-dev.mpp")]),
    ]
    stable = artifact_sync.pick_track_release(releases, "stable", ref, "mpp")
    dev = artifact_sync.pick_track_release(releases, "dev", ref, "mpp")
    assert stable is not None
    assert stable.body == "## What's new\n\n- shiny thing"
    assert dev is not None
    assert dev.body == ""


def test_changelog_entry_and_document_format():
    """Entries render target/tag metadata; empty bodies get a placeholder."""
    target = artifact_sync.SourceTarget(
        group="ecosystem:sample",
        kind="ecosystem",
        name="sample",
        folder="Patches/sample",
        repos=(),
        asset_mode="mpp",
    )
    rel = artifact_sync.TrackRelease(
        track="stable",
        tag="v1.2.3",
        repo_url="https://github.com/example/repo",
        forge="github",
        published_at="2026-11-29T00:00:00Z",
        assets=(artifact_sync.SelectedAsset("patches-1.2.3.mpp", "https://x/y"),),
        body="Release notes here",
    )
    entry = artifact_sync._changelog_entry(target, rel)
    assert entry.startswith("## sample v1.2.3")
    assert "- Repository: https://github.com/example/repo" in entry
    assert "- Track: stable" in entry
    assert entry.endswith("Release notes here")

    empty_rel = artifact_sync.TrackRelease(
        track="dev",
        tag="v2.0.0-dev.1",
        repo_url="https://github.com/example/repo",
        forge="github",
        published_at="",
        assets=(),
    )
    empty_entry = artifact_sync._changelog_entry(target, empty_rel)
    assert empty_entry.endswith("_No changelog provided._")
    assert "- Published: unknown" in empty_entry

    document = artifact_sync._build_changelog_document(
        "stable", [entry, empty_entry], "2026-12-01T00:00:00+00:00"
    )
    assert document.startswith("# Ecosystem Artifacts Changelogs (stable)")
    assert "Generated: 2026-12-01T00:00:00+00:00" in document
    assert document.count("\n## ") == 2
    assert artifact_sync._build_changelog_document("dev", [], "now") == ""

    crlf_rel = artifact_sync.TrackRelease(
        track="stable",
        tag="v9.9.9",
        repo_url=rel.repo_url,
        forge="github",
        published_at="2026-01-01T00:00:00Z",
        assets=(),
        body="one\r\ntwo\rthree",
    )
    crlf_entry = artifact_sync._changelog_entry(target, crlf_rel)
    assert "\r" not in crlf_entry
    assert crlf_entry.endswith("one\ntwo\nthree")


def test_plan_target_files_disambiguates_colliding_asset_names():
    """Unversioned asset names shared by stable & dev get `-stable`/`-dev` tags."""
    ref = artifact_sync.parse_repo_url("example/repo")
    target = artifact_sync.SourceTarget(
        group="ecosystem:sample",
        kind="ecosystem",
        name="sample",
        folder="Patches/sample",
        repos=(ref,),
        asset_mode="mpp",
    )
    resolved = {
        "stable": artifact_sync.TrackRelease(
            track="stable",
            tag="v1.0.0",
            repo_url=ref.url,
            forge="github",
            published_at="",
            assets=(artifact_sync.SelectedAsset("patches.mpp", "https://example.com/s.mpp", 10),),
        ),
        "dev": artifact_sync.TrackRelease(
            track="dev",
            tag="v1.1.0-dev.1",
            repo_url=ref.url,
            forge="github",
            published_at="",
            assets=(artifact_sync.SelectedAsset("patches.mpp", "https://example.com/d.mpp", 10),),
        ),
    }
    planned = artifact_sync.plan_target_files(target, resolved)
    assert [p.path_in_repo for p in planned["stable"]] == [
        "Patches/sample/patches-stable.mpp"
    ]
    assert [p.path_in_repo for p in planned["dev"]] == [
        "Patches/sample/patches-dev.mpp"
    ]


def test_resolve_target_tracks_uses_gitea_fallback_when_github_fails(monkeypatch):
    """Falls back cleanly to a Gitea mirror if GitHub fails or returns 403/404."""
    gh = artifact_sync.parse_repo_url("kveld9/kveld-morphe-patches")
    gt = artifact_sync.parse_repo_url("https://git.kvkdns.org/kveld9/kveld-morphe-patches")
    target = artifact_sync.SourceTarget(
        group="ecosystem:kveld9",
        kind="ecosystem",
        name="kveld9",
        folder="Patches/kveld9",
        repos=(gh, gt),
        asset_mode="mpp",
    )

    def _fake_fetch(_session, ref, github_token=""):
        del github_token
        if ref.forge == "github":
            raise RuntimeError("GitHub returned 403")
        return [
            _release(
                "v2.13.0-experimental.7",
                prerelease=True,
                assets=[_asset("patches-2.13.0-experimental.7.mpp")],
            )
        ]

    monkeypatch.setattr(artifact_sync, "fetch_repo_releases", _fake_fetch)
    resolved, errors = artifact_sync.resolve_target_tracks(
        requests.Session(), target
    )
    assert "dev" in resolved
    assert resolved["dev"].forge == "gitea"
    assert resolved["dev"].tag == "v2.13.0-experimental.7"
    assert len(errors) == 1


def test_publish_changelog_rejects_traversal_paths(monkeypatch, tmp_path):
    """Traversal sequences in changelog paths are refused before staging."""
    api = _MockHfApi([])
    _patch_fake_hf(monkeypatch, api)
    pub = artifact_sync.ArtifactPublisher(
        "chihafuyu/ZeNiX",
        "hf_tok",
        enabled=True,
        prune_old_versions=False,
        work_dir=tmp_path,
    )
    # Traversal in the remote path is refused outright: no local
    # staging file and nothing uploaded, for either separator style.
    assert pub.publish_changelog("../evil.md", "x", "msg") is False
    assert pub.publish_changelog("..\\evil-win.md", "x", "msg") is False
    assert pub.publish_changelog("/abs.md", "x", "msg") is False
    assert pub.publish_changelog("..", "x", "msg") is False
    assert not (tmp_path / "evil.md").exists()
    assert not (tmp_path / "evil-win.md").exists()
    # A legitimate nested repo path still uploads, flattened locally.
    assert (
        pub.publish_changelog("Patches/sample/changelogs-stable.md", "x", "msg")
        is True
    )
    assert (
        tmp_path / "changelogs" / "Patches__sample__changelogs-stable.md"
    ).exists()
    assert api.uploaded_files == ["Patches/sample/changelogs-stable.md"]


def test_publish_changelog_skips_present_remote_when_requested(
    monkeypatch, tmp_path
):
    """Identical remote changelogs are skipped; edited notes refresh."""
    remote_file = tmp_path / "remote-changelog.md"
    remote_file.write_text("same-content", encoding="utf-8")
    api = _MockHfApi(["Patches/sample/changelogs-stable.md"])
    _patch_fake_hf(monkeypatch, api)
    monkeypatch.setattr(
        artifact_sync, "_hf_hub_download", lambda **_kw: str(remote_file)
    )
    pub = artifact_sync.ArtifactPublisher(
        "chihafuyu/ZeNiX",
        "hf_tok",
        enabled=True,
        prune_old_versions=False,
        work_dir=tmp_path,
    )
    assert pub.prepare() is True
    assert (
        pub.publish_changelog(
            "Patches/sample/changelogs-stable.md",
            "same-content",
            "msg",
            skip_if_present=True,
        )
        is True
    )
    assert not api.uploaded_files
    # Edited upstream notes for the same tag still refresh the mirror.
    assert (
        pub.publish_changelog(
            "Patches/sample/changelogs-stable.md",
            "edited-content",
            "msg",
            skip_if_present=True,
        )
        is True
    )
    assert api.uploaded_files == ["Patches/sample/changelogs-stable.md"]
    # Without the flag (freshly uploaded track) it always updates.
    assert (
        pub.publish_changelog(
            "Patches/sample/changelogs-stable.md", "same-content", "msg"
        )
        is True
    )
    assert api.uploaded_files == [
        "Patches/sample/changelogs-stable.md",
        "Patches/sample/changelogs-stable.md",
    ]


def test_publish_changelogs_batches_into_one_commit(monkeypatch, tmp_path):
    """Staged changelogs land in a single create_commit."""
    api = _MockHfApi([])
    _patch_fake_hf(monkeypatch, api)
    pub = artifact_sync.ArtifactPublisher(
        "chihafuyu/ZeNiX",
        "hf_tok",
        enabled=True,
        prune_old_versions=False,
        work_dir=tmp_path,
    )
    assert pub.prepare() is True
    failures = pub.publish_changelogs(
        [
            ("Patches/a/changelogs-stable.md", "one\n"),
            ("Patches/b/changelogs-dev.md", "two\n"),
        ]
    )
    assert failures == 0
    assert len(api.commits) == 1
    assert api.commits[0][1] == [
        "Patches/a/changelogs-stable.md",
        "Patches/b/changelogs-dev.md",
    ]
    assert not api.uploaded_files
    assert "Patches/a/changelogs-stable.md" in pub._remote_files


def test_publish_changelogs_falls_back_per_file(monkeypatch, tmp_path):
    """A failed batch commit retries each changelog individually."""
    api = _MockHfApi([], fail_batch_commit=True)
    _patch_fake_hf(monkeypatch, api)
    pub = artifact_sync.ArtifactPublisher(
        "chihafuyu/ZeNiX",
        "hf_tok",
        enabled=True,
        prune_old_versions=False,
        work_dir=tmp_path,
    )
    assert pub.prepare() is True
    failures = pub.publish_changelogs(
        [
            ("Patches/a/changelogs-stable.md", "one\n"),
            ("Patches/b/changelogs-dev.md", "two\n"),
        ]
    )
    assert failures == 0
    assert api.uploaded_files == [
        "Patches/a/changelogs-stable.md",
        "Patches/b/changelogs-dev.md",
    ]


def test_build_summary_includes_changelog_failures():
    """Changelog upload failures are visible in the summary counts."""
    args = SimpleNamespace(dry_run=False, no_upload=False)
    summary = artifact_sync._build_summary(
        "o/r", args, [], {}, [], changelog_failures=2
    )
    assert summary["counts"]["changelog_failures"] == 2
    default = artifact_sync._build_summary("o/r", args, [], {}, [])
    assert default["counts"]["changelog_failures"] == 0


def test_write_changelog_files_removes_stale_tracks(tmp_path):
    """Tracks absent from this run have their stale local file removed."""
    stale = tmp_path / "changelogs-dev.md"
    stale.write_text("old", encoding="utf-8")
    artifact_sync._write_changelog_files(tmp_path, {"stable": "# S\n"})
    assert (tmp_path / "changelogs-stable.md").read_text(
        encoding="utf-8"
    ) == "# S\n"
    assert not stale.exists()
    # Dry runs pass prune_stale=False and must not delete prior files.
    stale.write_text("old", encoding="utf-8")
    artifact_sync._write_changelog_files(
        tmp_path, {"stable": "# S2\n"}, prune_stale=False
    )
    assert stale.exists()
    assert (tmp_path / "changelogs-stable.md").read_text(
        encoding="utf-8"
    ) == "# S2\n"


def test_verify_downloaded_artifact_checks_zip_size_and_sha256(tmp_path):
    """Rejects non-ZIP / mismatched-size / wrong-digest files."""
    payload = _make_zip_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    good = tmp_path / "patches-1.0.0.mpp"
    good.write_bytes(payload)

    asset_ok = artifact_sync.SelectedAsset(
        name="patches-1.0.0.mpp",
        download_url="https://example.com/p.mpp",
        size=len(payload),
        sha256=digest,
    )
    size, sha = artifact_sync.verify_downloaded_artifact(str(good), asset_ok, "mpp")
    assert size == len(payload)
    assert sha == digest

    bad_sha = artifact_sync.SelectedAsset(
        name="patches-1.0.0.mpp",
        download_url="https://example.com/p.mpp",
        size=len(payload),
        sha256="0" * 64,
    )
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        artifact_sync.verify_downloaded_artifact(str(good), bad_sha, "mpp")

    bad_zip = tmp_path / "broken.mpp"
    bad_zip.write_bytes(b"<html>404</html>")
    with pytest.raises(RuntimeError, match="valid ZIP"):
        artifact_sync.verify_downloaded_artifact(
            str(bad_zip),
            artifact_sync.SelectedAsset("broken.mpp", "https://example.com/b.mpp", 16),
            "mpp",
        )


def test_publisher_prunes_only_superseded_track_versions_under_patches(
    monkeypatch, tmp_path
):
    """Older track versions are pruned only inside Patches/ after replacement succeeds."""
    existing_manifest = {
        "schema": 1,
        "repo": "chihafuyu/ZeNiX",
        "artifacts": {
            "Patches/morphe/patches-1.4.0.mpp": {
                "group": "ecosystem:morphe",
                "track": "stable",
                "tag": "v1.4.0",
                "asset_name": "patches-1.4.0.mpp",
                "size": 100,
                "sha256": "a" * 64,
            },
            "Patches/morphe/patches-2.0.0-dev.1.mpp": {
                "group": "ecosystem:morphe",
                "track": "dev",
                "tag": "v2.0.0-dev.1",
                "asset_name": "patches-2.0.0-dev.1.mpp",
                "size": 100,
                "sha256": "b" * 64,
            },
            "vault_manifest.json": {
                "group": "ecosystem:morphe",
                "track": "stable",
            },
        },
    }
    manifest_local = tmp_path / "remote_manifest.json"
    manifest_local.write_text(json.dumps(existing_manifest), encoding="utf-8")

    fake_api = _MockHfApi(
        [
            "vault_manifest.json",
            "com.twitter.android_12.19.1.apk",
            "Patches/artifacts_manifest.json",
            "Patches/morphe/patches-1.4.0.mpp",
            "Patches/morphe/patches-2.0.0-dev.1.mpp",
        ]
    )
    _patch_fake_hf(monkeypatch, fake_api, manifest_local)

    pub = artifact_sync.ArtifactPublisher(
        "chihafuyu/ZeNiX",
        "hf_test_token",
        enabled=True,
        prune_old_versions=True,
        work_dir=tmp_path,
    )
    assert pub.prepare() is True

    dev_planned = [
        artifact_sync.PlannedFile(
            asset=artifact_sync.SelectedAsset(
                "patches-2.0.0-dev.1.mpp", "https://example.com/dev.mpp", 100, "b" * 64
            ),
            path_in_repo="Patches/morphe/patches-2.0.0-dev.1.mpp",
            resolved_filename="patches-2.0.0-dev.1.mpp",
        )
    ]
    assert pub.is_track_synced("ecosystem:morphe", "dev", "v2.0.0-dev.1", dev_planned)

    new_file = tmp_path / "patches-1.4.1.mpp"
    new_file.write_bytes(b"new-zip")
    pub.register_group_paths(
        "ecosystem:morphe",
        {
            "Patches/morphe/patches-1.4.1.mpp",
            "Patches/morphe/patches-2.0.0-dev.1.mpp",
        },
    )
    uploaded = pub.publish_batch(
        [
            artifact_sync.PendingArtifact(
                group="ecosystem:morphe",
                track="stable",
                tag="v1.4.1",
                path_in_repo="Patches/morphe/patches-1.4.1.mpp",
                local_path=str(new_file),
                size=7,
                metadata={
                    "group": "ecosystem:morphe",
                    "track": "stable",
                    "tag": "v1.4.1",
                    "asset_name": "patches-1.4.1.mpp",
                    "size": 7,
                    "sha256": "c" * 64,
                },
            )
        ]
    )
    assert uploaded == {"Patches/morphe/patches-1.4.1.mpp"}
    pub.mark_track_complete(
        "ecosystem:morphe", "stable", {"Patches/morphe/patches-1.4.1.mpp"}
    )
    pub.mark_track_complete(
        "ecosystem:morphe", "dev", {"Patches/morphe/patches-2.0.0-dev.1.mpp"}
    )

    removed = pub.prune_superseded()
    assert removed == ["Patches/morphe/patches-1.4.0.mpp"]
    assert "vault_manifest.json" not in removed
    assert "Patches/morphe/patches-2.0.0-dev.1.mpp" not in removed

    pub.flush_manifest()
    assert fake_api.uploaded_files == ["Patches/artifacts_manifest.json"]
    saved = json.loads(
        (tmp_path / "manifests" / "artifacts_manifest.json").read_text(encoding="utf-8")
    )
    assert "Patches/morphe/patches-1.4.1.mpp" in saved["artifacts"]
    assert "Patches/morphe/patches-1.4.0.mpp" not in saved["artifacts"]


def test_publisher_refuses_pruning_if_manifest_is_unreadable(monkeypatch, tmp_path):
    """Malformed remote manifest disables both pruning and manifest overwrite."""
    bad_manifest = tmp_path / "bad.json"
    bad_manifest.write_text("{not-json", encoding="utf-8")

    fake_api = _MockHfApi(
        [
            "Patches/artifacts_manifest.json",
            "Patches/morphe/patches-1.4.0.mpp",
        ]
    )
    _patch_fake_hf(monkeypatch, fake_api, bad_manifest)

    pub = artifact_sync.ArtifactPublisher(
        "chihafuyu/ZeNiX",
        "hf_tok",
        enabled=True,
        prune_old_versions=True,
        work_dir=tmp_path,
    )
    assert pub.prepare() is True
    assert pub._manifest_loaded is False
    pub.mark_track_complete(
        "ecosystem:morphe", "stable", {"Patches/morphe/patches-1.4.0.mpp"}
    )
    assert not pub.prune_superseded()


def test_run_sync_partial_microg_upload_keeps_old_version_and_writes_summary(
    monkeypatch, tmp_path
):
    """If one asset in a multi-APK track fails to upload, old versions remain."""
    old_manifest = {
        "schema": 1,
        "repo": "chihafuyu/ZeNiX",
        "artifacts": {
            "Patches/MicroG-RE/microg-7.3.0.apk": {
                "group": "tool:MicroG-RE",
                "track": "stable",
                "tag": "7.3.0",
                "asset_name": "microg-7.3.0.apk",
                "size": 10,
            },
            "Patches/morphe/patches-1.3.0.mpp": {
                "group": "ecosystem:morphe",
                "track": "stable",
                "tag": "v1.3.0",
                "asset_name": "patches-1.3.0.mpp",
                "size": 10,
            },
        },
    }
    remote_manifest_path = tmp_path / "remote_manifest.json"
    remote_manifest_path.write_text(json.dumps(old_manifest), encoding="utf-8")

    zip_bytes = _make_zip_bytes()
    digest = hashlib.sha256(zip_bytes).hexdigest()

    fake_repo_map = tmp_path / "repo_map.json"
    fake_repo_map.write_text(
        json.dumps({"morphe": {"repo_url": "MorpheApp/morphe-patches"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(artifact_sync, "REPO_MAP_PATH", fake_repo_map)

    def _fake_fetch(_session, ref, github_token=""):
        del github_token
        if "morphe-patches" in ref.repo_path:
            return [
                _release(
                    "v1.4.1",
                    prerelease=False,
                    assets=[_asset("patches-1.4.1.mpp", size=len(zip_bytes), digest=f"sha256:{digest}")],
                )
            ]
        return [
            _release(
                "7.4.0",
                prerelease=False,
                assets=[
                    _asset("microg-7.4.0.apk", size=len(zip_bytes), digest=f"sha256:{digest}"),
                    _asset("microg-7.4.0-noicon.apk", size=len(zip_bytes), digest=f"sha256:{digest}"),
                ],
            )
        ]

    def _fake_download(_session, _asset_dict, output):
        Path(output).write_bytes(zip_bytes)

    monkeypatch.setattr(artifact_sync, "fetch_repo_releases", _fake_fetch)
    monkeypatch.setattr(artifact_sync._GITEA_FETCH, "_download_asset", _fake_download)

    fake_api = _MockHfApi(
        [
            "Patches/artifacts_manifest.json",
            "Patches/MicroG-RE/microg-7.3.0.apk",
            "Patches/morphe/patches-1.3.0.mpp",
        ],
        fail_batch_commit=True,
        fail_upload_suffix="microg-7.4.0-noicon.apk",
    )
    _patch_fake_hf(monkeypatch, fake_api, remote_manifest_path)

    summary_file = tmp_path / "summary.json"
    out_dir = tmp_path / "work"
    exit_code = artifact_sync.main(
        [
            "--ecosystems",
            "morphe",
            "--tools",
            "MicroG-RE",
            "--hf-token",
            "hf_test",
            "--out-dir",
            str(out_dir),
            "--summary-json",
            str(summary_file),
        ]
    )
    assert exit_code == 0
    assert "Patches/morphe/patches-1.3.0.mpp" in fake_api.deleted_paths
    assert "Patches/MicroG-RE/microg-7.3.0.apk" not in fake_api.deleted_paths
    assert "Patches/morphe/patches-1.4.1.mpp" in fake_api.uploaded_files
    # Changelogs mirror only tracks that actually landed in the dataset:
    # morphe uploaded, MicroG-RE partially failed and is excluded.
    assert "Patches/morphe/changelogs-stable.md" in fake_api.uploaded_files
    assert "Patches/MicroG-RE/changelogs-stable.md" not in fake_api.uploaded_files
    stable_changelog = (out_dir / "changelogs-stable.md").read_text(
        encoding="utf-8"
    )
    assert "## morphe v1.4.1" in stable_changelog
    assert "_No changelog provided._" in stable_changelog
    assert "MicroG-RE" not in stable_changelog
    assert not (out_dir / "changelogs-dev.md").exists()

    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["counts"]["pruned_files"] == 1
    assert summary["counts"]["failed_tracks"] == 1
    by_name = {s["name"]: s for s in summary["sources"]}
    assert by_name["morphe"]["tracks"]["stable"]["status"] == "uploaded"
    assert by_name["morphe"]["tracks"]["stable"]["pruned"] == 1
    assert by_name["MicroG-RE"]["tracks"]["stable"]["status"] == "upload_failed"


def test_run_sync_updates_only_changed_changelogs_for_already_synced_tracks(
    monkeypatch, tmp_path
):
    """run_sync skips unchanged changelogs and refreshes edited ones via batch commit."""
    old_manifest = {
        "schema": 1,
        "repo": "chihafuyu/ZeNiX",
        "artifacts": {
            "Patches/morphe/patches-1.4.1.mpp": {
                "group": "ecosystem:morphe",
                "track": "stable",
                "tag": "v1.4.1",
                "asset_name": "patches-1.4.1.mpp",
                "size": 10,
            },
            "Patches/hyzor/patches-2.0.0.mpp": {
                "group": "ecosystem:hyzor",
                "track": "stable",
                "tag": "v2.0.0",
                "asset_name": "patches-2.0.0.mpp",
                "size": 10,
            },
        },
    }
    remote_files_map = {
        artifact_sync.MANIFEST_PATH: tmp_path / "manifest.json",
        "Patches/morphe/changelogs-stable.md": tmp_path / "morphe-cl.md",
        "Patches/hyzor/changelogs-stable.md": tmp_path / "hyzor-cl.md",
    }
    remote_files_map[artifact_sync.MANIFEST_PATH].write_text(
        json.dumps(old_manifest), encoding="utf-8"
    )

    fake_repo_map = tmp_path / "repo_map.json"
    fake_repo_map.write_text(
        json.dumps(
            {
                "morphe": {"repo_url": "MorpheApp/morphe-patches"},
                "hyzor": {"repo_url": "hyzor/hyzor-morphe-patches"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(artifact_sync, "REPO_MAP_PATH", fake_repo_map)

    morphe_rel = _release(
        "v1.4.1",
        prerelease=False,
        assets=[_asset("patches-1.4.1.mpp", size=10)],
        body="Unchanged notes",
    )
    morphe_rel["published_at"] = "2026-12-01T00:00:00Z"
    hyzor_rel = _release(
        "v2.0.0",
        prerelease=False,
        assets=[_asset("patches-2.0.0.mpp", size=10)],
        body="Line one\r\nUpdated notes",
    )
    hyzor_rel["published_at"] = "2026-12-02T00:00:00Z"

    # Populate remote morphe changelog identically to the generated entry;
    # leave hyzor remote changelog stale so only hyzor refreshes.
    morphe_target = artifact_sync.build_ecosystem_targets(fake_repo_map, "morphe")[0]
    morphe_entry = artifact_sync._changelog_entry(
        morphe_target,
        artifact_sync.TrackRelease(
            track="stable",
            tag="v1.4.1",
            repo_url=morphe_target.repos[0].url,
            forge="github",
            published_at="2026-12-01T00:00:00Z",
            assets=(artifact_sync.SelectedAsset("patches-1.4.1.mpp", "", 10),),
            body="Unchanged notes",
        ),
    )
    remote_files_map["Patches/morphe/changelogs-stable.md"].write_text(
        morphe_entry + "\n", encoding="utf-8"
    )
    remote_files_map["Patches/hyzor/changelogs-stable.md"].write_text(
        "## hyzor v2.0.0\n\nOld body\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        artifact_sync,
        "fetch_repo_releases",
        lambda _s, ref, github_token="": [morphe_rel]
        if "MorpheApp/" in ref.repo_path
        else [hyzor_rel],
    )

    fake_api = _MockHfApi(
        [
            artifact_sync.MANIFEST_PATH,
            "Patches/morphe/patches-1.4.1.mpp",
            "Patches/hyzor/patches-2.0.0.mpp",
            "Patches/morphe/changelogs-stable.md",
            "Patches/hyzor/changelogs-stable.md",
        ]
    )
    _patch_fake_hf(monkeypatch, fake_api)
    monkeypatch.setattr(
        artifact_sync,
        "_hf_hub_download",
        lambda **kw: str(remote_files_map[kw["filename"]]),
    )

    out_dir = tmp_path / "work"
    summary_file = tmp_path / "summary.json"
    exit_code = artifact_sync.main(
        [
            "--ecosystems",
            "morphe,hyzor",
            "--tools",
            "none",
            "--hf-token",
            "hf_test",
            "--keep-files",
            "--out-dir",
            str(out_dir),
            "--summary-json",
            str(summary_file),
        ]
    )

    assert exit_code == 0
    assert fake_api.commits == [
        (
            "chore(patches): update 1 changelog file(s)",
            ["Patches/hyzor/changelogs-stable.md"],
        )
    ]
    assert not fake_api.uploaded_files
    staged_bytes = (
        out_dir / "changelogs" / "Patches__hyzor__changelogs-stable.md"
    ).read_bytes()
    assert b"\r" not in staged_bytes
    assert b"Line one\nUpdated notes\n" in staged_bytes
    local_bytes = (out_dir / "changelogs-stable.md").read_bytes()
    assert b"\r" not in local_bytes
    assert b"## morphe v1.4.1" in local_bytes
    assert b"## hyzor v2.0.0" in local_bytes

    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["counts"]["skipped_files"] == 2
    assert summary["counts"]["changelog_failures"] == 0

"""Tests for hf_upload's failure reporting."""

from __future__ import annotations

# The uploader is exercised through its public main() entry point with the
# HuggingFace client replaced by an in-memory fake.
# pylint: disable=protected-access

import importlib.util
import sys
from pathlib import Path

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


HF_UPLOAD = _load_module(
    "builder_hf_upload", ".github/scripts/hf_upload.py"
)


class _FakeApi:
    """HfApi stand-in whose upload_file can be toggled to fail."""

    fail_uploads = False
    uploaded: list[str] = []

    def __init__(self, token=None):
        """Records the token the production code passed through."""
        self.token = token

    def upload_file(self, **kwargs):
        """Either records the upload or raises like a network failure."""
        if self.fail_uploads:
            raise RuntimeError("simulated upload failure")
        self.uploaded.append(kwargs["path_in_repo"])


@pytest.fixture(autouse=True)
def _reset_fake_api(monkeypatch):
    """Isolates fake-api state and the uploader's environment."""
    _FakeApi.fail_uploads = False
    _FakeApi.uploaded = []
    monkeypatch.setattr(HF_UPLOAD, "HfApi", _FakeApi)
    monkeypatch.setenv("ECOSYSTEM", "morphe")
    monkeypatch.setenv("HF_TOKEN", "hf-test-token")
    monkeypatch.setenv("HF_DATASET_ID", "owner/dataset")


def _make_output(tmp_path, monkeypatch, names=("app.apk",)):
    """Creates the ecosystem Output directory the uploader scans."""
    monkeypatch.chdir(tmp_path)
    out_dir = tmp_path / "morphe" / "Output"
    out_dir.mkdir(parents=True)
    for name in names:
        (out_dir / name).write_bytes(b"PK\x03\x04fake-apk")
    return out_dir


def test_hf_upload_exits_nonzero_when_an_upload_fails(tmp_path, monkeypatch):
    """A failed upload must fail the step, not just log an error."""
    _make_output(tmp_path, monkeypatch)
    _FakeApi.fail_uploads = True
    with pytest.raises(SystemExit) as exc_info:
        HF_UPLOAD.main()
    assert exc_info.value.code == 1


def test_hf_upload_exits_zero_when_all_uploads_succeed(tmp_path, monkeypatch):
    """Successful uploads complete without exiting nonzero."""
    _make_output(tmp_path, monkeypatch, names=("a.apk", "b.apk"))
    HF_UPLOAD.main()
    assert _FakeApi.uploaded == ["morphe/a.apk", "morphe/b.apk"]

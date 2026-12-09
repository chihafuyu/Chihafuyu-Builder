"""Unit tests for the interactive Telegram session generator."""

from __future__ import annotations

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


GENERATE_SESSION = _load_module(
    "builder_generate_session", "generate_session.py"
)


def _fake_main_factory(record):
    """Builds an async main() stand-in recording its credentials."""

    async def fake_main(api_id, api_hash):
        record.append((api_id, api_hash))

    return fake_main


def _input_feed(monkeypatch, answers):
    """Replaces builtins.input with an iterator over canned answers."""
    iterator = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(iterator))


def test_run_generator_passes_credentials_to_main(monkeypatch):
    """Happy path: parsed API_ID and raw hash reach the async flow."""
    record = []
    monkeypatch.setattr(
        GENERATE_SESSION, "main", _fake_main_factory(record)
    )
    _input_feed(monkeypatch, ["12345", "hash-value", ""])
    GENERATE_SESSION.run_generator()
    assert record == [(12345, "hash-value")]


def test_run_generator_rejects_non_integer_api_id(monkeypatch):
    """A non-numeric API_ID exits 1 without starting the login flow."""
    record = []
    monkeypatch.setattr(
        GENERATE_SESSION, "main", _fake_main_factory(record)
    )
    _input_feed(monkeypatch, ["not-a-number", ""])
    with pytest.raises(SystemExit) as exc_info:
        GENERATE_SESSION.run_generator()
    assert exc_info.value.code == 1
    assert not record


def test_run_generator_login_failure_exits_one(monkeypatch):
    """Login errors are reported and exit 1, not a bare traceback."""
    async def failing_main(_api_id, _api_hash):
        raise RuntimeError("bad credentials")

    monkeypatch.setattr(GENERATE_SESSION, "main", failing_main)
    _input_feed(monkeypatch, ["12345", "hash-value", ""])
    with pytest.raises(SystemExit) as exc_info:
        GENERATE_SESSION.run_generator()
    assert exc_info.value.code == 1


def test_run_generator_tolerates_eof_everywhere(monkeypatch):
    """Closed stdin (Ctrl+D / redirected input) exits cleanly with code 1."""

    def closed_input(_prompt=""):
        raise EOFError

    async def failing_main(_api_id, _api_hash):
        raise AssertionError("login must not start without credentials")

    monkeypatch.setattr(GENERATE_SESSION, "main", failing_main)
    monkeypatch.setattr("builtins.input", closed_input)
    with pytest.raises(SystemExit) as exc_info:
        GENERATE_SESSION.run_generator()
    assert exc_info.value.code == 1

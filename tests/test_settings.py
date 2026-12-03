import json
import subprocess

import pytest

from polypack_mcp.board import agents, settings


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "dispatcher.json"
    path.write_text(json.dumps({"projects": {}, "agents": {"codex": ["codex", "x.approval_mode=1"]}}))
    monkeypatch.setenv("POLYPACK_BOARD_CONFIG", str(path))
    return lambda: json.loads(path.read_text())


def runner(replies=None, calls=None):
    def run(argv, **_):
        if calls is not None:
            calls.append(argv)
        out = next((v for k, v in (replies or {}).items() if k in argv), "")
        return subprocess.CompletedProcess(argv, 0, out, "")
    return run


def test_dispatcher_settings_are_validated(config):
    settings.change("max_concurrent", "3")
    settings.change("routing", "rotate")
    assert config()["max_concurrent"] == 3 and config()["routing"] == "rotate"
    for key, value in [("max_concurrent", "0"), ("max_concurrent", "9"), ("routing", "x"), ("url", "http://x")]:
        with pytest.raises(ValueError):
            settings.change(key, value)


def test_the_hourly_launch_limit_can_be_turned_off(config):
    settings.change("launch_limit", "off")
    assert config()["launch_limit"] is False
    settings.change("launch_limit", "on")
    assert config()["launch_limit"] is True
    with pytest.raises(ValueError):
        settings.change("launch_limit", "0")


def test_librarian_on_refreshes_codex_and_needs_a_key(config):
    with pytest.raises(ValueError, match="signing key"):
        settings.change("librarian", "on", has_key=False)
    settings.change("librarian", "on")
    assert config()["librarian_hours"] == 24 and config()["agents"]["codex"] == agents.launch_argv("codex")
    settings.change("librarian", "off")
    assert config()["librarian_hours"] == 0


def test_semantic_status_and_background_setup():
    wired = {"Environment": "Environment=POLYPACK_MCP_EMBEDDING_URL=x"}
    assert settings.semantic_status(runner(wired), lambda: "m")["state"] == "on"
    assert settings.semantic_status(runner(wired), lambda: None)["state"] == "failed"
    assert settings.semantic_status(runner(), lambda: None)["state"] == "off"
    assert settings.semantic_status(runner({"is-active": "activating"}))["state"] == "installing"
    calls = []
    settings.set_semantic(True, runner({"ExecStart": "argv[]=/x --store /data/s ;"}, calls))
    assert calls[-1][0] == "systemd-run" and calls[-1][-2:] == ["--store", "/data/s"]

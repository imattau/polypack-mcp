import json
import subprocess

import pytest

from polypack_mcp.board import agents

SCRIPT = '''
claude | claude-code) agent="claude"; name="Claude Code" ;;
agy | gemini) agent="agy"; name="Antigravity"; agent_package="antigravity-cli" ;;
mcode) agent="mcode"; name="MiniMax Code"; agent_tool="npm:@minimax-ai/code"; agent_package="$agent_tool[x=y]" ;;
newthing) agent="newthing"; name="New Thing" ;;
'''


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("POLYPACK_BOARD_CONFIG", str(tmp_path / "board/dispatcher.json"))
    monkeypatch.setattr(agents, "catalog", lambda: agents.parse_catalog(SCRIPT))
    return tmp_path


def here(name, tool):
    return True


def test_catalog_is_read_from_the_omarchy_script():
    found = agents.parse_catalog(SCRIPT)
    assert found["agy"] == ("Antigravity", "antigravity-cli")
    assert found["mcode"] == ("MiniMax Code", "npm:@minimax-ai/code")
    assert found["newthing"] == ("New Thing", "newthing")


def test_offer_add_remove(home, tmp_path):
    calls = []

    def run(argv, **_):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    offered = [r["name"] for r in agents.discover(here) if r["offer"]]
    assert offered == ["agy", "claude"]
    agents.add("claude", "http://x/mcp/", run, here)
    agents.add("agy", "http://x/mcp/", run, here)
    config = json.loads(agents.config_path().read_text())
    assert calls[0][-1] == "http://x/mcp/"
    assert set(config["agents"]) == {"claude", "agy"}
    assert not any("skip" in part or "bypass" in part for argv in config["agents"].values() for part in argv)
    agents.remove("agy")
    assert not any(r["offer"] for r in agents.discover(here))
    with pytest.raises(ValueError):
        agents.remove("claude")


def test_failed_connect_changes_nothing(home):
    def run(argv, **_):
        return subprocess.CompletedProcess(argv, 1, "", "boom")

    with pytest.raises(ValueError, match="boom"):
        agents.add("claude", "u", run, here)
    assert not agents.config_path().exists()
    with pytest.raises(ValueError, match="not supported"):
        agents.add("newthing", "u", run, here)


def test_each_offer_is_announced_once(home, tmp_path):
    rows = agents.discover(here)
    assert len(agents.new_offers(tmp_path / "state", rows)) == 2
    assert agents.new_offers(tmp_path / "state", rows) == []

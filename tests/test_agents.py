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
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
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


def test_agents_without_permission_prompts_need_explicit_consent(home, monkeypatch):
    def run(argv, **_):
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(agents, "catalog", lambda: {"pi": ("Pi", "pi")})
    row = agents.discover(here)[0]
    assert row["unguarded"] and not row["offer"]
    with pytest.raises(ValueError, match="no permission prompts"):
        agents.add("pi", "http://x/mcp/", run, here)
    assert not agents.config_path().exists()
    agents.add("pi", "http://x/mcp/", run, here, allow_unguarded=True)
    assert "pi" in json.loads(agents.config_path().read_text())["agents"]


def test_amp_prompt_is_never_part_of_the_shell_script():
    argv = agents.launch_argv("amp")
    assert argv[-1] == "{prompt}" and sum("{prompt}" in part for part in argv) == 1


def test_hermes_marker_only_matches_under_mcp_servers(home):
    config = home / ".hermes/config.yaml"
    config.parent.mkdir()
    config.write_text("other:\n  polypack:\n    x: 1\n")
    assert not agents.is_connected("hermes")
    config.write_text("mcp_servers:\n  ncc:\n    url: a\n\n  polypack:\n    url: b\n")
    assert agents.is_connected("hermes")
    config.write_text("mcp_servers:\n  ncc:\n    url: a\nother:\n  polypack:\n")
    assert not agents.is_connected("hermes")


def test_only_agents_omarchy_reports_are_listed_or_offered(home, monkeypatch, tmp_path):
    usage = tmp_path / "usage"
    usage.mkdir()
    monkeypatch.setattr(agents.routing, "usage_dir", lambda: usage)
    (usage / "claude.json").write_text(json.dumps({"limits": [{"label": "x"}]}))
    (usage / "agy.json").write_text(json.dumps({"ready": False, "limits": [], "totalPrompts": 0}))
    rows = {r["name"]: r for r in agents.discover(here)}
    assert rows["claude"]["listed"] and rows["claude"]["offer"]
    assert not rows["agy"]["listed"] and not rows["agy"]["offer"]
    assert not rows["newthing"]["listed"]

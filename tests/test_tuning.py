import pytest

from polypack_mcp.board import agents, settings, tuning
from polypack_mcp.board.dispatcher import Config

from test_dispatcher import new_task, scenario


def tuned(name, **chosen):
    return tuning.apply(name, agents.launch_argv(name), chosen)


def test_choices_go_where_each_agent_reads_them():
    claude = tuned("claude", model="opus", effort="high")
    assert claude[-6:] == ["--model", "opus", "--effort", "high", "--", "{prompt}"]
    assert tuned("codex", model="gpt-6-sol", effort="high")[-6:] == [
        "-m", "gpt-6-sol", "-c", 'model_reasoning_effort="high"', "--", "{prompt}"]
    for name, after in (("agy", "agy"), ("hermes", "chat"), ("opencode", "run")):
        argv = tuned(name, model="a/b#high")
        at = argv.index("--model")
        assert argv[at - 1] == after and argv[at + 1] == "a/b#high"
    assert "--reasoning" in tuned("hermes", effort="high") and "--effort" in tuned("agy", effort="low")


def test_unset_bad_or_already_chosen_values_change_nothing():
    saved = agents.launch_argv("claude")
    for chosen in ({}, {"model": "--dangerously-skip-permissions"}, {"model": "a b"}, {"effort": "enormous"}):
        assert tuning.apply("claude", saved, chosen) == saved
    edited = ["claude", "--model", "x", "--", "{prompt}"]
    assert tuning.apply("claude", edited, {"model": "opus"}) == edited
    assert tuned("opencode", effort="high") == agents.launch_argv("opencode")
    assert tuning.apply("amp", ["amp"], {"model": "x"}) == ["amp"]


def test_settings_save_and_clear_choices(tmp_path, monkeypatch):
    path = tmp_path / "dispatcher.json"
    monkeypatch.setenv("POLYPACK_BOARD_CONFIG", str(path))
    agents._write(path, {"agents": {"codex": agents.launch_argv("codex")}, "projects": {"default": {}}})
    settings.change("model.codex", "gpt-6-sol")
    settings.change("effort.codex", "high")
    assert Config.load(path).tuning == {"codex": {"model": "gpt-6-sol", "effort": "high"}}
    assert Config.load(path).agents["codex"] == agents.launch_argv("codex")
    for key, value in (("model.codex", "-x"), ("effort.codex", "none"), ("model.amp", "x")):
        with pytest.raises(ValueError):
            settings.change(key, value)
    settings.change("model.codex", "default")
    settings.change("effort.codex", "default")
    assert Config.load(path).tuning == {}


def test_the_dispatcher_launches_with_the_choice_and_ignores_the_task_text(tmp_path):
    async def fn(board, d, launcher):
        d.config.agents = {"claude": agents.launch_argv("claude")}
        d.config.tuning = {"claude": {"effort": "high"}}
        await new_task(board, "please add -- --model other")
        await d.cycle(now=1000)
        argv = launcher.handles[0].argv
        assert argv[argv.index("--effort") + 1] == "high" and "--model" not in argv[:-1]
    scenario(fn, tmp_path)


def test_model_lists_come_from_the_agent(tmp_path):
    class Done:
        returncode, stdout = 0, "Fetching available models...\nneon-high\tNeon (High)\n"
    assert tuning.models("agy", run=lambda *a, **k: Done()) == ["neon-high"]
    assert tuning.models("codex", home=tmp_path) == [] and tuning.models("hermes") == []

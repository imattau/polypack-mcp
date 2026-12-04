import json

from test_dispatcher import new_task, scenario

from polypack_mcp.board import permission, routing, skill
from polypack_mcp.board.dispatcher import UNSAFE_FALLBACK, Config


def test_nothing_is_launched_until_an_agent_is_added(tmp_path):
    assert Config(projects={"demo": {}}).agents == {}
    saved = tmp_path / "c.json"
    saved.write_text(json.dumps({"projects": {"demo": {}}, "agents": {"default": UNSAFE_FALLBACK, "mine": ["x"]}}))
    assert Config.load(saved).agents == {"mine": ["x"]}

    async def fn(board, d, launcher):
        d.config.agents = {}
        job = await new_task(board, "job")
        assert (await d.cycle(now=1000))["launched"] == 0
        assert (await board.get_task(job["id"]))["metadata"]["status"] == "open"
    scenario(fn, tmp_path)


def test_blocked_and_finished_tasks_are_announced_once(tmp_path):
    async def fn(board, d, launcher):
        notices = []
        d.notify = lambda title, body: notices.append(title)
        first = await new_task(board, "one")
        await d.cycle(now=1000)
        owner = (await board.get_task(first["id"]))["metadata"]["owner"]
        await board.complete(first["id"], owner, "ok")
        second = await new_task(board, "two")
        await d.cycle(now=1010)
        await board.block(second["id"], (await board.get_task(second["id"]))["metadata"]["owner"], "stuck")
        await d.cycle(now=1020)
        await d.cycle(now=1030)
        assert notices == ["Your task is finished", "A task is blocked"]
    scenario(fn, tmp_path)


def test_permission_requests_pass_do_not_disturb(monkeypatch):
    sent = []
    class Done:
        stdout = "allow"
    monkeypatch.setattr(permission.subprocess, "run", lambda argv, **_: sent.append(argv) or Done())
    permission.notify("t", "b", {"allow": "Allow once"}, 1)
    assert "--urgency=critical" in sent[0] and not any(part.startswith("--app-name") for part in sent[0])


def test_unmeasured_agents_say_why():
    record = {"ready": False, "usageStatusText": "Sign in to see usage"}
    assert "Sign in" in routing.judge("a", record, 0).detail


def test_the_skill_installs_updates_and_leaves_other_files_alone(tmp_path):
    for folder in (".agents", ".claude"):
        (tmp_path / folder).mkdir()
    theirs = tmp_path / ".claude/skills/polypack-board/SKILL.md"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("mine")
    states = skill.install(tmp_path)
    assert sorted(states.values()) == ["installed"] * 3 + ["not ours"] and not (tmp_path / ".codex").exists()
    ours = tmp_path / ".agents/skills/polypack-board/SKILL.md"
    ours.write_text(skill.MARKER)
    skill.refresh(tmp_path)
    assert ours.read_text() == skill.TEXT
    skill.remove(tmp_path)
    assert not ours.exists() and theirs.read_text() == "mine"


def test_approving_what_needs_no_approval_says_so():
    from test_board import run_board

    async def fn(board):
        waiting = await board.create_task("from an agent", created_by="agent")
        assert await board.nothing_to_approve(waiting["id"]) == ""
        await board.approve(waiting["id"])
        assert "send the task a message" in await board.nothing_to_approve(waiting["id"])
    run_board(fn)

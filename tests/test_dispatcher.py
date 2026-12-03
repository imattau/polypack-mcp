import asyncio
import time

import pytest

from mcp.shared.memory import create_connected_server_and_client_session
from polypack_mcp.board import Board
from polypack_mcp.board.caller import SessionCaller
from polypack_mcp.board.core import board_context
from polypack_mcp.board.dispatcher import Config, Dispatcher, build_prompt
from polypack_mcp.server import create_server

KEY = b"k" * 32
CTX = board_context("demo")


class FakeHandle:
    def __init__(self, argv, cwd):
        self.argv, self.cwd, self.alive, self.exit_code = argv, cwd, True, None

    def poll(self):
        return None if self.alive else (self.exit_code or 0)

    def terminate(self):
        self.alive = False


class FakeLauncher:
    def __init__(self):
        self.handles = []

    def __call__(self, argv, cwd, env=None, log=None):
        self.handles.append(FakeHandle(argv, cwd))
        return self.handles[-1]


def scenario(fn, tmp_path, **cfg):
    async def go():
        async with create_connected_server_and_client_session(create_server()._mcp_server) as session:
            caller = SessionCaller(session)
            config = Config(projects={"demo": {"cwd": "~/Work/demo"}}, agents={"default": ["agent", "{prompt}"]}, **cfg)
            launcher = FakeLauncher()
            dispatcher = Dispatcher(config, caller, KEY, launcher, kill_file=tmp_path / "PAUSE", state_dir=tmp_path / "state")
            return await fn(Board(caller, CTX, KEY), dispatcher, launcher)
    return asyncio.run(go())


async def new_task(board, text, approved=True, **kw):
    t = await board.create_task(text, **kw)
    return await board.approve(t["id"]) if approved else t


def test_launches_only_approved_tasks_and_claims_before_launch(tmp_path):
    async def fn(board, d, launcher):
        approved = await new_task(board, "approved one")
        await new_task(board, "agent proposed", approved=False, created_by="claude")
        assert (await d.cycle(now=1000))["launched"] == 1
        assert len(launcher.handles) == 1
        argv = launcher.handles[0].argv
        assert approved["id"] in argv[1] and "approved one" in argv[1] and "agent proposed" not in argv[1]
        assert launcher.handles[0].cwd.endswith("Work/demo")
        claimed = await board.get_task(approved["id"])
        assert claimed["metadata"]["owner"] == "dispatch:default"
        assert (await d.cycle(now=1001))["launched"] == 0  # nothing else is approved
    scenario(fn, tmp_path)


def test_concurrency_and_hourly_caps(tmp_path):
    async def fn(board, d, launcher):
        for i in range(4):
            await new_task(board, f"job {i}")
        assert (await d.cycle(now=1000))["launched"] == 2  # max_concurrent
        for t in await board.list_tasks("claimed"):
            await board.complete(t["id"], "dispatch:default", "ok")
        assert (await d.cycle(now=1100))["launched"] == 1  # hourly budget of 3 leaves one
        for t in await board.list_tasks("claimed"):
            await board.complete(t["id"], "dispatch:default", "ok")
        assert (await d.cycle(now=1200))["launched"] == 0  # budget exhausted
        assert (await d.cycle(now=1000 + 3601))["launched"] == 1  # window rolled over
    scenario(fn, tmp_path, max_concurrent=2, max_launches_per_hour=3)


def test_kill_switch_terminates_and_blocks_launches(tmp_path):
    async def fn(board, d, launcher):
        await new_task(board, "running")
        await d.cycle(now=1000)
        (tmp_path / "PAUSE").touch()
        await new_task(board, "waiting")
        stats = await d.cycle(now=1001)
        assert stats["terminated"] == 1 and stats["launched"] == 0
        assert not launcher.handles[0].alive
    scenario(fn, tmp_path)


def test_cancel_terminates_the_agent(tmp_path):
    async def fn(board, d, launcher):
        task = await new_task(board, "to cancel")
        await d.cycle(now=1000)
        await board.control(task["id"], "cancel")
        assert (await d.cycle(now=1001))["terminated"] == 1
        assert not launcher.handles[0].alive and len(launcher.handles) == 1
    scenario(fn, tmp_path)


def test_unacknowledged_steer_restarts_agent_with_steer_in_prompt(tmp_path):
    async def fn(board, d, launcher):
        base = time.time()
        task = await new_task(board, "steerable")
        await d.cycle(now=base)
        steer = await board.steer(task["id"], "use backoff")
        await d.cycle(now=steer["createdAt"] + 10)  # within grace: left alone
        assert launcher.handles[0].alive
        stats = await d.cycle(now=steer["createdAt"] + 500)
        assert stats["terminated"] == 1 and not launcher.handles[0].alive
        await d.cycle(now=steer["createdAt"] + 501)
        assert len(launcher.handles) == 2 and "use backoff" in launcher.handles[1].argv[1]
        await d.cycle(now=steer["createdAt"] + 5000)  # still unacknowledged: no restart loop
        assert len(launcher.handles) == 2 and launcher.handles[1].alive
    scenario(fn, tmp_path, steer_grace_seconds=120, lease_seconds=100000, max_run_seconds=100000)


def test_without_the_launch_limit_only_concurrency_holds_tasks_back(tmp_path):
    async def fn(board, d, launcher):
        for i in range(4):
            await new_task(board, f"job {i}")
        for now in (1000, 1010):
            assert (await d.cycle(now=now))["launched"] == 2
            for t in await board.list_tasks("claimed"):
                await board.complete(t["id"], "dispatch:default", "ok")
    scenario(fn, tmp_path, max_launches_per_hour=1, launch_limit=False)


def test_unverified_steers_are_never_put_in_prompts():
    task = {"id": "t1", "content": "[task] x", "metadata": {"lease_until": 5}}
    prompt = build_prompt(CTX, task, "dispatch:claude", [])
    assert "Human steers" not in prompt and "t1" in prompt


def test_expired_lease_is_reopened_and_relaunched(tmp_path):
    async def fn(board, d, launcher):
        task = await new_task(board, "crashy")
        await d.cycle(now=1000)
        d.running.clear()  # as after a dispatcher restart: nothing says the agent is still running
        stats = await d.cycle(now=1000 + 500)  # lease (60s) long gone, agent never heartbeated
        assert stats["expired"] == 1
        await d.cycle(now=1000 + 501)
        assert len(launcher.handles) == 2
        assert (await board.get_task(task["id"]))["metadata"]["attempts"] == 1
    scenario(fn, tmp_path, lease_seconds=60, max_concurrent=1, max_launches_per_hour=10)


def test_config_requires_an_allow_list(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{}")
    with pytest.raises(SystemExit):
        Config.load(path)


def test_full_agents_make_a_task_wait_and_say_why_once(tmp_path):
    from polypack_mcp.board.routing import Router, Usage

    class Full(Router):
        def read(self, name, now):
            return Usage(name, "full", detail="Weekly 99% used")

    async def go():
        async with create_connected_server_and_client_session(create_server()._mcp_server) as session:
            board = Board(SessionCaller(session), CTX, KEY)
            task = await board.create_task("x")
            await board.approve(task["id"])
            launcher = FakeLauncher()
            dispatcher = Dispatcher(Config(projects={"demo": {}}, agents={"default": ["agent", "{prompt}"]}), board.caller, KEY, launcher,
                                    tmp_path / "kill", tmp_path / "state", router=Full(tmp_path))
            await dispatcher.cycle()
            await dispatcher.cycle()
            notes = [i["content"] for i in await board.thread(task["id"]) if i["content"].startswith("[routing]")]
            assert not launcher.handles and len(notes) == 1 and "99%" in notes[0]

    asyncio.run(go())

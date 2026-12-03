import pytest

from polypack_mcp.board import plans
from polypack_mcp.board.caller import BoardError

from test_dispatcher import new_task, scenario

AGENTS = {"a": ["a", "{prompt}"], "b": ["b", "{prompt}"]}


async def write_plan(board, task_id, steps):
    reply = (await board.caller.call("memory_store_with_link", content="Plan for approval", target_memory_id=task_id,
                                     relationship="RESPONDS_TO", memory_class="episodic", context=board.context,
                                     metadata={"kind": "plan", "task_id": task_id, "agent": "dispatch:a",
                                               "steps": steps}))["memory"]
    await board.block(task_id, (await board.get_task(task_id))["metadata"]["owner"], "plan written")
    return reply


def test_plan_is_approved_then_steps_run_in_order_in_turn(tmp_path):
    async def fn(board, d, launcher):
        d.config.agents = dict(AGENTS)
        job = await new_task(board, "big job")
        await d.cycle(now=1000)
        assert "do not carry it out yet" in launcher.handles[0].argv[1]
        plan = await write_plan(board, job["id"], ["one", "two", "three"])
        assert (await d.cycle(now=1010))["launched"] == 0  # nothing runs before approval
        with pytest.raises(BoardError, match="changed"):
            await plans.approve_plan(board, job["id"], plan["id"], plan["revision"] + 1)
        made = await plans.approve_plan(board, job["id"], plan["id"], plan["revision"])
        assert all(board.is_approved(t) for t in made)
        with pytest.raises(BoardError):
            await plans.approve_plan(board, job["id"], plan["id"], plan["revision"])
        used = []
        for i in range(3):
            assert (await d.cycle(now=1100 + i * 100))["launched"] == 1  # one step at a time
            running = (await board.list_tasks("claimed"))[0]
            assert running["id"] == made[i]["id"] and "do not carry it out" not in launcher.handles[-1].argv[1]
            used.append(running["metadata"]["owner"])
            await board.complete(running["id"], used[-1], "ok")
        assert used == ["dispatch:b", "dispatch:a", "dispatch:b"]  # starts after the planner
        await d.cycle(now=1500)
        assert (await board.get_task(job["id"]))["metadata"]["status"] == "done"
    scenario(fn, tmp_path, planning=True, max_launches_per_hour=20)


def test_messages_to_one_agent_and_planning_off_are_not_split(tmp_path):
    async def fn(board, d, launcher):
        await new_task(board, "direct", agent="default")
        await d.cycle(now=1000)
        assert "carry it out yet" not in launcher.handles[0].argv[1]
    scenario(fn, tmp_path, planning=True)


def test_bad_plans_are_refused():
    for steps in ([], ["x"] * 9, [""], "x", [1], ["y" * 2001]):
        with pytest.raises(BoardError):
            plans.steps_of({"metadata": {"steps": steps}})


def test_cancelling_a_split_task_cancels_its_steps(tmp_path):
    async def fn(board, d, launcher):
        d.config.agents = dict(AGENTS)
        notices = []
        d.notify = lambda title, body: notices.append(body)
        job = await new_task(board, "big job")
        await d.cycle(now=1000)
        plan = await write_plan(board, job["id"], ["one", "two"])
        await d.cycle(now=1001)
        assert notices == ["big job"]
        made = await plans.approve_plan(board, job["id"], plan["id"], plan["revision"])
        await board.control(job["id"], "cancel")
        assert {(await board.get_task(t["id"]))["metadata"]["status"] for t in made} == {"cancelled"}
        assert (await d.cycle(now=1100))["launched"] == 0
    scenario(fn, tmp_path, planning=True)

from test_board import run_board
from test_dispatcher import new_task, scenario

from polypack_mcp.board import plans
from polypack_mcp.board.dispatcher import build_prompt


def test_the_task_list_is_complete_past_a_hundred():
    async def fn(board):
        for number in range(105):
            await board.create_task(f"task {number}")
        await board.reply((await board.list_tasks())[0]["id"], "claude", "task task task")
        assert len(await board.list_tasks()) == 105
    run_board(fn)


def test_answers_are_independent_and_only_steps_are_numbered():
    def prompt(**meta):
        return build_prompt("c", {"id": "t", "content": "[task] x", "metadata": meta}, "dispatch:a", [])
    answer, summary = prompt(parent="p"), prompt(parent="p", after_all=["a"])
    assert "independently" in answer and "step None" not in answer + summary
    assert "summarises" in summary and "independently:" not in summary
    assert "step 1 of 2" in prompt(parent="p", step=1, steps=2)


def test_a_cancelled_step_does_not_hold_up_the_next():
    before = {"a": {"metadata": {"status": "cancelled"}}}
    assert not plans.waiting({"metadata": {"after": "a"}}, before)
    before["a"]["metadata"]["status"] = "blocked"
    assert plans.waiting({"metadata": {"after": "a"}}, before)


def test_a_message_nobody_will_act_on_says_so(tmp_path):
    async def fn(board, d, launcher):
        job = await new_task(board, "job")
        async def notes():
            return [m["content"] for m in await board.thread(job["id"]) if "no agent will act" in m["content"]]
        await board.steer(job["id"], "heard")
        assert not await notes()
        await board.control(job["id"], "pause")
        await board.steer(job["id"], "anyone?")
        assert "paused" in (await notes())[0]
    scenario(fn, tmp_path)


def test_a_human_message_needs_no_separate_approval(tmp_path):
    async def fn(board, d, launcher):
        for status in ("done", "open"):
            job = await new_task(board, f"{status} job", approved=False, created_by="claude")
            await board._cas(job["id"], lambda m: {**m, "status": status})
            await board.steer(job["id"], "carry on")
            task = await board.get_task(job["id"])
            assert board.is_approved(task) and task["metadata"]["status"] == "open"
            assert not [m for m in await board.thread(job["id"]) if "no agent will act" in m["content"]]
        held = await new_task(board, "agent idea", approved=False, created_by="claude")
        await board.steer(held["id"], "an agent says go", author="claude")
        assert not board.is_approved(await board.get_task(held["id"]))
    scenario(fn, tmp_path)

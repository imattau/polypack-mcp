import pytest

from polypack_mcp.board.caller import BoardError

from test_dispatcher import scenario


def test_a_blank_task_waits_for_its_first_message(tmp_path):
    async def fn(board, d, launcher):
        task = await board.create_blank_task()
        assert (await d.cycle(now=1000))["launched"] == 0
        with pytest.raises(BoardError, match="blank"):
            await board.approve(task["id"])
        await board.steer(task["id"], "not from you", author="agent")
        assert (await board.get_task(task["id"]))["metadata"]["draft"]
        await board.steer(task["id"], "fix the\nsync bug")
        started = await board.get_task(task["id"])
        assert "draft" not in started["metadata"] and started["metadata"]["title"] == "fix the sync bug"
        assert board.is_approved(started)
        assert (await d.cycle(now=1010))["launched"] == 1
        assert "fix the\nsync bug" in launcher.handles[0].argv[-1]
    scenario(fn, tmp_path)

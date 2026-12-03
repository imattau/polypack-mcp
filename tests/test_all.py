from test_dispatcher import new_task, scenario

from polypack_mcp.board import plans

AGENTS = {"a": ["a", "{prompt}"], "b": ["b", "{prompt}"]}


def test_every_agent_answers_then_one_summarises(tmp_path):
    async def fn(board, d, launcher):
        d.config.agents = dict(AGENTS)
        parent = await plans.ask_all(board, "what next?", ["a", "b"])
        assert (await d.cycle(now=1000))["launched"] == 2
        running = await board.list_tasks("claimed")
        assert sorted(t["metadata"]["owner"] for t in running) == ["dispatch:a", "dispatch:b"]
        await board.complete(running[0]["id"], running[0]["metadata"]["owner"], "one")
        assert (await d.cycle(now=1010))["launched"] == 0  # the summary waits for every answer
        await board.complete(running[1]["id"], running[1]["metadata"]["owner"], "two")
        assert (await d.cycle(now=1020))["launched"] == 1
        summary = (await board.list_tasks("claimed"))[0]
        assert summary["id"] == parent["metadata"]["summary"] and running[0]["id"] in summary["content"]
        await board.complete(summary["id"], summary["metadata"]["owner"], "both agree")
        await d.cycle(now=1030)
        assert (await board.get_task(parent["id"]))["metadata"]["status"] == "done"
        assert "both agree" in (await board.thread(parent["id"]))[-1]["content"]
    scenario(fn, tmp_path, planning=True, max_launches_per_hour=20, max_concurrent=3)


def test_the_summary_reaches_the_question_while_an_agent_is_stuck(tmp_path):
    async def fn(board, d, launcher):
        d.config.agents = dict(AGENTS)
        parent = await plans.ask_all(board, "what next?", ["a", "b"])
        await d.cycle(now=1000)
        first, second = sorted(await board.list_tasks("claimed"), key=lambda t: t["metadata"]["agent"])
        await board.complete(first["id"], first["metadata"]["owner"], "one")
        await board.block(second["id"], second["metadata"]["owner"], "no access")
        await d.cycle(now=1010)
        summary = (await board.list_tasks("claimed"))[0]
        await board.complete(summary["id"], summary["metadata"]["owner"], "only a answered")
        await d.cycle(now=1020)
        assert (await board.get_task(parent["id"]))["metadata"]["status"] == "done"
        note = (await board.thread(parent["id"]))[-1]["content"]
        assert "only a answered" in note and "No answer from: b." in note
    scenario(fn, tmp_path, planning=True, max_launches_per_hour=20, max_concurrent=3)


def test_a_message_to_a_finished_task_sends_it_back_to_the_same_agent(tmp_path):
    async def fn(board, d, launcher):
        d.config.agents = dict(AGENTS)
        job = await new_task(board, "job")
        await d.cycle(now=1000)
        owner = (await board.get_task(job["id"]))["metadata"]["owner"]
        await board.complete(job["id"], owner, "done")
        await board.steer(job["id"], "not from you", author="agent")
        assert (await board.get_task(job["id"]))["metadata"]["status"] == "done"
        await board.steer(job["id"], "one more thing")
        assert (await d.cycle(now=1100))["launched"] == 1
        assert (await board.get_task(job["id"]))["metadata"]["owner"] == owner
        assert "one more thing" in launcher.handles[-1].argv[1]
    scenario(fn, tmp_path)


def test_a_running_agent_keeps_its_claim_until_the_time_limit(tmp_path):
    async def fn(board, d, launcher):
        job = await new_task(board, "long")
        await d.cycle(now=1000)
        for run in d.running.values():
            run.background = True
        assert (await d.cycle(now=1600))["expired"] == 0
        assert (await board.get_task(job["id"]))["metadata"]["lease_until"] == 2500
        await d.cycle(now=2400)
        stats = await d.cycle(now=1000 + 3601)
        assert stats["terminated"] == 1 and not launcher.handles[0].alive
        notes = [m["content"] for m in await board.thread(job["id"])]
        assert any("ran longer than 60 minutes" in n for n in notes)
    scenario(fn, tmp_path)

import json

import pytest

from polypack_mcp.board import dedup
from polypack_mcp.board.caller import BoardError

from test_dispatcher import CTX, new_task, scenario


async def save(board, text, context="proj", **kw):
    return await board.caller.call("memory_store", content=text, context=context, **kw)


async def link(board, a, b, kind="RELATES_TO"):
    await board.caller.call("memory_link", source_memory_id=a["id"], target_memory_id=b["id"], relationship=kind)


def test_identical_copies_merge_keeping_links_and_a_backup(tmp_path):
    async def fn(board, d, launcher):
        first, other = await save(board, "ports are 8765"), await save(board, "unrelated")
        copy = await save(board, "ports are 8765\n")
        elsewhere = await save(board, "ports are 8765", context="else")
        await link(board, copy, other)
        await link(board, copy, first)
        [done] = await dedup.merge_identical(board.caller, tmp_path / "merged")
        assert done["kept"] == first["id"] and done["removed"] == [copy["id"]]
        edges = (await board.caller.call("graph_query", operation="neighbors", id=first["id"]))["neighbors"]
        assert [(e["source"], e["target"]) for e in edges] == [(first["id"], other["id"])]
        await board.get(elsewhere["id"])
        with pytest.raises(BoardError):
            await board.get(copy["id"])
        path = next((tmp_path / "merged").iterdir())
        assert path.stat().st_mode & 0o777 == 0o600
        assert json.loads(path.read_text())["removed"][0]["content"] == "ports are 8765\n"
    scenario(fn, tmp_path)


def test_tasks_and_thread_records_are_never_merged(tmp_path):
    async def fn(board, d, launcher):
        for _ in range(2):
            await new_task(board, "same words", approved=False)
            await save(board, "[result] ok", context=CTX, metadata={"kind": "result"})
        assert await dedup.identical_groups(board.caller) == []
    scenario(fn, tmp_path)


async def propose(board, text, sources):
    return await board.caller.call(
        "memory_store_with_link", content=text, target_memory_id=sources[0]["id"], relationship=dedup.PROPOSES,
        context=CTX, metadata={"kind": "merge", "sources": [s["id"] for s in sources]})


def test_reworded_merge_waits_for_approval(tmp_path):
    async def fn(board, d, launcher):
        a, b, c = await save(board, "port 8765"), await save(board, "it listens on 8765"), await save(board, "x")
        await link(board, c, b, "LEARNED_FROM")
        await propose(board, "The server listens on port 8765.", [a, b])
        assert await dedup.merge_identical(board.caller, tmp_path) == []
        [waiting] = await dedup.proposals(board.caller)
        assert [s["id"] for s in waiting["sources"]] == [a["id"], b["id"]] and not waiting["problem"]
        with pytest.raises(BoardError, match="changed"):
            await dedup.approve(board, waiting["id"], waiting["revision"] + 1, tmp_path)
        done = await dedup.approve(board, waiting["id"], waiting["revision"], tmp_path)
        new = await board.get(done["kept"])
        assert new["context"] == "proj" and new["metadata"]["merged_from"] == [a["id"], b["id"]]
        assert set(done["removed"]) == {a["id"], b["id"], waiting["id"]}
        edges = (await board.caller.call("graph_query", operation="neighbors", id=new["id"]))["neighbors"]
        assert [(e["source"], e["type"]) for e in edges] == [(c["id"], "LEARNED_FROM")]
        assert await dedup.proposals(board.caller) == []
    scenario(fn, tmp_path)


def test_proposal_naming_a_task_cannot_be_applied_but_can_be_dismissed(tmp_path):
    async def fn(board, d, launcher):
        a, task = await save(board, "a"), await new_task(board, "a job", approved=False)
        await propose(board, "merged", [a, task])
        [waiting] = await dedup.proposals(board.caller)
        assert waiting["problem"]
        with pytest.raises(BoardError):
            await dedup.approve(board, waiting["id"], waiting["revision"], tmp_path)
        await dedup.dismiss(board, waiting["id"], waiting["revision"], tmp_path)
        assert await dedup.proposals(board.caller) == []
        await board.get(a["id"])
    scenario(fn, tmp_path)


def test_daily_run_merges_copies_before_asking_an_agent(tmp_path):
    async def fn(board, d, launcher):
        first, copy = await save(board, "fact"), await save(board, "fact")
        await d.cycle(now=100_000)
        with pytest.raises(BoardError):
            await board.get(copy["id"])
        task = (await board.list_tasks("claimed"))[0]["content"]
        assert 'context "omarchy/demo/board"' in task and '{"kind": "merge"' in task and copy["id"] not in task
    scenario(fn, tmp_path, librarian_hours=24)


def test_merging_works_on_the_real_graph_store(tmp_path):
    pytest.importorskip("polypack")
    import asyncio

    from mcp.shared.memory import create_connected_server_and_client_session
    from polypack import PolyGraph
    from polypack_mcp.backend import PolypackBackend
    from polypack_mcp.board import Board
    from polypack_mcp.board.caller import SessionCaller
    from polypack_mcp.server import create_server

    async def go():
        server = create_server(PolypackBackend(PolyGraph()))
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            board = Board(SessionCaller(session), CTX)
            first, copy, other = await save(board, "fact"), await save(board, "fact"), await save(board, "other")
            await link(board, copy, other)
            [done] = await dedup.merge_identical(board.caller, tmp_path)
            assert done["removed"] == [copy["id"]] and not done["left"]
            a, b = await save(board, "one way"), await save(board, "another way")
            await link(board, other, b)
            await propose(board, "both ways", [a, b])
            [waiting] = await dedup.proposals(board.caller)
            done = await dedup.approve(board, waiting["id"], waiting["revision"], tmp_path)
            assert not done["left"]
            edges = (await board.caller.call("graph_query", operation="neighbors", id=other["id"]))["neighbors"]
            assert {(e["source"], e["target"]) for e in edges} == {(first["id"], other["id"]), (other["id"], done["kept"])}
    asyncio.run(go())

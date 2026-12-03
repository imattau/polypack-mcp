import asyncio
import json

from mcp.shared.memory import create_connected_server_and_client_session

from polypack_mcp.server import create_server


def test_memory_batch_reads_several_things_and_refuses_writes():
    async def exercise():
        server = create_server()
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            async def call(name, **args):
                return await session.call_tool(name, args)

            memory = json.loads((await call("memory_store", content="batched", context="t")).content[0].text)
            reply = await call("memory_batch", calls=[
                {"tool": "memory_get", "arguments": {"memory_id": memory["id"]}},
                {"tool": "memory_get", "arguments": {"memory_id": "missing"}},
                {"tool": "graph_query", "arguments": {"operation": "neighbors", "id": memory["id"]}},
                {"tool": "memory_list_contexts"}])
            results = [json.loads(part.text) for part in reply.content]
            assert [r["ok"] for r in results] == [True, False, True, True]
            assert results[0]["result"]["content"] == "batched" and "missing" in results[1]["error"]
            for bad in ({"tool": "memory_delete", "arguments": {"memory_id": memory["id"], "confirm": True}},
                        {"tool": "graph_query", "arguments": {"operation": "add_edge"}},
                        {"tool": "memory_batch", "arguments": {}}):
                refused = await call("memory_batch", calls=[bad])
                assert refused.isError and "only reads" in refused.content[0].text
            assert (await call("memory_batch", calls=[{"tool": "memory_list_contexts"}] * 21)).isError
    asyncio.run(exercise())

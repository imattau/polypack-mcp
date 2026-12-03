import asyncio
import socket

from polypack_mcp.board.dispatcher import wait_for_server


def test_waits_until_the_server_listens():
    async def run():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp/"
        assert not await wait_for_server(url, timeout=0.1, interval=0.02)
        waiting = asyncio.create_task(wait_for_server(url, timeout=5, interval=0.02))
        await asyncio.sleep(0.1)
        assert not waiting.done()
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", port)
        async with server:
            assert await waiting

    asyncio.run(run())

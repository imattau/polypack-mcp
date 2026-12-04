"""Minimal async MCP tool caller used by the board, CLI and dispatcher."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Protocol

DEFAULT_URL = "http://127.0.0.1:8765/mcp/"


class BoardError(RuntimeError):
    """A polypack-mcp tool call failed."""


class ConflictError(BoardError):
    """An optimistic-concurrency (expected_revision) check failed."""


def leaf_errors(exc: BaseException) -> list[BaseException]:
    """Flatten (possibly nested) exception groups raised by the MCP client's task groups."""
    children = getattr(exc, "exceptions", None)
    if not children:
        return [exc]
    return [leaf for child in children for leaf in leaf_errors(child)]


def unwrap_error(exc: BaseException) -> BaseException:
    """The most relevant underlying error: a BoardError if present, else the first leaf."""
    leaves = leaf_errors(exc)
    return next((e for e in leaves if isinstance(e, BoardError)), leaves[0])


def is_connection_failure(exc: BaseException) -> bool:
    """True for ordinary errors and exception groups; False for Ctrl-C and interpreter exit."""
    return not any(isinstance(e, (KeyboardInterrupt, SystemExit)) for e in leaf_errors(exc))


class Caller(Protocol):
    async def call(self, name: str, /, **arguments: Any) -> Any: ...


def _unwrap(result: Any) -> Any:
    text = result.content[0].text if result.content else ""
    if result.isError:
        if "has revision" in text and "expected" in text:
            raise ConflictError(text)
        raise BoardError(text)
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text}


class SessionCaller:
    """Caller over an already-initialised mcp ClientSession (also used in tests)."""

    def __init__(self, session: Any) -> None:
        self.session = session

    async def call(self, name: str, /, **arguments: Any) -> Any:
        return _unwrap(await self.session.call_tool(name, arguments))


class McpCaller:
    """Connects to a shared Streamable HTTP polypack-mcp endpoint."""

    def __init__(self, url: str = DEFAULT_URL) -> None:
        self.url = url

    @asynccontextmanager
    async def open(self) -> AsyncIterator[SessionCaller]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        async with streamablehttp_client(self.url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield SessionCaller(session)

"""Duplicate memories: merging them, done by this code so that no agent needs a delete tool.

Word-for-word copies are merged without asking: the oldest stays, takes over the others'
links, and the others are deleted. A merge that rewords anything is only a proposal (a
memory the librarian writes) until a human approves it. Whatever is deleted is first
written, with its links, to a backup file that only the user can read.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .caller import BoardError, Caller
from .core import Board, project_from_context

PROPOSAL = "merge"  # metadata.kind of a proposed merge
PROPOSES = "PROPOSES_MERGE"
MAX_SOURCES = 10
# Parts of a task thread. They are a record of what happened and are never merged.
THREAD_KINDS = ("task", "reply", "result", "handoff", "blocked", "steer", "control", "ack", "plan", PROPOSAL,
                "skill", "skill-comment", "skill-section")
# Edges that only describe the merged-away copy and mean nothing on the one that stays.
DROPPED = (PROPOSES, "SUPERSEDES", "SUPERSEDED_BY", "CONSOLIDATED_FROM")


def mergeable(memory: dict) -> bool:
    meta, context = memory.get("metadata") or {}, memory.get("context")
    if not context or context.endswith("/archive") or memory.get("suppressed"):
        return False
    if meta.get("sig") or meta.get("task_id") or meta.get("agent") in ("dispatcher", "permission-log"):
        return False
    if project_from_context(context) is not None:
        return meta.get("kind") in (None, "summary")
    return meta.get("kind") not in THREAD_KINDS


async def _contexts(caller: Caller) -> list[str]:
    return sorted((await caller.call("memory_list_contexts"))["contexts"])


async def identical_groups(caller: Caller) -> list[list[dict]]:
    """Mergeable memories with exactly the same words, class and context; oldest first in each group."""
    groups = []
    for context in await _contexts(caller):
        same: dict[tuple[str, str], list[dict]] = {}
        for memory in (await caller.call("memory_list", context=context))["items"]:
            if mergeable(memory):
                same.setdefault((memory["class"], memory["content"].strip()), []).append(memory)
        groups += [group for group in same.values() if len(group) > 1]
    return groups


async def _edges(caller: Caller, memory_id: str) -> list[dict]:
    return (await caller.call("graph_query", operation="neighbors", id=memory_id))["neighbors"]


def _backup(directory: Path, record: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{time.strftime('%Y%m%d-%H%M%S')}-{record['kept'][:8]}-{time.time_ns() % 10**6:06}.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(record, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    return path


async def _fold(caller: Caller, target: str, old: list[dict], directory: Path, why: str,
                extra: list[dict] = []) -> dict:
    """Move the links of `old` to `target`, then delete them. The backup is written first."""
    gone = {m["id"] for m in old}
    edges = {m["id"]: await _edges(caller, m["id"]) for m in old}
    path = _backup(directory, {"why": why, "kept": target, "removed": old + extra, "edges": edges})
    have = {(e["source"], e["type"], e["target"]) for e in await _edges(caller, target)}
    for found in edges.values():
        for edge in found:
            source, kind, other = edge["source"], edge["type"], edge["target"]
            source, other = (target if source in gone else source), (target if other in gone else other)
            if kind in DROPPED or source == other or (source, kind, other) in have:
                continue
            await caller.call("memory_link", source_memory_id=source, target_memory_id=other, relationship=kind)
            have.add((source, kind, other))
    removed, kept = [], []
    for memory in old + extra:
        try:  # one that changed since it was read stays
            await caller.call("memory_delete", memory_id=memory["id"], confirm=True,
                              expected_revision=memory["revision"])
            removed.append(memory["id"])
        except BoardError:
            kept.append(memory["id"])
    return {"kept": target, "removed": removed, "left": kept, "backup": str(path)}


async def merge_identical(caller: Caller, directory: Path) -> list[dict]:
    return [await _fold(caller, group[0]["id"], group[1:], directory, "identical copies")
            for group in await identical_groups(caller)]


async def _sources(caller: Caller, proposal: dict) -> list[dict]:
    """The memories a proposal would replace; raises if it asks for something that is not allowed."""
    ids = proposal["metadata"].get("sources")
    if not (isinstance(ids, list) and all(isinstance(i, str) for i in ids)
            and 2 <= len(set(ids)) == len(ids) <= MAX_SOURCES):
        raise BoardError(f"it must name 2 to {MAX_SOURCES} different memories")
    found = [await caller.call("memory_get", memory_id=i) for i in ids]
    if not all(mergeable(m) for m in found):
        raise BoardError("it names a task record, or a memory that is suppressed or archived")
    if len({m["context"] for m in found}) > 1:
        raise BoardError("its memories are in different contexts")
    if not proposal["content"].strip():
        raise BoardError("it has no text")
    return found


async def proposals(caller: Caller) -> list[dict]:
    """Merges waiting for the human, each with the text it would write and the texts it would replace."""
    waiting = []
    for context in await _contexts(caller):
        if project_from_context(context) is None:
            continue
        for item in (await caller.call("memory_list", context=context, kind=PROPOSAL))["items"]:
            entry = {"id": item["id"], "revision": item["revision"], "content": item["content"], "sources": [],
                     "problem": ""}
            try:
                entry["sources"] = [{"id": m["id"], "context": m["context"], "content": m["content"]}
                                    for m in await _sources(caller, item)]
            except BoardError as exc:
                entry["problem"] = str(exc)
            waiting.append(entry)
    return waiting


async def _proposal(caller: Caller, proposal_id: str, revision: int) -> dict:
    item = await caller.call("memory_get", memory_id=proposal_id)
    if item["metadata"].get("kind") != PROPOSAL:
        raise BoardError(f"{proposal_id} is not a proposed merge")
    if item["revision"] != revision:
        raise BoardError("the proposal changed after you read it; read it again")
    return item


async def approve(board: Board, proposal_id: str, revision: int, directory: Path) -> dict:
    """Write the proposed text as one memory in place of the ones it was made from."""
    caller = board.caller
    item = await _proposal(caller, proposal_id, revision)
    old = await _sources(caller, item)
    written = await caller.call(
        "memory_store", content=item["content"], memory_class=old[0]["class"], context=old[0]["context"],
        confidence=min(m["confidence"] for m in old),
        provenance={"derivedFrom": [m["id"] for m in old]},
        metadata={"kind": "summary", "source": "librarian", "merged_from": [m["id"] for m in old]})
    return await _fold(caller, written["id"], old, directory, "merge approved by the human", [item])


async def dismiss(board: Board, proposal_id: str, revision: int, directory: Path) -> dict:
    item = await _proposal(board.caller, proposal_id, revision)
    path = _backup(directory, {"why": "merge dismissed by the human", "kept": proposal_id, "removed": [item]})
    await board.caller.call("memory_delete", memory_id=proposal_id, confirm=True, expected_revision=revision)
    return {"dismissed": proposal_id, "backup": str(path)}

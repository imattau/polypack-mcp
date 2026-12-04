"""Board operations: a task graph on top of polypack-mcp tools.

Conventions (see docs/coordination.md):
  task    episodic memory, content "[task] ...", metadata.kind == "task"
  reply   episodic memory linked RESPONDS_TO a task or another reply
  steer   episodic memory linked STEERS -> task, written by a human
Metadata patches replace, not merge, so every change is a read-modify-write
guarded by expected_revision.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from . import signing
from .caller import BoardError, Caller, ConflictError

LIST_LIMIT = 100  # memory_recall's hard cap per call
OPEN, CLAIMED, BLOCKED, DONE, PAUSED, CANCELLED = "open", "claimed", "blocked", "done", "paused", "cancelled"
STATUSES = (OPEN, CLAIMED, BLOCKED, DONE, PAUSED, CANCELLED)
FINISHED = (DONE, CANCELLED)
TASK_PREFIX = "[task] "
BLANK_TASK = "New task: the instructions are the human's [steer] messages in this thread."
TITLE_CHARS = 80


def board_context(project: str) -> str:
    return f"omarchy/{project}/board"


def project_from_context(context: str) -> str | None:
    """Inverse of board_context; None for contexts that are not a board (including archives)."""
    parts = context.split("/")
    return parts[1] if len(parts) == 3 and parts[0] == "omarchy" and parts[2] == "board" and parts[1] else None


class Board:
    def __init__(self, caller: Caller, context: str, key: bytes | None = None) -> None:
        self.caller = caller
        self.context = context
        self.key = key

    # -- reading ---------------------------------------------------------
    async def projects(self) -> list[str]:
        """Projects that have a board, discovered from the store's contexts."""
        contexts = (await self.caller.call("memory_list_contexts"))["contexts"]
        return sorted({p for c in contexts if (p := project_from_context(c))})

    async def get(self, memory_id: str) -> dict:
        return await self.caller.call("memory_get", memory_id=memory_id)

    async def get_task(self, task_id: str) -> dict:
        task = await self.get(task_id)
        if task["metadata"].get("kind") != "task":
            raise BoardError(f"{task_id} is not a task")
        return task

    async def list_tasks(self, status: str | None = None, context: str | None = None) -> list[dict]:
        # Listed exactly: a task missing from here really is gone from the board.
        tasks = (await self.caller.call("memory_list", context=context or self.context, kind="task"))["items"]
        if status:
            tasks = [t for t in tasks if t["metadata"].get("status") == status]
        tasks.sort(key=lambda t: (-int(t["metadata"].get("priority", 0)), t["createdAt"]))
        return tasks

    async def _edges(self, memory_id: str) -> list[dict]:
        return (await self.caller.call("graph_query", operation="neighbors", id=memory_id))["neighbors"]

    async def thread(self, task_id: str, max_depth: int = 3) -> list[dict]:
        """Task plus everything linked to it (replies, steers, acks), oldest first."""
        seen: dict[str, dict] = {}
        frontier = [task_id]
        for _ in range(max_depth + 1):
            nxt: list[str] = []
            for node in frontier:
                if node in seen:
                    continue
                seen[node] = await self.get(node)
                for edge in await self._edges(node):
                    if edge["type"] not in ("RESPONDS_TO", "STEERS"):
                        continue
                    other = edge["source"] if edge["target"] == node else edge["target"]
                    if other not in seen:
                        nxt.append(other)
            frontier = nxt
            if not frontier:
                break
        items = sorted(seen.values(), key=lambda m: (m["createdAt"], m["id"] != task_id))
        for item in items:
            meta = item["metadata"]
            if meta.get("kind") in ("steer", "control"):
                item["verified"] = signing.verify(self.key, meta.get("task_id", task_id), _strip_steer(item["content"]), meta)
        return items

    async def pending_steers(self, task_id: str) -> list[dict]:
        """Steers not yet acknowledged by a reply."""
        pending = []
        for edge in await self._edges(task_id):
            if edge["type"] != "STEERS" or edge["target"] != task_id:
                continue
            steer = await self.get(edge["source"])
            acked = any(e["type"] == "RESPONDS_TO" and e["target"] == steer["id"] for e in await self._edges(steer["id"]))
            if not acked:
                steer["verified"] = signing.verify(self.key, task_id, _strip_steer(steer["content"]), steer["metadata"])
                pending.append(steer)
        return sorted(pending, key=lambda m: m["createdAt"])

    # -- writing ---------------------------------------------------------
    async def create_task(self, text: str, *, priority: int = 0, agent: str | None = None,
                          created_by: str = "human", context: str | None = None,
                          extra: dict | None = None) -> dict:
        meta: dict[str, Any] = {"kind": "task", "status": OPEN, "priority": priority, "attempts": 0,
                                "created_by": created_by, **(extra or {})}
        if agent:
            meta["agent"] = agent
        return await self.caller.call("memory_store", content=TASK_PREFIX + text, memory_class="episodic",
                                      context=context or self.context, metadata=meta)

    async def create_blank_task(self, *, priority: int = 0, agent: str | None = None) -> dict:
        """A task with nothing in it yet. The human's first steer describes it and starts it."""
        return await self.create_task(BLANK_TASK, priority=priority, agent=agent, extra={"draft": True})

    async def _cas(self, task_id: str, mutate: Callable[[dict], dict | None], *, retries: int = 0) -> dict:
        for attempt in range(retries + 1):
            task = await self.get_task(task_id)
            meta = mutate(dict(task["metadata"]))
            if meta is None:
                return task
            try:
                return await self.caller.call("memory_update", memory_id=task_id, patch={"metadata": meta},
                                              expected_revision=task["revision"])
            except ConflictError:
                if attempt == retries:
                    raise
        raise AssertionError("unreachable")

    async def claim(self, task_id: str, agent: str, lease_seconds: int = 900, now: float | None = None) -> dict:
        now = time.time() if now is None else now

        def mutate(meta: dict) -> dict:
            if meta.get("status") != OPEN:
                raise BoardError(f"task is {meta.get('status')}, not open")
            meta.update(status=CLAIMED, owner=agent, lease_until=now + lease_seconds, claimed_at=now)
            return meta

        return await self._cas(task_id, mutate)  # no retry: a conflict means another agent won

    async def heartbeat(self, task_id: str, agent: str, lease_seconds: int = 900, now: float | None = None) -> dict:
        now = time.time() if now is None else now

        def mutate(meta: dict) -> dict:
            self._require_owner(meta, agent)
            meta["lease_until"] = now + lease_seconds
            return meta

        return await self._cas(task_id, mutate, retries=5)

    @staticmethod
    def _require_owner(meta: dict, agent: str) -> None:
        if meta.get("status") != CLAIMED or meta.get("owner") != agent:
            raise BoardError(f"task is {meta.get('status')} and owned by {meta.get('owner')!r}, not {agent!r}")

    async def _reply(self, task_id: str, text: str, kind: str, agent: str, target: str | None = None) -> dict:
        task = await self.get_task(task_id)
        return (await self.caller.call("memory_store_with_link", content=text, target_memory_id=target or task_id,
                                       relationship="RESPONDS_TO", memory_class="episodic", context=task["context"],
                                       metadata={"kind": kind, "agent": agent, "task_id": task_id}))["memory"]

    async def _finish(self, task_id: str, agent: str, status: str, text: str, kind: str, release: bool = False) -> dict:
        def mutate(meta: dict) -> dict:
            self._require_owner(meta, agent)
            meta["status"] = status
            meta.pop("lease_until", None)
            if release:
                meta.pop("owner", None)
            return meta

        task = await self._cas(task_id, mutate, retries=5)
        reply = await self._reply(task_id, text, kind, agent)
        return {"task": task, "reply": reply}

    async def complete(self, task_id: str, agent: str, summary: str) -> dict:
        return await self._finish(task_id, agent, DONE, summary, "result")

    async def block(self, task_id: str, agent: str, reason: str) -> dict:
        return await self._finish(task_id, agent, BLOCKED, reason, "blocked")

    async def handoff(self, task_id: str, agent: str, note: str) -> dict:
        """Release the task with a note so the next agent can pick it up."""
        return await self._finish(task_id, agent, OPEN, note, "handoff", release=True)

    async def release_for_steer(self, task_id: str) -> dict:
        """Reopen a claimed task without counting a failed attempt (used when a steer needs a fresh launch)."""
        def mutate(meta: dict) -> dict:
            meta.update(status=OPEN)
            meta["last_owner"] = meta.pop("owner", None)
            meta.pop("lease_until", None)
            return meta

        return await self._cas(task_id, mutate, retries=5)

    async def reply(self, task_id: str, agent: str, text: str, to: str | None = None) -> dict:
        """Free-form reply; pass `to` (a steer id) to acknowledge that steer."""
        return await self._reply(task_id, text, "reply", agent, target=to)

    async def steer(self, task_id: str, text: str, author: str = "human") -> dict:
        note = await self._human_note(task_id, text, "steer", "steer", author)
        if author == "human" and self.key and (await self.get_task(task_id))["metadata"].get("draft"):
            # Only now, with the instructions stored and linked, may it be launched.
            title = " ".join(text.split())[:TITLE_CHARS]
            await self._cas(task_id, lambda m: {**{k: v for k, v in m.items() if k != "draft"}, "title": title},
                            retries=5)
            await self.approve(task_id)
        elif author == "human" and self.key:
            # A message from the human is their go-ahead: they are not asked to approve as well.
            task = await self.get_task(task_id)
            if not task["context"].endswith("/archive") and not self.is_approved(task):
                await self.approve(task_id)
            await self._reopen(task_id)
            if why := self._unheard(await self.get_task(task_id)):
                await self.reply(task_id, "dispatcher", f"Your message is saved, but no agent will act on it yet: {why}")
        return note

    def _unheard(self, task: dict) -> str:
        """Why nobody will be started for a message on this task; "" if somebody will see it."""
        meta = task["metadata"]
        if task["context"].endswith("/archive"):
            return "this task is archived. Restore it first."
        if meta.get("status") == PAUSED:
            return "this task is paused. /resume it."
        if meta.get("status") == BLOCKED and meta.get("children"):
            return "this task is waiting on its sub-tasks. Send the message to one of them."
        return ""

    async def _reopen(self, task_id: str) -> None:
        """A message to a task nobody will run again sends it back, preferably to the agent that had it."""
        def stopped(meta: dict) -> bool:
            status = meta.get("status")
            return status in FINISHED or (status == BLOCKED and not meta.get("children"))

        task = await self.get_task(task_id)
        if task["context"].endswith("/archive") or not stopped(task["metadata"]) or not self.is_approved(task):
            return

        def mutate(meta: dict) -> dict | None:
            if not stopped(meta):
                return None
            had = str(meta.pop("owner", None) or meta.get("last_owner") or "")
            meta.pop("lease_until", None)
            meta.update(status=OPEN, attempts=0)
            if had.startswith("dispatch:"):
                meta["return_to"] = had.removeprefix("dispatch:")
            return meta

        await self._cas(task_id, mutate, retries=5)

    async def control(self, task_id: str, action: str) -> dict:
        """pause / cancel / resume; applies immediately and leaves a signed audit note."""
        status = {"pause": PAUSED, "cancel": CANCELLED, "resume": OPEN}.get(action)
        if status is None:
            raise BoardError("action must be pause, cancel or resume")

        def mutate(meta: dict) -> dict:
            meta["status"] = status
            meta.pop("lease_until", None)
            if status != PAUSED:
                meta.pop("owner", None)
            return meta

        before = await self._cas(task_id, mutate, retries=5)
        # A split task's unfinished steps follow it; resume only wakes the ones that were paused.
        for child in before["metadata"].get("children") or []:
            state = (await self.get_task(child))["metadata"].get("status")
            if state not in FINISHED and (action != "resume" or state == PAUSED):
                await self.control(child, action)
        if action == "resume" and before["metadata"].get("children"):  # the steps do the work, not the task itself
            await self._cas(task_id, lambda m: {**m, "status": BLOCKED}, retries=5)
        return await self._human_note(task_id, f"{action}", "control", action, "human")

    async def _human_note(self, task_id: str, text: str, kind: str, action: str, author: str) -> dict:
        task = await self.get_task(task_id)
        ts = time.time()
        meta: dict[str, Any] = {"kind": kind, "author": author, "task_id": task_id, "action": action, "ts": ts}
        if author == "human" and self.key:
            meta["sig"] = signing.sign(self.key, task_id, action, text, ts)
        content = f"[{kind}] {text}"
        stored = await self.caller.call("memory_store", content=content, memory_class="episodic",
                                        context=task["context"], metadata=meta)
        await self.caller.call("memory_link", source_memory_id=stored["id"], target_memory_id=task_id,
                               relationship="STEERS")
        return stored

    # -- approval --------------------------------------------------------
    async def approve(self, task_id: str) -> dict:
        """Human sign-off that lets the dispatcher launch an agent for this task."""
        if not self.key:
            raise BoardError("no human signing key; run `polypack-board init-key`")
        task = await self.get_task(task_id)
        if task["metadata"].get("draft"):
            raise BoardError("this task is blank; send it a message first")
        ts = time.time()
        sig = signing.sign(self.key, task_id, "task", task["content"][len(TASK_PREFIX):], ts)

        def mutate(meta: dict) -> dict:
            meta["approval"] = {"ts": ts, "sig": sig}
            return meta

        return await self._cas(task_id, mutate, retries=5)

    async def nothing_to_approve(self, task_id: str) -> str:
        """Why approving would change nothing, to be said instead of seeming to work; "" if it would."""
        task = await self.get_task(task_id)
        if not self.is_approved(task):
            return ""
        why = "Nothing to approve: this task is already approved and has no plan waiting."
        if task["metadata"].get("status") == CLAIMED:
            return why + " An agent is working on it; if it writes a plan, approve it then."
        return why + " To have an agent do something more, send the task a message."

    def is_approved(self, task: dict) -> bool:
        approval = task["metadata"].get("approval")
        if not isinstance(approval, dict):
            return False
        meta = {"author": "human", "action": "task", "sig": approval.get("sig"), "ts": approval.get("ts")}
        return signing.verify(self.key, task["id"], task["content"][len(TASK_PREFIX):], meta)

    # -- housekeeping ----------------------------------------------------
    async def expire_leases(self, now: float | None = None, max_attempts: int = 3,
                            force: frozenset[str] = frozenset()) -> list[dict]:
        """Reopen claimed tasks whose lease ran out; block them after too many attempts."""
        now = time.time() if now is None else now
        changed = []
        for task in await self.list_tasks(CLAIMED):
            lease = task["metadata"].get("lease_until")
            forced = task["id"] in force
            if not forced and (lease is None or lease >= now):
                continue

            def mutate(meta: dict) -> dict | None:
                if meta.get("status") != CLAIMED or (not forced and meta.get("lease_until", now + 1) >= now):
                    return None
                meta["attempts"] = int(meta.get("attempts", 0)) + 1
                meta["last_owner"] = meta.pop("owner", None)
                meta.pop("lease_until", None)
                meta["status"] = BLOCKED if meta["attempts"] >= max_attempts else OPEN
                return meta

            try:
                changed.append(await self._cas(task["id"], mutate))
            except ConflictError:
                continue  # someone updated it; it will be re-examined next cycle
        return changed

    async def activity_times(self, tasks: list[dict]) -> None:
        """Set `activeAt` on each task: when it was created, last claimed, replied to or steered."""
        for task in tasks:
            times = [task["createdAt"], task["metadata"].get("claimed_at", 0)]
            for edge in await self._edges(task["id"]):
                if edge["target"] == task["id"] and edge["type"] in ("RESPONDS_TO", "STEERS"):
                    times.append((await self.get(edge["source"]))["createdAt"])
            task["activeAt"] = max(times)

    async def restore_task(self, task_id: str) -> int:
        """Bring an archived task, its thread and any steps back. One that was waiting to run comes back
        paused, so that nothing starts until the human resumes it."""
        family = [await self.get_task(task_id)]
        for child in family[0]["metadata"].get("children") or []:
            family.append(await self.get_task(child))
        moved = 0
        for task in family:
            if not task["context"].endswith("/archive"):
                continue
            target = task["context"].removesuffix("/archive")
            # The thread first: the task reappears only once everything about it is back.
            for item in await self.thread(task["id"], max_depth=20):
                if item["id"] != task["id"]:
                    await self.caller.call("memory_update", memory_id=item["id"], patch={"context": target})
            patch: dict[str, Any] = {"context": target}
            meta = task["metadata"]
            if meta.get("status") == OPEN and not meta.get("draft"):
                patch["metadata"] = {**meta, "status": PAUSED}
            await self.caller.call("memory_update", memory_id=task["id"], patch=patch,
                                   expected_revision=task["revision"])
            moved += 1
        return moved

    async def archive_task(self, task_id: str) -> int:
        """Move a task, its thread and any steps to <context>/archive. Nothing is deleted."""
        family = [await self.get_task(task_id)]
        for child in family[0]["metadata"].get("children") or []:
            family.append(await self.get_task(child))
        if any(t["metadata"].get("status") == CLAIMED for t in family):
            raise BoardError("an agent is working on it; pause or cancel it first")
        moved = 0
        for task in family:
            if task["context"].endswith("/archive"):
                continue
            target = task["context"] + "/archive"
            # The task goes first, guarded by its revision, so that a claim made meanwhile stops the archive.
            await self.caller.call("memory_update", memory_id=task["id"], patch={"context": target},
                                   expected_revision=task["revision"])
            for item in await self.thread(task["id"], max_depth=20):
                if item["id"] != task["id"]:
                    await self.caller.call("memory_update", memory_id=item["id"], patch={"context": target})
            moved += 1
        return moved

    async def archive_finished(self, older_than_seconds: float = 86400, now: float | None = None) -> int:
        """Move old done/cancelled tasks out of the active context so listing stays under the 100 cap."""
        now = time.time() if now is None else now
        moved = 0
        for task in await self.list_tasks():
            if task["metadata"].get("status") not in FINISHED or now - task["createdAt"] < older_than_seconds:
                continue
            for item in await self.thread(task["id"], max_depth=20):
                await self.caller.call("memory_update", memory_id=item["id"],
                                       patch={"context": self.context + "/archive"})
            moved += 1
        return moved


def _strip_steer(content: str) -> str:
    for prefix in ("[steer] ", "[control] "):
        if content.startswith(prefix):
            return content[len(prefix):]
    return content

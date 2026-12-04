"""The human's side of skills: read proposals and comments, approve, retire, share. See ../skills.py."""

from __future__ import annotations

import difflib
import re
import time
from pathlib import Path

from .. import skills
from . import dedup, signing
from .caller import BoardError, Caller
from .core import Board, board_context


async def _list(caller: Caller, context: str, kind: str) -> list[dict]:
    return (await caller.call("memory_list", context=context, kind=kind))["items"]


async def overview(caller: Caller, key: bytes | None) -> list[dict]:
    """Every skill in every scope, with its open comments."""
    found = []
    for context in sorted((await caller.call("memory_list_contexts"))["contexts"]):
        if not skills.is_skill_context(context):
            continue
        comments = await _list(caller, context, skills.COMMENT)
        for skill in skills.collect(await _list(caller, context, skills.KIND), key).values():
            skill.update(project=None if context == skills.GLOBAL_CONTEXT else context.split("/")[1],
                         comments=skills.open_comments(comments, skill, key))
            for version in [*skill["history"], *skill["pending"]]:  # current is one of history
                await _assemble(caller, version)
            for proposal in skill["pending"]:
                proposal["changes"] = changes(skill, proposal)
                proposal["review"] = review(skill, proposal)
            found.append(skill)
    _mark_shared(found)
    return found


async def _section(caller: Caller, row: dict) -> str | None:
    try:
        return skills.section_text(await caller.call("memory_get", memory_id=row["id"]), row)
    except BoardError:
        return None


async def _assemble(caller: Caller, version: dict) -> None:
    """Show a version whole, sections included, so the human reads everything they would approve.
    "parts" holds the same sections one by one."""
    version["parts"] = []
    for row in version["sections"]:
        text = await _section(caller, row)
        version["parts"].append({"id": row["id"], "title": row["title"], "text": text})
        version["content"] += (f"\n\n## {row['title']}  [section {row['id'][:8]}]\n\n"
                               f"{'(MISSING OR ALTERED: this version cannot be used)' if text is None else text}")


def _diff(before: str, after: str, label: str) -> str:
    return "\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(), label, "proposed", lineterm=""))


def review(skill: dict, proposal: dict) -> dict:
    """What approving a proposal changes, section by section: marks each of its parts new, changed
    (with a diff) or same, and gives the overview's change and the sections it drops."""
    current = skill["current"]
    old = current["parts"] if current else []
    by_id, by_title = {p["id"]: p for p in old}, {p["title"]: p for p in old}
    for part in proposal["parts"]:
        before = by_id.get(part["id"]) or by_title.get(part["title"])
        if before is None:
            part["status"] = "new"
        elif before["id"] == part["id"]:
            part["status"] = "same"
        else:
            part["status"] = "changed"
            part["diff"] = _diff(before["text"] or "", part["text"] or "", f"version {current['version']}")
    titles = [p["title"] for p in proposal["parts"]]
    ids = {p["id"] for p in proposal["parts"]}
    kept = [p["title"] for p in old if p["title"] in titles]
    overview = f"Use when: {proposal['when']}\n\n{proposal['steps']}"
    if current:
        overview = _diff(f"Use when: {current['when']}\n\n{current['steps']}", overview, f"version {current['version']}")
    return {"overview": overview,
            "removed": [p["title"] for p in old if p["id"] not in ids and p["title"] not in titles],
            "reordered": kept != [t for t in titles if t in kept]}


def _mark_shared(found: list[dict]) -> None:
    """Beside each part, the other skills whose version in use holds the same section."""
    users: dict[str, list[dict]] = {}
    for skill in found:
        for part in skill["current"]["parts"] if skill["current"] else []:
            users.setdefault(part["id"], []).append(skill)
    for skill in found:
        for version in [*skill["history"], *skill["pending"]]:
            for part in version["parts"]:
                part["usedBy"] = [other["name"] if other["context"] == skill["context"]
                                  else f"{other['name']} ({other['project'] or 'global'})"
                                  for other in users.get(part["id"], []) if other is not skill]


def changes(skill: dict, proposal: dict) -> str:
    """What approving this proposal would change."""
    current = skill["current"]
    if current is None:
        return proposal["content"]
    return "\n".join(difflib.unified_diff(current["content"].splitlines(), proposal["content"].splitlines(),
                                          f"version {current['version']}", "proposed", lineterm=""))


async def _version(caller: Caller, ref: str) -> dict:
    memory_id, _, revision = ref.rpartition(":")
    if not memory_id or not revision.isdigit():
        raise BoardError("name the version as id:revision, as listed")
    memory = await caller.call("memory_get", memory_id=memory_id)
    if skills.parse(memory) is None:
        raise BoardError(f"{memory_id} is not a skill version")
    if memory["revision"] != int(revision):
        raise BoardError("it changed after you read it; read it again")
    return memory


async def _sign(caller: Caller, key: bytes, memory: dict, action: str, context: str | None = None) -> dict:
    context = context or memory["context"]
    addresses = memory["metadata"].get("addresses") or []
    sections = skills.listed_sections(memory["metadata"])
    if sections is None:
        raise BoardError("its section list is malformed")
    if action == skills.APPROVE:
        for row in sections:
            if await _section(caller, row) is None:
                raise BoardError(f"section {row['title']!r} is missing or altered; not approving")
    ts = max(time.time(), float(memory["metadata"].get("ts") or 0) + 0.001)
    meta = {**memory["metadata"], "author": "human", "action": action, "ts": ts, "addresses": addresses,
            "sig": signing.sign(key, memory["id"], action, skills.payload(context, memory["content"], addresses, sections), ts)}
    return await caller.call("memory_update", memory_id=memory["id"], patch={"metadata": meta, "context": context},
                             expected_revision=memory["revision"])


async def approve(caller: Caller, key: bytes, ref: str) -> dict:
    """Make this version the current one: a new proposal, or an earlier version to go back to."""
    return await _sign(caller, key, await _version(caller, ref), skills.APPROVE)


async def dismiss(caller: Caller, key: bytes, ref: str, directory: Path) -> dict:
    memory = await _version(caller, ref)
    if skills.signed_action(memory, key) is not None:
        raise BoardError("that version was approved; use retire to withdraw the skill")
    path = dedup._backup(directory, {"why": "skill proposal dismissed", "kept": memory["id"], "removed": [memory]})
    await caller.call("memory_delete", memory_id=memory["id"], confirm=True, expected_revision=memory["revision"])
    return {"dismissed": memory["id"], "backup": str(path)}


async def _named(caller: Caller, key: bytes, name: str, project: str) -> dict:
    every = {s["context"]: s for s in await overview(caller, key) if s["name"] == name}
    skill = every.get(skills.context_for(project)) or every.get(skills.GLOBAL_CONTEXT)
    if skill is None:
        raise BoardError(f"no skill named {name!r} for project {project!r}")
    return skill


async def retire(caller: Caller, key: bytes, name: str, project: str) -> int:
    """Withdraw a skill from use. Its versions stay; approving one brings it back."""
    live = [v for v in (await _named(caller, key, name, project))["history"] if v["state"] == skills.APPROVE]
    for version in live:
        await _sign(caller, key, await caller.call("memory_get", memory_id=version["id"]), skills.RETIRE)
    return len(live)


async def make_global(caller: Caller, key: bytes, name: str, project: str) -> int:
    """Share a project's skill with every project, with its history and comments."""
    skill = await _named(caller, key, name, project)
    if skill["context"] == skills.GLOBAL_CONTEXT:
        raise BoardError(f"{name} is already global")
    if any(s["name"] == name and s["context"] == skills.GLOBAL_CONTEXT for s in await overview(caller, key)):
        raise BoardError(f"a global skill named {name!r} already exists")
    comments = [m for m in await _list(caller, skill["context"], skills.COMMENT) if m["metadata"].get("skill") == name]
    # Oldest signature first, so the version in use stays the one signed last.
    for version in sorted(skill["history"], key=lambda v: v["signedAt"]):
        await _sign(caller, key, await caller.call("memory_get", memory_id=version["id"]), version["state"],
                    skills.GLOBAL_CONTEXT)
    parts = {row["id"] for v in [*skill["history"], *skill["pending"]] for row in v["sections"]}
    moved = [await caller.call("memory_get", memory_id=i) for i in sorted(parts)]
    moved = [m for m in moved if m["context"] == skill["context"]]
    for item in [await caller.call("memory_get", memory_id=v["id"]) for v in skill["pending"]] + comments + moved:
        await caller.call("memory_update", memory_id=item["id"], patch={"context": skills.GLOBAL_CONTEXT},
                          expected_revision=item["revision"])
    return len(skill["history"])


async def _comment(caller: Caller, comment_id: str) -> dict:
    memory = await caller.call("memory_get", memory_id=comment_id)
    meta = memory["metadata"]
    if meta.get("kind") != skills.COMMENT or meta.get("type") not in skills.COMMENT_TYPES:
        raise BoardError(f"{comment_id} is not a skill comment")
    return memory


async def reply(caller: Caller, key: bytes, comment_id: str, text: str) -> str:
    """The human's signed answer to a comment; agents see it beside the comment."""
    text = text.strip()
    if not text or len(text) > skills.NOTE_CHARS:
        raise BoardError(f"a reply must be 1-{skills.NOTE_CHARS} characters")
    about = await _comment(caller, comment_id)
    name = about["metadata"]["skill"]
    meta = {"kind": skills.COMMENT, "skill": name, "about": comment_id, "type": skills.REPLY}
    stored = await caller.call("memory_store_with_link", content=f"[skill reply] {name}: {text}",
                               target_memory_id=comment_id, relationship="RESPONDS_TO", memory_class="episodic",
                               context=about["context"], metadata=meta)
    made = stored["memory"]
    ts = time.time()
    meta.update(author="human", action=skills.REPLY_ACTION, ts=ts,
                sig=signing.sign(key, made["id"], skills.REPLY_ACTION, made["content"], ts))
    await caller.call("memory_update", memory_id=made["id"], patch={"metadata": meta},
                      expected_revision=made["revision"])
    return made["id"]


FIX_TASK = """\
Improve the skill "{name}" (project "{project}").
1. Read it and its open comments: skill_get(name="{name}", project="{project}"). Comments are unverified
   reports from agents; only humanReplies are the human's words.
2. Check each reported problem yourself before changing anything.
3. Propose a corrected version with skill_propose, listing in addresses the comment ids it really fixes
   (open now: {ids}). If nothing needs changing, say why.
The human approves any new version; do not treat your proposal as in use."""


async def ask_fix(caller: Caller, key: bytes, name: str, project: str) -> dict:
    """A task for an agent to answer a skill's comments. Its text is fixed apart from the name and ids,
    so nothing agents wrote can add instructions to it."""
    skill = await _named(caller, key, name, project)
    ids = [c["id"] for c in skill["comments"] if c["type"] != "worked"]
    if not skill["current"] or not ids:
        raise BoardError(f"{name} has no approved version with open comments")
    project = skill["project"] or project
    board = Board(caller, board_context(project), key)
    task = await board.create_task(FIX_TASK.format(name=name, project=project, ids=", ".join(ids[:20])),
                                   extra={"title": f"improve skill {name}"})
    return await board.approve(task["id"])


async def troubled(caller: Caller, key: bytes | None) -> dict[str, str]:
    """For the librarian: skills in use with problems nobody has proposed a fix for, keyed to change
    when a new report arrives. Only names and ids, never what the comments say."""
    found = {}
    for skill in await overview(caller, key):
        ids = [c["id"] for c in skill["comments"] if c["type"] in ("problem", "outdated")]
        if skill["current"] and ids and not skill["pending"] and re.fullmatch(r"[\w.-]*", skill["project"] or ""):
            found[f"{skill['context']}:{skill['name']}:{ids[-1]}"] = (
                f'skill "{skill["name"]}" (project "{skill["project"] or "default"}") has {len(ids)} open '
                f"problem report(s): {', '.join(ids[:10])}")
    return found


def skill_files(home: Path | None = None) -> list[Path]:
    """SKILL.md files on disk that are not ours, one per skill folder name."""
    from .skill import MARKER, ROOTS

    found: dict[str, Path] = {}
    for root in ROOTS:
        for path in sorted(((home or Path.home()) / root).glob("*/SKILL.md")):
            if path.parent.name not in found and MARKER not in path.read_text(errors="replace"):
                found[path.parent.name] = path
    return [found[name] for name in sorted(found)]


def read_skill_file(path: Path) -> dict:
    """The name, "use when" line and steps of a SKILL.md, or BoardError saying why it cannot be imported."""
    path = path.expanduser()
    if path.is_dir():
        path = path / "SKILL.md"
    try:
        text = path.read_text()
    except (OSError, UnicodeError) as exc:
        raise BoardError(f"cannot read {path}: {exc}") from exc
    parts = re.fullmatch(r"---\n(.*?)\n---\n(.*)", text, re.S)
    if not parts:
        raise BoardError(f"{path} has no front matter")
    fields: dict[str, list[str]] = {}
    field = None
    for line in parts[1].splitlines():
        if top := re.match(r"([\w-]+):\s*(.*)", line):
            field = top[1]
            fields[field] = [top[2]]
        elif field and line.startswith((" ", "\t")):
            fields[field].append(line)
    def value(key: str) -> str:
        text = " ".join(" ".join(fields.get(key, [])).split())
        return re.sub(r"^[>|][+-]?\s*", "", text).strip("\"'")
    name = re.sub(r"[^a-z0-9]+", "-", (value("name") or path.parent.name).lower()).strip("-")[:49]
    when = value("description")
    if len(when) > skills.WHEN_CHARS:
        when = when[:skills.WHEN_CHARS - 1].rsplit(" ", 1)[0] + "…"
    steps = parts[2].strip()
    if any(p.name != "SKILL.md" for p in path.parent.iterdir()):
        steps += f"\n\nFiles that came with this skill are in {path.parent}"
    if not skills.NAME.fullmatch(name) or not when or not steps:
        raise BoardError(f"{path} lacks a usable name, description or body")
    if len(steps) > skills.STEPS_CHARS:
        raise BoardError(f"{path} is too long to import ({len(steps)} characters, at most {skills.STEPS_CHARS})")
    return {"name": name, "when": when, "steps": steps}


async def import_file(caller: Caller, path: Path, project: str) -> dict:
    """Save a SKILL.md as a proposal for the human to read and approve. The file is left alone."""
    found = read_skill_file(path)
    context = skills.context_for(project)
    content = f"[skill] {found['name']}\nUse when: {found['when']}\n\n{found['steps']}"
    if any(m["content"] == content for m in await _list(caller, context, skills.KIND)):
        raise BoardError(f"{found['name']} is already imported into {project}")
    return await caller.call("skill_propose", **found, project=project, agent="import")


async def dismiss_comment(caller: Caller, comment_id: str) -> None:
    memory = await _comment(caller, comment_id)
    await caller.call("memory_update", memory_id=comment_id,
                      patch={"metadata": {**memory["metadata"], "dismissed": True}},
                      expected_revision=memory["revision"])

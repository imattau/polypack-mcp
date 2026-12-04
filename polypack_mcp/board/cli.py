"""polypack-board: command-line front end for humans, agents and the shell plugin."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import activity, agents, confine, dedup, permission, plans, projects, routing, settings, signing, skill, skillbook, tokens, tuning
from .caller import DEFAULT_URL, BoardError, McpCaller, is_connection_failure, unwrap_error
from .core import Board, board_context
from .protocol import PROTOCOL

STATE_DIR = Path(os.environ.get("POLYPACK_BOARD_STATE", "~/.local/state/polypack-board")).expanduser()
KILL_FILE = Path(os.environ.get("POLYPACK_BOARD_KILL_FILE", "~/.local/state/polypack-board/PAUSE")).expanduser()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="polypack-board", description="Shared task board for coordinating agents")
    p.add_argument("--url", default=os.environ.get("POLYPACK_BOARD_URL", DEFAULT_URL))
    p.add_argument("--project", default=os.environ.get("POLYPACK_BOARD_PROJECT", "default"))
    p.add_argument("--context", help="override the board context (default omarchy/<project>/board)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True)

    n = sub.add_parser("new", help="create a task; without text, a blank one that the first steer starts")
    n.add_argument("text", nargs="?", default="")
    n.add_argument("--priority", type=int, default=0); n.add_argument("--agent")
    n.add_argument("--all", action="store_true", help="ask every enabled agent, then have one summarise the answers")
    ls = sub.add_parser("list", help="list tasks"); ls.add_argument("--status")
    ls.add_argument("--archived", action="store_true", help="list the project's archive instead")
    ls.add_argument("--activity", action="store_true", help="include when each task was last active (activeAt)")
    for name in ("show",):
        s = sub.add_parser(name, help="task with its full thread"); s.add_argument("task_id")
    for name in ("claim", "heartbeat"):
        s = sub.add_parser(name); s.add_argument("task_id"); s.add_argument("--agent", required=True)
        s.add_argument("--lease", type=int, default=900, help="lease seconds")
    for name, arg in (("complete", "summary"), ("block", "reason"), ("handoff", "note")):
        s = sub.add_parser(name); s.add_argument("task_id"); s.add_argument(arg); s.add_argument("--agent", required=True)
    r = sub.add_parser("reply"); r.add_argument("task_id"); r.add_argument("text"); r.add_argument("--agent", required=True)
    r.add_argument("--to", help="steer id being acknowledged")
    st = sub.add_parser("steer", help="human guidance for a task"); st.add_argument("task_id"); st.add_argument("text")
    for name in ("pause", "cancel", "resume"):
        c = sub.add_parser(name); c.add_argument("task_id")
    mg = sub.add_parser("merges", help="proposed merges of memories: list, approve or dismiss one")
    mg.add_argument("action", nargs="?", default="list", choices=["list", "approve", "dismiss"])
    mg.add_argument("proposal", nargs="?", help="id:revision, as listed")
    sks = sub.add_parser("skills", help="skills kept in Polypack: list, show <name>, approve/dismiss <id:revision>, "
                                        "retire/global/fix <name>, reply <comment id> <text>, dismiss-comment <id>, "
                                        "import [SKILL.md ...]")
    sks.add_argument("action", nargs="?", default="list", choices=["list", "show", "approve", "dismiss", "retire",
                                                                  "global", "fix", "reply", "dismiss-comment", "import"])
    sks.add_argument("target", nargs="?")
    sks.add_argument("rest", nargs="*")
    sks.add_argument("--text", help="with reply: the reply; --text=... if it starts with a dash")
    cf = sub.add_parser("confine", help="run an agent so it can write only to this folder: confine <agent> -- <command>")
    cf.add_argument("name"); cf.add_argument("command", nargs=argparse.REMAINDER)
    ap = sub.add_parser("approve", help="sign off an agent-created task, or the plan of a split task"); ap.add_argument("task_id")
    ap.add_argument("--plan", help="id:revision of the plan you read")
    pend = sub.add_parser("pending", help="unacknowledged steers for a task"); pend.add_argument("task_id")
    pj = sub.add_parser("projects", help="projects and the kill-switch state; browse folders, add or remove a project")
    pj.add_argument("action", nargs="?", choices=("list", "folders", "add", "remove"), default="list")
    pj.add_argument("target", nargs="?", help="a folder (folders, add) or a project name (remove)")
    pj.add_argument("--name", default="", help="add: project name (default: from the folder)")
    pj.add_argument("--copy", action="store_true", help="add: work on a clone in ~/Work/projects, not the folder")
    rs = sub.add_parser("restore", help="bring an archived task back; one waiting to run returns paused")
    rs.add_argument("task_id")
    ar = sub.add_parser("archive", help="move a task, or all old finished tasks, to <context>/archive; deletes nothing")
    ar.add_argument("task_id", nargs="?")
    ar.add_argument("--older-than", type=int, default=86400, help="without a task: age in seconds (default a day)")
    sub.add_parser("protocol", help="print the agent protocol block for ~/.agents/AGENTS.md")
    sk = sub.add_parser("skill", help="a skill that teaches agents these commands: status, install or remove")
    sk.add_argument("action", nargs="?", choices=("status", "install", "remove"), default="status")
    sub.add_parser("init-key", help="create the human signing key")
    ag = sub.add_parser("agents", help="list, add, remove or ignore the agents Omarchy manages")
    ag.add_argument("action", nargs="?", choices=("list", "add", "remove", "ignore"), default="list")
    ag.add_argument("name", nargs="?")
    ag.add_argument("--no-permission-prompts", action="store_true",
                    help="with add: accept an agent that runs commands without asking")
    se = sub.add_parser("settings", help="show settings, or change one: settings <key> <value>")
    se.add_argument("key", nargs="?"); se.add_argument("value", nargs="?")
    act = sub.add_parser("activity", help="latest output of a task's background agent"); act.add_argument("task_id")
    sub.add_parser("permission-hook", help="Claude Code hook: ask about a permission request on the desktop")
    md = sub.add_parser("models", help="model names an agent offers, to use with settings model.<agent> <name>")
    md.add_argument("name")
    sub.add_parser("usage", help="how each enabled agent is ranked right now")
    sub.add_parser("tokens", help="average tokens per background run, with and without a briefing")
    sub.add_parser("kill", help="stop the dispatcher launching or running agents")
    sub.add_parser("unkill", help="clear the kill switch")
    return p


def _task_line(t: dict) -> str:
    m = t["metadata"]
    extra = f" owner={m['owner']}" if m.get("owner") else ""
    return f"{t['id'][:8]}  {m.get('status', '?'):9} p{m.get('priority', 0)}{extra}  {m.get('title') or t['content'][7:80]}"


def _emit(args: argparse.Namespace, data: Any, text: str) -> None:
    print(json.dumps(data, indent=2) if args.json else text)


async def _permission_hook(args: argparse.Namespace) -> int:
    task = os.environ.get("POLYPACK_BOARD_TASK", "")
    request, allowed = {}, False
    marker = STATE_DIR / "waiting" / task if task else None
    try:
        request = json.loads(sys.stdin.read())
        if marker:
            marker.parent.mkdir(parents=True, exist_ok=True); marker.touch()
        title = f"{os.environ.get('POLYPACK_BOARD_AGENT', 'An agent')} asks permission (task {task[:8] or '?'})"
        allowed = await asyncio.to_thread(permission.ask, request, title, STATE_DIR)
    except Exception as exc:  # any failure means "no"
        print(f"permission request failed: {exc}", file=sys.stderr)
    finally:
        if marker:
            marker.unlink(missing_ok=True)
    print(json.dumps(permission.decision(allowed)), flush=True)
    if task:  # best effort: record it in the task thread
        try:
            async with McpCaller(args.url).open() as caller:
                await Board(caller, args.context or board_context(args.project), None).reply(
                    task, "permission-log", permission.summary(request, allowed))
        except BaseException as exc:
            if not is_connection_failure(exc):
                raise
    return 0


def _agents(args: argparse.Namespace) -> int:
    try:
        if args.action != "list":
            if not args.name:
                raise ValueError(f"usage: polypack-board agents {args.action} <name>")
            if args.action == "add":
                agents.add(args.name, args.url, allow_unguarded=args.no_permission_prompts)
            else:
                getattr(agents, args.action)(args.name)
        rows = agents.discover()
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"error: {exc}", file=sys.stderr); return 1
    lines = []
    for r in rows:
        state = ("enabled" if r["enabled"] else "unsupported" if not r["supported"]
                 else "ignored" if r["ignored"] else "available")
        note = "  (no permission prompts)" if r["unguarded"] else ""
        lines.append(f"{r['name']:12} {state:12} {r['label']}{note}")
    _emit(args, rows, "\n".join(lines) or "(no agents installed)")
    return 0


async def _memory_overview(url: str) -> dict:
    """Memory counts by context and the merges waiting for a decision."""
    async with McpCaller(url).open() as caller:
        listed = await caller.call("memory_list_contexts")
        counts = {**listed.get("counts", {})}
        if listed.get("unscopedCount"):
            counts["(no context)"] = listed["unscopedCount"]
        return {"memories": {"total": sum(counts.values()), "contexts": counts},
                "merges": await dedup.proposals(caller)}


def _skill_summary(s: dict) -> str:
    current = s["current"]
    state = f"version {current['version']}" if current else "retired" if s["history"] else "new"
    notes = [c for c in s["comments"] if c["type"] != "worked"]
    lines = [f"{s['name']}  [{s['context']}]  {state}  worked={len(s['comments']) - len(notes)} comments={len(notes)}"]
    lines += [f"  waiting: {p['id']}:{p['revision']} by {p['agent']}" for p in s["pending"]]
    return "\n".join(lines)


def _skill_detail(s: dict) -> str:
    out = [_skill_summary(s)]
    for v in s["history"]:
        used = " (in use)" if s["current"] and v["id"] == s["current"]["id"] else ""
        out.append(f"  version {v['version']} {v['id']}:{v['revision']} {v['state']}{used}")
    if s["current"]:
        out += ["", s["current"]["content"]]
    for p in s["pending"]:
        out += ["", f"--- proposed by {p['agent']}: {p['id']}:{p['revision']}", skillbook.changes(s, p)]
        if s["current"] and p["improves"] != s["current"]["id"]:
            out.append("(written against an older version than the one in use)")
        if p["addresses"]:
            out.append(f"closes comments: {', '.join(p['addresses'])}")
    out.append("")
    for c in s["comments"]:
        if c["type"] != "worked":
            out.append(f"{c['type']:10} {c['agent']} {c['date']} {c['id']}: {c['note']}")
            out += [f"           you replied: {r}" for r in c["humanReplies"]]
    return "\n".join(out).rstrip()


async def _skills(args: argparse.Namespace, caller) -> int:
    action, target = args.action, args.target
    signs = action in ("approve", "retire", "global", "fix", "reply")
    if action == "import":
        return await _import(args, caller, [p for p in [target, *args.rest] if p])
    key = signing.load_key(create=signs)
    if action == "list":
        rows = await skillbook.overview(caller, key)
        _emit(args, rows, "\n".join(map(_skill_summary, rows)) or "(no skills)")
        return 0
    if not target or ((args.rest or args.text) and action != "reply"):
        wanted = "id:revision" if action in ("approve", "dismiss") else "comment id> <text" if action == "reply" else "name or id"
        raise BoardError(f"usage: polypack-board skills {action} <{wanted}>")
    if action == "show":
        rows = [s for s in await skillbook.overview(caller, key) if s["name"] == target]
        if not rows:
            raise BoardError(f"no skill named {target!r}")
        _emit(args, rows, "\n\n".join(map(_skill_detail, rows)))
    elif action == "approve":
        done = await skillbook.approve(caller, key, target)
        _emit(args, done, f"approved {done['id']}")
    elif action == "dismiss":
        done = await skillbook.dismiss(caller, key, target, STATE_DIR / "merged")
        _emit(args, done, f"dismissed; backup: {done['backup']}")
    elif action == "retire":
        n = await skillbook.retire(caller, key, target, args.project)
        _emit(args, {"retired": n}, f"retired {n} version(s)")
    elif action == "global":
        n = await skillbook.make_global(caller, key, target, args.project)
        _emit(args, {"moved": n}, f"{target} is now global")
    elif action == "fix":
        task = await skillbook.ask_fix(caller, key, target, args.project)
        _emit(args, task, f"task {task['id']}")
    elif action == "reply":
        made = await skillbook.reply(caller, key, target, args.text or " ".join(args.rest))
        _emit(args, {"id": made}, "replied")
    else:
        await skillbook.dismiss_comment(caller, target)
        _emit(args, {"dismissed": target}, "comment dismissed")
    return 0


async def _import(args: argparse.Namespace, caller, paths: list[str]) -> int:
    if not paths:
        found = [str(p) for p in skillbook.skill_files()]
        _emit(args, found, "\n".join(found + ["Import any with: polypack-board skills import <path> ..."])
              if found else "(no skill files found)")
        return 0
    results, failed = [], 0
    for path in paths:
        try:
            made = await skillbook.import_file(caller, Path(path), args.project)
            results.append({"path": path, "name": made["name"], "id": made["id"]})
        except BoardError as exc:
            failed += 1
            results.append({"path": path, "error": str(exc)})
    _emit(args, results, "\n".join(f"skipped: {r['error']}" if "error" in r else
                                   f"{r['name']}: waiting for approval (skills show {r['name']})" for r in results))
    return 1 if failed else 0


async def _run(args: argparse.Namespace) -> int:
    context = args.context or board_context(args.project)
    cmd = args.cmd
    if cmd == "confine":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        try:
            if not command:
                raise ValueError("usage: polypack-board confine <agent> -- <command>")
            confine.run(args.name, command)
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr); return 1
    if cmd == "protocol":
        print(PROTOCOL.format(context=context)); return 0
    if cmd == "tokens":
        rows = tokens.summary(STATE_DIR / "tokens.jsonl")
        _emit(args, rows, "\n".join(
            [f"{'agent':10} {'briefed':8} {'runs':>4} {'new input':>10} {'cached':>10} {'output':>8}"] +
            [f"{r['agent']:10} {'yes' if r['briefed'] else 'no':8} {r['runs']:>4} {r['fresh']:>10} "
             f"{r['cached']:>10} {r['output']:>8}" for r in rows]
            + ["Averages per run. Tasks differ, so compare many runs before drawing a conclusion."])
              if rows else "No runs measured yet.")
        return 0
    if cmd == "skill":
        rows = {"install": skill.install, "remove": skill.remove, "status": skill.status}[args.action]()
        _emit(args, rows, "\n".join(f"{state:14} {path}" for path, state in rows.items()))
        return 0
    if cmd == "init-key":
        existed = signing.DEFAULT_KEY_PATH.exists(); signing.load_key(create=True)
        print(f"{'Key already exists' if existed else 'Created'}: {signing.DEFAULT_KEY_PATH}"); return 0
    if cmd == "models":
        found = tuning.models(args.name)
        _emit(args, found, "\n".join(found) or f"({args.name} lists no models; type a name)")
        return 0
    if cmd == "projects" and args.action != "list":
        if args.action == "folders":
            found = projects.folders(args.target or "")
            _emit(args, found, "\n".join(f["path"] for f in found["folders"]))
            return 0
        if os.environ.get("POLYPACK_BOARD_TASK"):
            raise BoardError(f"projects {args.action} is for the human; a dispatched run cannot change where agents work")
        if not args.target:
            raise BoardError(f"usage: polypack-board projects {args.action} <{'folder' if args.action == 'add' else 'name'}>")
        if args.action == "add":
            made = projects.add(args.target, args.name, args.copy)
            _emit(args, made, f"added {made['name']} in {made['cwd']}" + (f"\n{made['note']}" if made["note"] else ""))
        else:
            gone = projects.remove(args.target)
            _emit(args, gone, f"removed {gone['name']}; {gone['cwd']} and its board are kept")
        return 0
    if cmd == "usage":
        names = [r["name"] for r in agents.discover() if r["enabled"]]
        router, now = routing.Router(), time.time()
        ranked = router.rank(names, now)
        rows = ranked + [router.read(n, now) for n in names if n not in {u.name for u in ranked}]
        _emit(args, [asdict(u) for u in rows],
              "\n".join(f"{number}. {u.name:10} {u.state:8} {u.detail}" if u in ranked else
                        f"-  {u.name:10} skipped: {u.state}, {u.detail}"
                        for number, u in enumerate(rows, 1))
              + "\nNext launch goes to 1. Measured agents are ordered by spare pace; unmeasured ones follow, in turns."
              if rows else "(no agents added)")
        return 0
    if cmd == "agents":
        return _agents(args)
    if cmd == "settings":
        try:
            if args.key:
                if args.value is None:
                    raise ValueError("usage: polypack-board settings <key> <value>")
                settings.change(args.key, args.value, has_key=signing.load_key() is not None)
            data = {**settings.show(), "kill": KILL_FILE.exists()}
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            print(f"error: {exc}", file=sys.stderr); return 1
        try:
            data.update(await _memory_overview(args.url))
        except BaseException as exc:  # the screen still works while the server is down
            if not is_connection_failure(exc):
                raise
        _emit(args, data, "\n".join([f"{k}: {v}" for k, v in data["dispatcher"].items()]
                                    + [f"semantic: {data['semantic']['state']} ({data['semantic']['detail']})",
                                       f"kill switch: {'on' if data['kill'] else 'off'}"]))
        return 0
    if cmd == "permission-hook":
        return await _permission_hook(args)
    if cmd == "activity":
        try:
            lines = activity.tail(STATE_DIR, args.task_id)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr); return 1
        _emit(args, lines, "\n".join(lines) or "(no background activity)"); return 0
    if cmd in ("kill", "unkill"):
        if cmd == "kill":
            KILL_FILE.parent.mkdir(parents=True, exist_ok=True); KILL_FILE.touch()
        else:
            KILL_FILE.unlink(missing_ok=True)
        print(f"kill switch {'ON' if cmd == 'kill' else 'off'} ({KILL_FILE})"); return 0

    if cmd == "skills":
        async with McpCaller(args.url).open() as caller:
            return await _skills(args, caller)
    if cmd == "merges":
        async with McpCaller(args.url).open() as caller:
            board, backups = Board(caller, context), STATE_DIR / "merged"
            if args.action == "list":
                waiting = await dedup.proposals(caller)
                _emit(args, waiting, "\n\n".join(
                    f"{p['id']}:{p['revision']}" + (f"  CANNOT APPLY: {p['problem']}" if p["problem"] else "")
                    + f"\n  new: {p['content']}" + "".join(f"\n  old {s['id'][:8]}: {s['content']}" for s in p["sources"])
                    for p in waiting) or "(no merges waiting)")
                return 0
            proposal, _, revision = (args.proposal or "").rpartition(":")
            if not proposal or not revision.isdigit():
                raise BoardError(f"usage: polypack-board merges {args.action} <id:revision>")
            done = await getattr(dedup, args.action)(board, proposal, int(revision), backups)
            _emit(args, done, f"{args.action} ok; backup: {done['backup']}")
        return 0
    human = cmd in ("new", "approve", "steer", "pause", "cancel", "resume", "show", "list", "pending")
    key = signing.load_key(create=cmd in ("new", "approve", "steer", "pause", "cancel", "resume")) if human else None
    async with McpCaller(args.url).open() as caller:
        board = Board(caller, context, key)
        if cmd == "new" and args.all:
            if not args.text.strip() or args.agent:
                raise BoardError("usage: polypack-board new --all <question>")
            names = [n for n in agents._read(agents.config_path(), {}).get("agents", {}) if n != "default"]
            t = await plans.ask_all(board, args.text, names, args.priority)
            _emit(args, t, t["id"])
        elif cmd == "new":
            if args.text.strip():
                t = await board.create_task(args.text, priority=args.priority, agent=args.agent)
            else:
                t = await board.create_blank_task(priority=args.priority, agent=args.agent)
            if key and not t["metadata"].get("draft"):
                t = await board.approve(t["id"])
            _emit(args, t, t["id"])
        elif cmd == "list":
            tasks = await board.list_tasks(args.status, context=context + "/archive" if args.archived else None)
            if args.activity:
                await board.activity_times(tasks)
            _emit(args, tasks, "\n".join(_task_line(t) for t in tasks) or "(no tasks)")
        elif cmd == "show":
            items = await board.thread(args.task_id)
            lines = [f"{i['metadata'].get('kind', '?'):8} {i['metadata'].get('agent') or i['metadata'].get('author', ''):8} "
                     f"{'[verified]' if i.get('verified') else ''} {i['content']}" for i in items]
            _emit(args, items, "\n".join(lines))
        elif cmd in ("claim", "heartbeat"):
            t = await getattr(board, cmd)(args.task_id, args.agent, args.lease)
            _emit(args, t, f"{cmd} ok: {t['id']} lease_until={t['metadata'].get('lease_until')}")
        elif cmd in ("complete", "block", "handoff"):
            res = await getattr(board, cmd)(args.task_id, args.agent, getattr(args, {"complete": "summary", "block": "reason", "handoff": "note"}[cmd]))
            _emit(args, res, f"{cmd} ok: {args.task_id}")
        elif cmd == "reply":
            r = await board.reply(args.task_id, args.agent, args.text, args.to); _emit(args, r, r["id"])
        elif cmd == "approve":
            plan = await plans.pending_plan(board, args.task_id)
            if plan is None:
                if why := await board.nothing_to_approve(args.task_id):
                    raise BoardError(why)
                t = await board.approve(args.task_id)
                _emit(args, t, f"approved {t['id']}")
            elif not args.plan:
                steps = "\n".join(f"{n}. {s}" for n, s in enumerate(plans.steps_of(plan), 1))
                raise BoardError(f"read the plan, then approve it with --plan {plan['id']}:{plan['revision']}\n{steps}")
            else:
                plan_id, _, revision = args.plan.rpartition(":")
                made = await plans.approve_plan(board, args.task_id, plan_id, int(revision) if revision.isdigit() else -1)
                _emit(args, made, f"approved {len(made)} steps")
        elif cmd == "steer":
            s = await board.steer(args.task_id, args.text); _emit(args, s, s["id"])
        elif cmd in ("pause", "cancel", "resume"):
            s = await board.control(args.task_id, cmd); _emit(args, s, f"{cmd} ok: {args.task_id}")
        elif cmd == "pending":
            p = await board.pending_steers(args.task_id)
            _emit(args, p, "\n".join(f"{s['id']}  {'verified' if s['verified'] else 'UNVERIFIED'}  {s['content']}" for s in p) or "(none)")
        elif cmd == "projects":
            served = projects.configured()
            data = {"projects": sorted({*await board.projects(), *served}), "kill": KILL_FILE.exists(),
                    "folders": served}
            _emit(args, data, "\n".join(data["projects"]) + ("\n(kill switch ON)" if data["kill"] else ""))
        elif cmd == "restore":
            n = await board.restore_task(args.task_id); _emit(args, {"restored": n}, f"restored {n} task(s)")
        elif cmd == "archive":
            n = await (board.archive_task(args.task_id) if args.task_id else board.archive_finished(args.older_than))
            _emit(args, {"archived": n}, f"archived {n} task(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except BaseException as exc:  # the MCP client raises exception groups; show the real cause
        if not is_connection_failure(exc):
            raise
        err = unwrap_error(exc)
        if isinstance(err, BoardError):
            print(f"error: {err}", file=sys.stderr); return 1
        print(f"error: cannot reach polypack-mcp at {args.url}: {type(err).__name__}: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

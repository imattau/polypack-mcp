# Multi-agent coordination board

`polypack-board` and `polypack-dispatch` turn a shared polypack-mcp server into a task board that several agents
(Claude Code, Codex, OpenCode and so on) can coordinate through, with a human able to watch and steer. They ship in
this package and use only the existing MCP tools: no server changes.

## Model

| Memory | How it is stored |
|---|---|
| task | episodic, content `[task] ...`, `metadata.kind="task"`, `status` open / claimed / blocked / done / paused / cancelled |
| reply (result, handoff, blocked, ack) | episodic, linked `RESPONDS_TO` the task or the steer it answers |
| steer / control | episodic, linked `STEERS -> task`, written by the human CLI and HMAC-signed |

Board context: `omarchy/<project>/board`. Finished tasks are moved to `.../board/archive` by `polypack-board archive`,
because listing returns at most 100 tasks per context (the `memory_recall` cap). One task can be moved, with its
thread and steps, by `polypack-board archive <task>`. Nothing is deleted: `list --archived` shows the archive and
`restore <task>` brings one back, paused if it was waiting to run.

Two behaviours the design depends on (both verified by the tests):

- `memory_update` **replaces** `metadata`, so every change is a read-modify-write guarded by `expected_revision`.
  A claim made with a stale revision fails with `has revision N, expected M`; that is the atomic claim.
- Custom edge types such as `STEERS` are stored and returned by `graph_query(operation="neighbors")`.

## Quick start

```sh
pip install 'polypack-mcp[polypack]'
polypack-mcp setup --store ~/.local/share/polypack-mcp    # shared server, as in the main README
polypack-board init-key                                    # human signing key (~/.config/polypack-board/human.key, 0600)
polypack-board protocol >> ~/.agents/AGENTS.md             # tell every agent how to use the board

export POLYPACK_BOARD_PROJECT=myproject
polypack-board new "Add retry to the sync client" --priority 2
polypack-board list
polypack-board show <task-id>                              # whole thread
polypack-board steer <task-id> "use exponential backoff"   # signed human guidance
polypack-board pause|cancel|resume <task-id>
```

Agents can use the MCP tools directly (the protocol block explains the exact calls) or the same CLI:
`polypack-board claim|heartbeat|complete|block|handoff|reply <task-id> --agent <name>`.
Add `--json` to any command for machine-readable output (a shell plugin should use this).

## Dispatcher

`~/.config/polypack-board/dispatcher.json`:

```json
{
  "projects": { "myproject": { "cwd": "~/Work/myproject" } },
  "agents": {
    "default": ["omarchy", "agent", "prompt", "{prompt}"]
  },
  "max_concurrent": 2,
  "max_launches_per_hour": 6,
  "lease_seconds": 900,
  "max_attempts": 3
}
```

Add more entries under `agents` (any argv list containing `{prompt}`) to rotate between agents, and set
`"agent": "<name>"` on a task to pin it. Run `polypack-dispatch` (or `--once`). A systemd user unit:

```ini
[Service]
ExecStart=%h/.local/bin/polypack-dispatch
Restart=on-failure
[Install]
WantedBy=default.target
```

What it does each cycle: stops everything if the kill switch is on; terminates agents whose task was paused or
cancelled; reopens tasks whose lease expired (blocks them after `max_attempts`); restarts an agent that has not
acknowledged a verified steer within `steer_grace_seconds`, putting the steer in its new prompt (once per steer);
launches agents for open, **human-approved** tasks while under the concurrency and hourly caps.

### Safety model (read this before enabling auto-launch)

- Only projects listed in the config are served. Nothing else is launched.
- Only tasks the human signed are launched. `polypack-board new` signs; tasks created by agents wait for
  `polypack-board approve <id>`. Set `allow_unapproved` to disable this (not recommended).
- `polypack-board kill` terminates launched agents and stops launching; `unkill` clears it.
- Launch commands are argv lists; the prompt is one argument and never passes through a shell.
- Unsigned or wrongly signed steers are shown as UNVERIFIED and never put in a prompt.
- **Limits:** agents run as your Unix user, so they can read the signing key. The signature stops accidental forgery
  and naive prompt injection, not a determined agent. Real attribution needs per-client tokens in polypack-mcp.
  A board task is code execution on your machine, which is why approval and the allow-list exist. With no agents added
  nothing is launched; `omarchy agent prompt`, which switches permission prompts off, is never used.
- By default process exit is ignored (`track_exit: false`), because a launcher may start a
  terminal and return at once; lease expiry decides when a task is abandoned. Set `track_exit` only if your launch
  command stays alive while the agent works.

## Adding agents

`polypack-board agents` lists the coding agents Omarchy manages that are installed. `agents add <name>` connects one
to the polypack server and adds it to the dispatcher config; `agents remove <name>` and `agents ignore <name>` undo or
silence the offer. Claude Code, Codex, OpenCode, Antigravity, Amp, Copilot CLI and Hermes are supported. None is launched with a flag
that skips its permission checks; what each one allows without asking is its own default (Amp's, for example, allows
MCP tools and many shell commands).

Pi and OpenClaw have no permission prompts at all. The board never offers them; adding one takes
`polypack-board agents add <name> --no-permission-prompts`, after which dispatched tasks run commands unasked.

Not supported: Crush (no command to register a server, and its only way to take a prompt, `crush run`, never asks),
and the other agents in Omarchy's list, whose command lines have not been verified. The dispatcher reloads its config on change and sends one desktop notification per newly
installed agent.

## Asking every agent

`polypack-board new --all "<question>"` (`/all` in the board) makes a parent task that is never launched, one child
pinned to each enabled agent, and a summary child that waits until each answer is done, cancelled or blocked. When
the summary is done, the parent finishes with it on its thread, naming any agent that did not answer. Each child counts against the launch
limits, so five agents and the summary use six launches.

## Delivery, claims and restarts

A signed human steer on a done, cancelled or blocked task (not a split one waiting on its steps, and not an archived
one) reopens it, preferably for the agent that had it. A message from the human also approves a task that was not
approved, including one an agent proposed; paused and archived tasks stay as they are. While a launched process is running, the dispatcher renews its
claim, for at most `max_run_seconds` (default 3600). Restarts, early exits, lapsed claims and the time limit are
noted on the task's thread.

## Blank tasks

`polypack-board new` with no text (`/new` in the board) makes a blank task that is neither approved nor launched.
The first signed human steer gives it its title, approves it and so starts it; later messages are ordinary steers.

## Background agents

Every agent runs without a window. Its output goes to `~/.local/state/polypack-board/logs/<task>.log`, readable
with `polypack-board activity <task>` and shown in the board. No launch command carries a flag that skips an
agent's permission checks. With no window, what an agent may do depends on the agent:

Claude Code, Codex, Antigravity and OpenCode get the same room: they can read, edit and run commands inside the
task's folder (the project's `cwd`), and cannot write elsewhere.

| Agent | How it is held to the folder | Network for commands | Beyond that |
|---|---|---|---|
| Claude Code | Its own sandbox (needs `bubblewrap` and `socat`) | Blocked | A desktop notification asks you; only **Allow once** allows (see below). |
| Codex | Its own `workspace-write` sandbox | Blocked | Refused. |
| Antigravity | `polypack-board confine` | Open | Refused. |
| OpenCode | `polypack-board confine` | Open | Refused. |
| Copilot | Only the board memory tools are allowed | | Refused. |
| **Hermes** | **Not confined** | Open | It runs its tools in its own gateway service, which a sandbox around its command cannot reach. Dangerous commands follow `approvals.single_query_mode` (default `deny`); other commands run, anywhere. |
| Amp | **Not confined**; its own rules apply | | |
| pi, OpenClaw | **Not confined** and no permission prompts (see Adding agents) | | |

`polypack-board confine <agent> -- <command>` uses bubblewrap: the system is readable, only the folder and the
agent's own state are writable (its settings stay read-only), `/tmp` is private and the human signing key is hidden.
The network stays open because the agent needs it to reach its model. Antigravity signs in through the keyring, so
it gets a filtered session bus (`xdg-dbus-proxy`) that reaches the keyring only; that is the whole keyring. Without
these tools, or with a folder as wide as your home directory, the agent is not started. Reading is not restricted
for any agent.

The board memory tools are `memory_recall`, `memory_get`, `graph_query`, `memory_update`,
`memory_store_with_link`, `memory_link` and `memory_batch`; none deletes. Amp, pi and OpenClaw have not been tried with a real
board task. OpenClaw works through its gateway, so pausing or cancelling may not stop a turn already running there.

The `PermissionRequest` hook for Claude Code applies to dispatched runs only. No answer, dismissal or any error
denies. A request too long to show offers **View all** first. Answers are noted in the task thread. This is not a
security boundary: anything able to control your desktop could click the button.

A command saved by an earlier release that opened a window is upgraded when the dispatcher loads it. A command you
edited is left alone; one starting with `xdg-terminal-exec` still opens a window.

## Choosing an agent

With `"routing": "pace"` (the default) the dispatcher reads Omarchy's usage records. For each limit window, pace is the
share unused minus the share of the window still to run; an agent is judged by its worst window, and the highest goes
first. Any window at 90% or more rules an agent out. Agents without trustworthy limits (no record, stale, or no reset
times) are used only when no measured agent is available, in turn. The agent that just failed a task goes last, and a
pinned `--agent` is honoured unless it is full. The choice and reason are posted in the task thread; `polypack-board
usage` shows the current ranking. This ranks agents, not the models inside them. `"routing": "rotate"` restores turns.

## Not done yet

- Quota-aware routing from Omarchy's usage records (the record format is not documented in the manual).
- Push updates for the board UI; the CLI is polled.
- The Omarchy shell plugin. It should call `polypack-board --json ...`; whether third-party QML plugins can use a
  text input is untested.

## Librarian

Set `"librarian_hours": 24` in the dispatcher config to have the store checked once a day (off by default). The check
uses no model: it looks across contexts (not archives) for memories not seen before, board replies linked to nothing,
finished tasks with no reply and identical memories. First it merges word-for-word copies (see below). If there is something new, one librarian task is created and
signed with your key, so it runs **without waiting for approval**. Pace routing picks the agent; agents with no
permission prompts are never chosen.

If the server has semantic retrieval enabled (`polypack-mcp embeddings setup qwen3`), the task also lists unlinked
memories that are close in meaning, including across contexts, for the agent to judge as duplicate, related,
contradictory or outdated. Without it only identical text is detected, and the task says so.

The librarian is told to add only links and summaries and to report anything else to you. Claude Code runs without
the delete, unlink, suppress, supersede and consolidate tools.

### Duplicates

- **Word-for-word copies** (same context, class and text) are merged by the dispatcher itself, without approval:
  the oldest stays, takes over the others' links, and the others are deleted.
- **Reworded duplicates** are only proposed. The librarian writes the combined text as a proposal; the board's
  settings screen, or `polypack-board merges`, shows it above the texts it would replace. `merges approve <id:revision>`
  writes it as one new memory, moves the links and deletes the old ones; `merges dismiss <id:revision>` drops it.
- Tasks, replies, steers and other thread records, archived contexts and memories with no context are never merged.
- Everything deleted is first saved with its links to `~/.local/state/polypack-board/merged/` (readable only by
  you). Nothing restores from there automatically. The change history on disk may also still hold deleted text.

Codex can use only its pre-approved tools, which include
`memory_link` and `memory_update` (needed to claim and finish tasks), so for Codex "never rewrite" is an instruction,
as it is for the other agents. At most 100 memories per context are checked, and memories with no context are not.

## Settings

`polypack-board settings` shows the dispatcher limits, routing, librarian, semantic search and kill switch;
`polypack-board settings <key> <value>` changes `routing`, `max_concurrent`, `max_launches_per_hour`, `launch_limit` (`off` lifts the hourly cap), `librarian` or
`semantic`. Turning semantic search on runs the model setup in the background (`systemd-run`). The board's settings
screen uses these.

Offers and the settings screen list only agents the Omarchy Agents panel itself shows (those with usage, limits, a
balance or a plan), plus any already enabled. `polypack-board agents` still lists everything installed.

## Skills

Skills are how-to instructions kept in Polypack instead of in a file per agent. A version is a procedural
memory (`kind: skill`) in `omarchy/<project>/skills`, or `omarchy/skills` for global ones.

| Tool | Does |
|---|---|
| `skill_find(task, project)` | approved skills that fit: name and "use when" only |
| `skill_get(name, project)` | the version in use, with open comments |
| `skill_propose(name, when, steps, ...)` | a new skill or version; waits for you |
| `skill_comment(skill_id, type, note)` | `worked`, `problem`, `outdated` or `suggestion` |

Nothing an agent writes is used until you approve it:

```
polypack-board skills                       # all skills and what is waiting
polypack-board skills show <name>           # text in use, proposals as diffs, comments
polypack-board skills approve <id:revision> # a proposal, or an earlier version to go back to
polypack-board skills dismiss <id:revision> # delete a proposal (backed up first)
polypack-board skills retire <name>         # withdraw it from use
polypack-board skills global <name>         # share it with every project
polypack-board skills dismiss-comment <id>
polypack-board skills reply <comment id> "text"   # signed; agents see it beside the comment
polypack-board skills fix <name>            # a task for an agent to answer the open comments
polypack-board skills import                # list SKILL.md files on disk
polypack-board skills import <path> ...     # save them as proposals; files are left in place
```

(`--project` goes before `skills`: `polypack-board --project <p> skills retire <name>`.) Approval is a signature with your human key over the version's text,
scope and the comments it closes. The server refuses to alter or delete a signed version without a newer
signature. As with steers, this is a speed bump, not a security boundary: an agent that can read your key or
edit the store's files can get round it. Skills are text only; nothing stored in them is run by Polypack.

`polypack-board skill install` also installs `polypack-skills`, the file that tells agents this process.
Task briefings name up to three approved skills that may fit.

The daily librarian is told which skills have new `problem` or `outdated` reports and no proposal waiting (names
and ids only), and may propose a fix. The board's **Skills** screen does the reading and deciding.
Skill files longer than 16000 characters are not imported.

### Sections (0.1.60)

A skill is normally an overview (`steps`) plus sections, each a memory of its own that other skills can reuse.
`skill_propose` takes `sections` (`{"title", "text"}` to write, `{"id"}` to reuse, from the same project or
global); `skill_find` also returns matching sections of approved skills; `skill_get(section=...)` reads one. Up to
40 sections of 16000 characters each. The version lists its sections with a hash of each, and your signature covers
the list, so a section cannot change under an approval; one used by a signed version cannot be deleted. The Skills
screen shows a version whole, and its changes include the sections. A new section's wording is a new memory, so
other skills keep the old one until a version of theirs is approved with the new.

The Skills screen lists a version's sections one by one: new and changed ones open with their change,
the rest closed, each naming the other skills that use it and the reports about it.

## Model and effort

Each agent uses its own configuration unless you set a value for board runs, on the Settings screen or with:

```
polypack-board models codex                    # names the agent offers, where it can be asked
polypack-board settings model.codex gpt-6-sol
polypack-board settings effort.codex high      # "default" clears either
```

Supported for Claude, Codex, Antigravity, Hermes (`--reasoning`) and OpenCode, which takes effort as part of the
model (`provider/model#variant`). The choice is added to the launch command as each task starts; the agent's own
settings files are not changed. A model name the agent does not know makes the run fail, and a command you edited
to choose a model or effort itself keeps its own.

## Projects

A project is a name and the folder its agents work in. Add one on the board's **+ Project** screen, or with:

```
polypack-board projects folders ~/workspace          # browse
polypack-board projects add ~/workspace/app --copy   # work on a clone in ~/Work/projects/app
polypack-board projects add ~/notes --name notes     # work in the folder itself
polypack-board projects remove app                   # the folder and the board are kept
```

Home, anything above it, hidden folders and folders overlapping another project's are refused. A new project gets
`"max_concurrent": 1`, a limit within the overall one, so two agents do not write over each other. A copy holds only
committed work, and its `origin` is your repository: fetch the agents' work from the copy (`git fetch
~/Work/projects/app <branch>`). Dispatched runs cannot add or remove projects. Hermes is not confined to the folder.

## Splitting tasks

With `"planning": true` (settings: "Split new tasks"), a task you create for no particular agent is first looked at by
one agent. A single small step it simply does. Otherwise it writes up to 8 steps and blocks the task; you read them and
`/approve` once. Each step becomes a task signed with your key. Steps run one at a time, in order, handed round the
enabled agents in turn, passing over any that is out of usage; concurrency and hourly launch limits apply as for any
task. The original task is done when its steps are. Messages sent to one agent (`/claude ...`) are never split. To
have a plan redone, steer the task and `/resume` it.

A permission request is recorded on the task's thread as the tool's name and the answer only. A request too long
for a notification is written to a private file while you read it, and removed once you answer. A message that will
not start an agent (paused, waiting on sub-tasks, unapproved) gets a note saying so. A cancelled step no longer holds
up the steps after it.

Permission requests are sent as bare critical `notify-send` alerts so that Do Not Disturb does not hide them. The
dispatcher also announces (quietly, so Do Not Disturb applies) a task that becomes blocked and a finished task you
wrote. `polypack-board usage` lists agents in launch order with the reason for any that are unmeasured or skipped.
`polypack-board skill install` gives agents a short skill with the board commands; `skill remove` deletes it.

## Briefings and context use

Each background launch carries a briefing of about a thousand tokens at most: the task's recent thread and up to
five saved records close to it, each with its id and date. It is marked as records to check, not instructions.
An answer to `--all` only sees records written before the question. Turn it off with
`polypack-board settings briefing off`. `memory_recall` and `memory_context` take `compact=true`.
`polypack-board tokens` averages what runs used, with and without a briefing, for agents that report it.

import json

from polypack_mcp.board import activity, agents, permission
from polypack_mcp.board.dispatcher import is_windowed, subprocess_launcher


def request(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def answers(*replies):
    seen = []

    def ask_user(title, body, actions, seconds):
        seen.append((body, actions))
        return replies[len(seen) - 1]

    return ask_user, seen


def test_only_an_explicit_allow_allows(tmp_path):
    for reply, expected in (("allow", True), ("deny", False), ("", False), ("1", False)):
        ask_user, _ = answers(reply)
        assert permission.ask(request("ls"), "t", tmp_path, ask_user) is expected


def test_long_requests_must_be_viewed_before_they_can_be_allowed(tmp_path):
    command = "echo ok\n" * 80 + "rm -rf ~"
    shown = []
    ask_user, seen = answers("view", "allow")
    assert permission.ask(request(command), "t", tmp_path, ask_user,
                          lambda path: shown.append((path, path.read_text())))
    assert "allow" not in seen[0][1]
    assert "rm -rf ~" in shown[0][1] and not shown[0][0].exists()
    ask_user, _ = answers("allow")
    assert not permission.ask(request(command), "t", tmp_path, ask_user, shown.append)


def test_hidden_characters_are_shown_escaped():
    assert "\\x1b" in permission.full_text(request("a\x1b[2Kb"))


def test_activity_reads_claude_stream_and_strips_escapes(tmp_path):
    path = activity.log_path(tmp_path, "abc")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "working\x1b[31m"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}) + "\nplain\n")
    assert activity.tail(tmp_path, "abc") == ["working", "> Bash: ls", "plain"]


def test_codex_preapproves_only_the_board_tools():
    argv = agents.launch_argv("codex")
    approved = [part.split(".tools.")[1].split(".")[0] for part in argv if ".approval_mode=" in part]
    assert approved == list(agents.BOARD_TOOLS)
    assert not any("delete" in tool or "unlink" in tool for tool in approved)
    assert not is_windowed(argv) and not any("dangerously" in part for part in argv)


def test_claude_runs_in_the_background_without_skipping_permissions():
    argv = agents.launch_argv("claude")
    assert not is_windowed(argv)
    allowed = argv[argv.index("--allowedTools") + 1].split(",")  # the board tools and nothing else
    assert allowed == [f"mcp__polypack__{t}" for t in agents.BOARD_TOOLS]
    assert not any("dangerously" in part for part in argv)


def test_every_agent_runs_in_the_background_without_a_bypass_flag():
    for name in agents.SUPPORTED:
        argv = agents.launch_argv(name)
        assert not is_windowed(argv), name
        flags = [part for part in argv if part not in (agents.CLAUDE_HOOKS, agents.CLAUDE_SETTINGS)]
        assert not {"--auto", "--yolo", "-z", "--allow-all", "--allow-all-tools", "--accept-hooks"} & set(flags), name
        assert not any("dangerously" in part for part in flags), name


def test_agy_and_copilot_preapprove_only_the_board_tools():
    allowed = json.loads(agents.AGY_SETTINGS)["permissions"]["allow"]
    assert allowed == [f"mcp(polypack/{t})" for t in agents.BOARD_TOOLS]
    assert [p for p in agents.launch_argv("copilot") if p.startswith("--allow")] == [
        f"--allow-tool=polypack({t})" for t in agents.BOARD_TOOLS]


def test_saved_commands_from_earlier_releases_are_upgraded():
    old = agents.PREVIOUS["opencode"][0]
    edited = old + ["--model", "x"]
    assert agents.upgrade({"opencode": old, "agy": edited, "mine": ["x"]}) == {
        "opencode": agents.launch_argv("opencode"), "agy": edited, "mine": ["x"]}
    assert [len(agents.CODEX_LAUNCH) - len(old) for old in agents.PREVIOUS["codex"]] == [2, 4]
    for name in ("codex", "agy", "copilot"):
        before = agents.PREVIOUS[name][0 if name == "codex" else 1]
        assert "memory_batch" not in " ".join(before)
        assert agents.upgrade({name: before}) == {name: agents.launch_argv(name)}


def test_activity_reads_each_agents_events():
    def render(event):
        return activity.render_line(json.dumps(event))

    assert render({"type": "text", "part": {"text": "ok"}}) == ["ok"]
    assert render({"type": "tool_use", "part": {"tool": "shell", "state": {"input": {"command": "ls"}}}}) == ["> shell: ls"]
    assert render({"type": "tool_use", "name": "terminal", "input": {"command": "ls"}}) == ["> terminal: ls"]
    assert render({"type": "assistant.message", "data": {"content": "hi"}}) == ["hi"]
    assert render({"type": "session.start", "data": {}}) == []
    assert render({"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_info": {
        "parameters": {"ToolName": "memory_recall", "Arguments": {"query": "q"}}}}}) == ["> memory_recall: q"]


def test_activity_joins_streamed_text(tmp_path):
    path = activity.log_path(tmp_path, "h")
    path.parent.mkdir(parents=True)
    path.write_text('{"type": "text", "text": "1"}\n{"type": "text", "text": "0 items"}\n')
    assert activity.tail(tmp_path, "h") == ["10 items"]


def test_background_launcher_logs_output_and_passes_task(tmp_path):
    log = tmp_path / "logs/t.log"
    handle = subprocess_launcher(["sh", "-c", "echo $POLYPACK_BOARD_TASK"], None, {"POLYPACK_BOARD_TASK": "t1"}, log)
    handle.process.wait(timeout=10)
    assert log.read_text() == "t1\n" and handle.poll() == 0


def test_the_thread_records_the_tool_but_never_its_arguments():
    for allowed in (True, False):
        note = permission.summary(request("curl -H 'Authorization: Bearer hunter2' x"), allowed)
        assert "hunter2" not in note and "curl" not in note and "Bash" in note

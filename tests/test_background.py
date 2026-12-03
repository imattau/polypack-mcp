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
    assert permission.ask(request(command), "t", tmp_path, ask_user, shown.append)
    assert "allow" not in seen[0][1]
    assert "rm -rf ~" in shown[0].read_text()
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
    assert approved == list(agents.CODEX_BOARD_TOOLS)
    assert not any("delete" in tool or "unlink" in tool for tool in approved)
    assert not is_windowed(argv) and not any("dangerously" in part for part in argv)


def test_claude_runs_in_the_background_without_skipping_permissions():
    argv = agents.launch_argv("claude")
    assert not is_windowed(argv) and is_windowed(agents.launch_argv("opencode"))
    assert "--allowedTools" not in argv and not any("dangerously" in part for part in argv)


def test_background_launcher_logs_output_and_passes_task(tmp_path):
    log = tmp_path / "logs/t.log"
    handle = subprocess_launcher(["sh", "-c", "echo $POLYPACK_BOARD_TASK"], None, {"POLYPACK_BOARD_TASK": "t1"}, log)
    handle.process.wait(timeout=10)
    assert log.read_text() == "t1\n" and handle.poll() == 0

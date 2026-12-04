import shutil
import subprocess

import pytest

from polypack_mcp.board import agents, confine


def layout(tmp_path):
    home, work = tmp_path / "home", tmp_path / "home/Work/project"
    for part in (".local/share/opencode", ".gemini/config", ".gemini/antigravity-cli", ".config/polypack-board"):
        (home / part).mkdir(parents=True)
    work.mkdir(parents=True)
    key = home / ".config/polypack-board/human.key"
    key.write_text("secret")
    return home, work, key


def test_only_the_task_folder_and_agent_state_are_writable(tmp_path):
    home, work, key = layout(tmp_path)
    made = confine.command("agy", ["agy"], work, home=home, key=key, runtime=tmp_path, bwrap="bwrap")
    writable = [made[i + 1] for i, part in enumerate(made) if part == "--bind"]
    assert writable == [str(home / ".gemini"), str(work)]
    assert str(home / ".gemini/config") in made and made[-2:] == ["--", "agy"]
    assert made[made.index(str(key)) - 1] == "/dev/null"


def test_refuses_a_folder_that_would_open_up_home_and_agents_it_cannot_confine(tmp_path):
    home, work, key = layout(tmp_path)
    for folder in (home, tmp_path, home / ".local"):
        with pytest.raises(ValueError, match="too wide"):
            confine.command("opencode", ["x"], folder, home=home, key=key, bwrap="bwrap")
    with pytest.raises(ValueError, match="no sandbox"):
        confine.command("hermes", ["x"], work, home=home, key=key, bwrap="bwrap")


@pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")
def test_a_real_sandbox_blocks_writes_outside_the_folder(tmp_path):
    # tmp_path is under /tmp, which the sandbox replaces, so work in a folder beside the tests.
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as made:
        home, work, key = layout(Path(made))
        script = "echo a > inside; echo b > ../outside; cat " + str(key)
        done = subprocess.run(confine.command("opencode", ["sh", "-c", script], work, home=home, key=key),
                              capture_output=True, text=True)
        if "setting up uid map" in done.stderr or "Creating new namespace" in done.stderr:
            pytest.skip("this machine does not allow unprivileged sandboxes")
        assert (work / "inside").exists() and not (work.parent / "outside").exists()
        assert "secret" not in done.stdout


def test_launch_commands_confine_and_never_skip_permissions():
    for name in ("agy", "opencode"):
        argv = agents.launch_argv(name)
        assert argv[:4] == ["polypack-board", "confine", name, "--"]
    claude = agents.launch_argv("claude")
    assert "acceptEdits" in claude and '"sandbox"' in claude[claude.index("--settings") + 1]
    for name in agents.SUPPORTED:
        joined = " ".join(agents.launch_argv(name))
        assert not any(flag in joined for flag in ("--dangerously", "--yolo", "--auto "))
    old = agents.PREVIOUS["claude"][0]
    assert agents.upgrade({"claude": old})["claude"] == claude

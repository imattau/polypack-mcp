import json
import subprocess
from pathlib import Path

import pytest

from polypack_mcp.board import cli, projects
from test_dispatcher import new_task, scenario


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path.resolve() / "home"
    (home / "code" / "My App").mkdir(parents=True)
    (home / ".ssh").mkdir()
    config = tmp_path / "dispatcher.json"
    config.write_text(json.dumps({"projects": {"default": {"cwd": str(home / "Work/board")}}, "agents": {}}))
    monkeypatch.setenv("POLYPACK_BOARD_CONFIG", str(config))
    return home


def test_folders_hides_dot_folders(home):
    found = projects.folders(str(home), home=home)
    assert [f["name"] for f in found["folders"]] == ["code"]
    assert found["refusal"]
    assert projects.folders(str(home / "code/My App"), home=home)["name"] == "my-app"


@pytest.mark.parametrize("bad", [".", "..", ".ssh", "/etc"])
def test_unsafe_folders_are_refused(home, bad):
    with pytest.raises(ValueError):
        projects.add(str(home / bad), home=home)


def test_add_in_place_then_remove_keeps_the_folder(home):
    folder = home / "code/My App"
    made = projects.add(str(folder), home=home)
    assert made["name"] == "my-app" and projects.configured()["my-app"] == str(folder)
    with pytest.raises(ValueError, match="already"):
        projects.add(str(folder), home=home)
    with pytest.raises(ValueError, match="overlaps"):
        projects.add(str(home / "code"), name="all", home=home)
    projects.remove("my-app")
    assert folder.is_dir() and list(projects.configured()) == ["default"]
    with pytest.raises(ValueError, match="at least one"):
        projects.remove("default")


def test_copy_clones_and_warns_about_uncommitted_work(home):
    folder = home / "code/My App"
    git = ["git", "-C", str(folder), "-c", "user.email=a@b", "-c", "user.name=a"]
    subprocess.run([*git, "init", "-q"], check=True)
    (folder / "a").write_text("1")
    subprocess.run([*git, "add", "a"], check=True)
    subprocess.run([*git, "commit", "-qm", "a"], check=True)
    (folder / "b").write_text("2")
    made = projects.add(str(folder), copy=True, home=home)
    assert Path(made["cwd"]) == home / "Work/projects/my-app"
    assert (Path(made["cwd"]) / "a").exists() and not (Path(made["cwd"]) / "b").exists()
    assert "not committed" in made["note"]


def test_a_plain_folder_cannot_be_copied(home):
    with pytest.raises(ValueError, match="git repository"):
        projects.add(str(home / "code/My App"), copy=True, home=home)


def test_a_dispatched_run_cannot_add_projects(home, monkeypatch, capsys):
    monkeypatch.setenv("POLYPACK_BOARD_TASK", "x")
    assert cli.main(["projects", "add", str(home / "code")]) != 0
    assert "human" in capsys.readouterr().err


def test_a_project_limit_holds_within_the_overall_one(tmp_path):
    async def check(board, dispatcher, launcher):
        dispatcher.config.projects["demo"]["max_concurrent"] = 1
        await new_task(board, "one")
        await new_task(board, "two")
        assert (await dispatcher.cycle())["launched"] == 1
        assert (await dispatcher.cycle())["launched"] == 0

    scenario(check, tmp_path, max_concurrent=4)

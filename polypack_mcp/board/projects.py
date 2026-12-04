"""Projects the dispatcher serves: browse for a folder, add it, remove it. The human's actions only."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from . import agents

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
COPIES = "Work/projects"  # beside, not inside, the default project's folder
MAX_LISTED = 500
# Never let a repository's own settings run programs while it is only being looked at or copied.
GIT = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]


def configured() -> dict[str, str]:
    """Project name -> folder, as the dispatcher config has them."""
    data = agents._read(agents.config_path(), {})
    return {name: entry.get("cwd", "") for name, entry in data.get("projects", {}).items()}


def suggest_name(folder: Path) -> str:
    return re.sub(r"[^a-z0-9]+", "-", folder.name.lower()).strip("-")[:40].rstrip("-") or "project"


def _within(a: Path, b: Path) -> bool:
    return a == b or b in a.parents


def refusal(folder: Path, home: Path) -> str:
    """Why agents must not work in `folder`; empty when they may."""
    if folder == home or folder in home.parents:
        return "This is too wide: choose a folder for one project."
    roots = [home, Path("/run/media"), Path("/mnt")]
    if not any(root in folder.parents for root in roots):
        return "Choose a folder in your home directory or on a mounted drive."
    if any(part.startswith(".") for part in folder.parts):
        return "Hidden folders hold settings and keys, so they cannot be projects."
    return ""


def folders(path: str = "", home: Path | None = None) -> dict:
    home = (home or Path.home()).resolve()
    folder = Path(path).expanduser().resolve() if path else home
    if not folder.is_dir():
        raise ValueError(f"{folder} is not a folder")
    try:
        found = sorted((e for e in os.scandir(folder) if not e.name.startswith(".") and e.is_dir()),
                       key=lambda e: e.name.lower())
    except PermissionError:
        raise ValueError(f"{folder} cannot be read") from None
    return {"path": str(folder), "parent": str(folder.parent) if folder != folder.parent else "",
            "git": (folder / ".git").exists(), "refusal": refusal(folder, home), "name": suggest_name(folder),
            "folders": [{"name": e.name, "path": e.path, "git": os.path.exists(os.path.join(e.path, ".git"))}
                        for e in found[:MAX_LISTED]], "more": max(0, len(found) - MAX_LISTED)}


def _git(run, *args: str) -> str:
    done = run([*GIT, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=600)
    if done.returncode != 0:
        raise ValueError((done.stderr or done.stdout).strip()[-300:] or "git failed")
    return done.stdout


def add(folder: str, name: str = "", copy: bool = False, home: Path | None = None, run=subprocess.run) -> dict:
    home = (home or Path.home()).resolve()
    source = Path(folder).expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"{source} is not a folder")
    if why := refusal(source, home):
        raise ValueError(why)
    name = name or suggest_name(source)
    if not NAME.fullmatch(name):
        raise ValueError("a project name is up to 40 lower-case letters, digits and dashes")
    data = agents._read(agents.config_path(), None)
    if data is None:
        raise ValueError("no dispatcher config yet; add an agent first")
    projects = data.setdefault("projects", {})
    if name in projects:
        raise ValueError(f"there is already a project called {name}")
    target = home / COPIES / name if copy else source
    if copy and not (source / ".git").exists():
        raise ValueError("only a git repository can be copied; add this folder as it is")
    for other, entry in projects.items():
        if not entry.get("cwd"):
            continue
        taken = Path(entry["cwd"]).expanduser().resolve()
        if _within(target, taken) or _within(taken, target):
            raise ValueError(f"this folder overlaps the folder of project {other}, so their agents would collide")
    note = ""
    if copy:
        if target.exists():
            raise ValueError(f"{target} already exists; choose another project name")
        if _git(run, "-C", str(source), "status", "--porcelain").strip():
            note = "Changes you have not committed are not in the copy."
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            _git(run, "clone", "--quiet", "--no-hardlinks", "--", str(source), str(target))
        except (ValueError, subprocess.TimeoutExpired):
            shutil.rmtree(target, ignore_errors=True)  # only what this call just made
            raise
    # One agent at a time: two writing in the same folder overwrite each other.
    projects[name] = {"cwd": str(target), "max_concurrent": 1}
    agents._write(agents.config_path(), data)
    return {"name": name, "cwd": str(target), "copiedFrom": str(source) if copy else "", "note": note}


def remove(name: str) -> dict:
    """Stop serving a project. Its folder and its board stay."""
    data = agents._read(agents.config_path(), {})
    projects = data.get("projects", {})
    if name not in projects:
        raise ValueError(f"there is no project called {name}")
    if len(projects) == 1:
        raise ValueError("the dispatcher needs at least one project")
    entry = projects.pop(name)
    agents._write(agents.config_path(), data)
    return {"name": name, "cwd": entry.get("cwd", "")}

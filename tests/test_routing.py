import json
from datetime import datetime, timezone

from polypack_mcp.board import routing

NOW = datetime(2026, 12, 3, 21, 6, tzinfo=timezone.utc).timestamp()


def iso(offset):
    return datetime.fromtimestamp(NOW + offset, timezone.utc).isoformat()


def write(directory, name, *limits, **extra):
    record = {"ready": True, "updatedAt": iso(-60),
              "limits": [{"label": l, "percent": p, "resetsAt": "" if r is None else iso(r)} for l, p, r in limits]}
    (directory / f"{name}.json").write_text(json.dumps({**record, **extra}))


def test_window_lengths():
    assert routing.window_seconds("Session (5-hour)") == 18000
    assert routing.window_seconds("5h window") == 18000
    assert routing.window_seconds("Weekly (7-day)") == 7 * 86400
    assert routing.window_seconds("Monthly") == 30 * 86400


def test_pace_prefers_allowance_about_to_lapse(tmp_path):
    write(tmp_path, "claude", ("Session (5-hour)", .26, 12780), ("Weekly (7-day)", .60, 183600))
    write(tmp_path, "codex", ("5h window", .34, 5500), ("Weekly (7-day)", .22, 556000))
    assert [u.name for u in routing.Router(tmp_path).rank(["codex", "claude"], NOW)] == ["claude", "codex"]


def test_full_agents_are_dropped_until_their_window_rolls_over(tmp_path):
    write(tmp_path, "a", ("Weekly (7-day)", .95, 3600))
    assert routing.Router(tmp_path).rank(["a"], NOW) == []
    assert routing.Router(tmp_path).read("a", NOW).resets_at == NOW + 3600
    write(tmp_path, "a", ("Weekly (7-day)", .95, -10))
    assert routing.Router(tmp_path).read("a", NOW).state == "ok"


def test_untrustworthy_records_are_only_a_fallback(tmp_path):
    write(tmp_path, "zero", ("Weekly (7-day)", 0, None))
    write(tmp_path, "old", ("Weekly (7-day)", 0, 99), updatedAt=iso(-7200))
    write(tmp_path, "good", ("Weekly (7-day)", .8, 600000))
    router = routing.Router(tmp_path)
    assert [u.state for u in router.rank(["zero", "old", "missing", "good"], NOW)] == ["ok"] + ["unknown"] * 3
    first = router.rank(["zero", "old"], NOW)[0].name
    router.launched()
    assert router.rank(["zero", "old"], NOW)[0].name != first


def test_the_agent_that_just_failed_goes_last_and_busy_agents_yield(tmp_path):
    write(tmp_path, "a", ("Weekly (7-day)", .10, 300000))
    write(tmp_path, "b", ("Weekly (7-day)", .12, 300000))
    router = routing.Router(tmp_path)
    assert router.rank(["a", "b"], NOW, avoid="a")[0].name == "b"
    assert router.rank(["a", "b"], NOW, busy={"a": 1})[0].name == "b"

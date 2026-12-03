import asyncio

from polypack_mcp.board.core import BLANK_TASK, TASK_PREFIX
from polypack_mcp.board import agents, librarian
from polypack_mcp.board.dispatcher import restrict

from test_dispatcher import CTX, new_task, scenario


def test_one_signed_task_a_day_only_when_something_is_new(tmp_path):
    async def fn(board, d, launcher):
        job = await new_task(board, "a job", approved=False)
        assert (await d.cycle(now=100_000))["launched"] == 1  # only the librarian: the job is unapproved
        task = (await board.list_tasks("claimed"))[0]
        assert task["metadata"]["librarian"] and board.is_approved(task) and job["id"] in task["content"]
        assert "a job" not in task["content"]  # ids only, never memory text
        await board.complete(task["id"], "dispatch:default", "linked nothing")
        assert (await d.cycle(now=100_100))["launched"] == 0  # not due
        assert (await d.cycle(now=200_000))["launched"] == 0  # due, but its own work is not new material
        await new_task(board, "another", approved=False)
        assert (await d.cycle(now=300_000))["launched"] == 1
    scenario(fn, tmp_path, librarian_hours=24)


def test_off_by_default(tmp_path):
    async def fn(board, d, launcher):
        await new_task(board, "a job", approved=False)
        assert (await d.cycle(now=100_000))["launched"] == 0
    scenario(fn, tmp_path)


def test_finds_done_task_without_reply(tmp_path):
    async def fn(board, d, launcher):
        t = await new_task(board, "quiet", approved=False)
        await board._cas(t["id"], lambda m: {**m, "status": "done"})
        _, problems, _ = await librarian.survey(board.caller, set())
        assert f"no_result:{t['id']}" in problems
    scenario(fn, tmp_path)


def test_agents_without_prompts_never_run_it(tmp_path):
    async def fn(board, d, launcher):
        d.config.agents = {"pi": ["pi", "{prompt}"]}
        await new_task(board, "a job", approved=False)
        assert (await d.cycle(now=100_000))["launched"] == 0
    scenario(fn, tmp_path, librarian_hours=24)


def test_claude_loses_destructive_tools_and_codex_can_link():
    argv = restrict(agents.launch_argv("claude"))
    at = argv.index("--disallowedTools")
    assert "mcp__polypack__memory_delete" in argv[at + 1] and argv[at + 2:] == ["--", "{prompt}"]
    assert "memory_link" in agents.BOARD_TOOLS
    assert restrict(agents.launch_argv("codex")) == agents.launch_argv("codex")


class Recall:
    def __init__(self, items, edges=()):
        self.items, self.edges = items, list(edges)

    async def call(self, name, **kw):
        if name == "memory_get":
            return {"content": "text"}
        if name == "memory_recall":
            return {"items": self.items}
        return {"neighbors": [e for e in self.edges if kw["id"] in (e["source"], e["target"])]}


def hit(key, cosine):
    return {"id": key, "scoreComponents": {"semantic": cosine * librarian.SEMANTIC_WEIGHT}}


def test_similar_unlinked_memories_are_paired_once():
    material = {k: "ctx" for k in "abcd"}
    caller = Recall([hit("a", 1.0), hit("b", 0.9), hit("c", 0.5), hit("d", 0.95), hit("gone", 0.99)],
                    [{"source": "a", "target": "d", "type": "RELATES_TO"}])
    pairs = asyncio.run(librarian.similar_pairs(caller, ["a", "b"], material))
    assert sorted("".join(sorted(p[:2])) for p in pairs) == ["ab", "bd"]


def test_without_embeddings_it_says_so():
    caller = Recall([{"id": "b", "scoreComponents": {"lexical": 0.4}}])
    assert asyncio.run(librarian.similar_pairs(caller, ["a"], {"a": "x", "b": "x"})) is None


def test_blank_task_placeholder_is_not_compared():
    class Blank(Recall):
        async def call(self, name, **kw):
            if name == "memory_get" and kw["memory_id"] == "a":
                return {"content": TASK_PREFIX + BLANK_TASK}
            return await super().call(name, **kw)

    caller = Blank([{**hit("c", 0.9), "content": TASK_PREFIX + BLANK_TASK}, hit("d", 0.9)])
    pairs = asyncio.run(librarian.similar_pairs(caller, ["a", "b"], {k: "ctx" for k in "abcd"}))
    assert [p[:2] for p in pairs] == [("b", "d")]

import copy
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from agent import analyst, machine, publish, report, text, ui, writer
from agent.config import Config, ConfigError
from agent.llm import LLMBadOutput, LLMUnavailable
from agent.machine import Machine
from agent.store import Store
from agent.work import progress
from fake_llm import ITEM, FakeLLM

SERVICE = Path(__file__).parent / "service"
STATES = ["prepare", "extract", "detect", "analyse", "render", "spec_checks", "write", "doc_checks", "judge", "assemble", "final_gates", "publish"]


class PowerCut(BaseException):
    """Like kill -9: nothing in the agent may catch it."""


def git(repo, *args):
    env = os.environ | {f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    repo = tmp_path / "origin"
    shutil.copytree(SERVICE, repo)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    return repo


@pytest.fixture
def cfg(tmp_path, origin):
    return Config.load({"TARGET_REPO": str(origin), "LLM_BASE_URL": "http://x", "LLM_MODEL": "fake", "DATA_DIR": str(tmp_path / "data"), "MAX_RETRIES": "2"})


class Bench:
    def __init__(self, cfg):
        self.cfg, self.llm = cfg, FakeLLM()
        self.store = Store(cfg.data_dir / "agent.db", cfg.secrets)

    def new(self, full=False):
        return self.store.create_run(Machine.FIRST, self.cfg.target_repo, self.cfg.target_ref, "fake", {"full": True} if full else None)

    def machine(self, run_id):
        return Machine(self.cfg, self.store, self.llm, run_id, log=lambda m: None)

    def run(self, full=False):
        run_id = self.new(full)
        m = self.machine(run_id)
        return run_id, m.go(), m

    def error(self, run_id):
        return self.store.run(run_id)["error"]


@pytest.fixture
def bench(cfg):
    return Bench(cfg)


def result(m):
    """The published files, without the manifest's run-independent noise."""
    return {str(p.relative_to(m.repo)): p.read_text() for p in sorted(m.repo.rglob("*")) if p.is_file() and ".git/" not in str(p)}


def test_full_run(bench):
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    files = result(m)
    op = json.loads(files["docs/swagger/swagger.json"])["paths"]["/items/{id}"]["get"]
    size = next(p for p in op["parameters"] if p["name"] == "size")
    assert (size["type"], size["default"], size["minimum"], size["maximum"], size["required"] if "required" in size else False) == ("integer", 1, 1, 5, False)
    assert op["x-error-codes"] == {"400": ["bad_id", "bad_size"], "404": ["no_item"]}
    assert "One of: red, blue." in files["internal/shop/shop.go"]
    assert [k.split("#")[1] for k in m.ctx["facts"]["middleware"]] == ["outer", "inner"]
    assert git(m.repo, "diff", "--stat", "origin/main", "--", "go.mod", "Makefile", "README.md") == ""
    assert (m.dir / "result.patch").stat().st_size > 0
    trace = [json.loads(l) for l in (m.dir / "trace.jsonl").read_text().splitlines()]
    assert {"run", "step", "llm_call", "tool_call", "check"} <= {t["type"] for t in trace}
    assert trace[0]["status"] == "done" and trace[0]["totals"]["tokens_in"] > 0


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("state", STATES)
def test_power_cut_resumes_only_the_current_step(bench, state, moment):
    """Cut the power in each state, right before or right after its work, then start a new process."""
    _, _, reference = bench.run(full=True)
    calls_without_crash = len(bench.llm.calls)
    bench.llm.calls.clear()
    run_id = bench.new(full=True)
    broken = bench.machine(run_id)
    work = getattr(broken, "do_" + state)

    def cut():
        if moment == "after":
            work()
        raise PowerCut
    setattr(broken, "do_" + state, cut)
    with pytest.raises(PowerCut):
        broken.go()
    finished_before = [s["id"] for s in bench.store.steps(run_id) if s["status"] == "done"]

    bench.store = Store(bench.cfg.data_dir / "agent.db")  # a new process opens the file again
    m = bench.machine(run_id)
    assert m.go() == "done", bench.error(run_id)
    steps = bench.store.steps(run_id)
    assert [s["state"] for s in steps if s["status"] == "interrupted"] == [state]
    assert [s["id"] for s in steps if s["status"] == "done"][:len(finished_before)] == finished_before
    repeated = 1 if moment == "after" and state in ("analyse", "write", "judge") else 0
    assert len(bench.llm.calls) == calls_without_crash + repeated
    assert result(m) == result(reference)


def test_outage_waits_and_resumes(bench):
    bench.llm.override["first-judge-errors"] = [LLMUnavailable("server is down")]
    run_id, status, _ = bench.run()
    assert status == "waiting" and "server is down" in bench.error(run_id)
    assert bench.machine(run_id).go() == "done"
    assert bench.llm.calls.count("analyst") == 2  # finished work was not repeated


def wrong(**changes):
    spec = copy.deepcopy(ITEM)
    spec["params"][1].update(changes)
    return lambda user, schema: spec if "GET /items/{id}" in user.split("\n")[0] else FakeLLM().correct("analyst", user, schema)


@pytest.mark.parametrize("changes, message", [
    ({"default": "2"}, "default 2 for size is wrong"),
    ({"maximum": 10}, "maximum 10 for size was refused"),
    ({"maximum": 4}, "above the declared maximum 4 but was accepted"),
    ({"maximum": None}, "a maximum exists but none is declared"),
    ({"minimum": 0}, "minimum 0 for size was refused"),
    ({"type": "string", "minimum": None, "maximum": None}, "allowed values or a stricter type"),
    ({"required": True}, "works without it"),
    ({"evidence": "size must be at most 5"}, "is not in the source"),
])
def test_wrong_spec_is_caught_and_corrected(bench, changes, message):
    bench.llm.override["analyst"] = [wrong(**changes)] * 2
    run_id, status, _ = bench.run()
    assert status == "done", bench.error(run_id)
    reasons = [e["data"] for e in bench.store.events(run_id) if e["kind"] == "retry"]
    assert len(reasons) == 1 and message in reasons[0]


def test_judge_dispute_about_a_route_goes_back_to_the_analyst(bench):
    """The judge also reads the route descriptions, not only the long sections."""
    seen = []

    def dispute(user, schema):
        seen.append(user)
        a = FakeLLM().correct("judge-api", user, schema)
        a["verdicts"][0].update(verdict="unsupported", reason="the price is in RON, not bani")
        return a
    bench.llm.doubt = True
    bench.llm.override["judge-api"] = [dispute]
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    assert "Returns every item." in seen[0]
    assert bench.llm.calls.count("analyst") == 3
    assert not any(j["unsupported"] for j in m.ctx["judge"].values())


def test_quotes_must_be_real():
    src = "if qty < 1 || qty > maxQty {\n\treturn errQty\n}"
    source = text.squash(src)
    assert text.real_quote("if qty < 1 || qty > maxQty {", source)
    assert text.real_quote("if qty < 1 ... return errQty", source)
    assert not text.real_quote("handlers.go#product", source)
    assert not text.real_quote("if qty < 0 ... return errQty", source)
    assert not text.real_quote("", source)


def test_missing_is_not_an_error_cause(bench):
    """The service uses a default when size is missing, so the spec may not say that this is an error."""
    spec = copy.deepcopy(ITEM)
    spec["responses"][2]["when"] = "The size is missing or out of range"
    route = {"params": [{"name": "id", "in": "path"}, {"name": "size", "in": "query"}], "responses": [{"status": r["status"], "consts": {"code": r["error_code"]} if r["error_code"] else {}} for r in spec["responses"]]}
    source = (SERVICE / "internal/shop/shop.go").read_text()
    assert [p for p in analyst.check(route, spec, source) if "being missing" in p]
    assert analyst.check(route, ITEM, source) == []


def test_special_cases_come_from_the_running_service(bench):
    _, _, m = bench.run()
    cases = {c["case"]: (c["status"], c["code"]) for c in m.ctx["observed"]["cases"]["GET /items/{id}"]}
    assert cases["`size` is left out"] == (200, None) and cases["`size` is empty"] == (200, None)
    assert cases["`size` is invalid"] == (400, "bad_size") and cases["`size` is one above the maximum"] == (400, "bad_size")
    assert cases["`id` is malformed and `size` is invalid"] == (400, "bad_id")
    assert cases["`id` is unknown and `size` is invalid"] == (400, "bad_size")
    assert "`id` is unknown and `size` is invalid" in (m.repo / "docs/api.md").read_text()


def test_judge_skips_what_it_already_confirmed(bench, origin):
    """After a change, only new text and text about changed code is judged again."""
    _, _, first = bench.run()
    merge(origin, first)
    (origin / "Makefile").write_text((origin / "Makefile").read_text() + "\nvet:\n\tgo vet ./...\n")
    git(origin, "commit", "-qam", "add make vet")
    bench.llm.calls.clear()
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    assert [c for c in bench.llm.calls if "judge" not in c] == ["writer-operations", "summary"]
    assert [c for c in bench.llm.calls if "judge" in c] == ["first-judge-operations"]
    old = {d for ds in first.ctx["confirmed"].values() for d in ds}
    assert old and old <= {d for ds in m.ctx["confirmed"].values() for d in ds}


@pytest.mark.parametrize("text, wrong", [
    ("No explicit health check endpoint is defined in the source code.", True),
    ("The service lacks a health route.", True),
    ("It reads no environment variables.", True),
    ("If no route matches, the router answers with 404.", False),
    ("No item has this ID.", False),
    ("No test covers the log line.", False),
])
def test_claims_that_something_is_missing(text, wrong):
    assert bool(writer.ABSENT.search(text)) == wrong


@pytest.mark.parametrize("leak", [' cites = ["a/b.go#Run", "a/b.go#T.Get"]', " (cites: a/b.go#Run)", " [a/b.go#Run]", ' cites: ["Makefile"]'])
def test_cite_keys_do_not_stay_in_the_text(leak):
    """A run once published paragraphs that ended with cites = [...]."""
    block = {"heading": "", "style": "paragraph", "text": "It starts `Run`." + leak, "cites": ["a/b.go#Run"]}
    assert writer.tidy([block])[0]["text"] == "It starts `Run`."


def test_writer_and_judge_see_what_exists(bench):
    """Both once agreed that there is no health check, because neither was shown the router."""
    _, _, m = bench.run()
    facts = m.ctx["facts"]
    notes = writer.notes_for("operations", m.ctx["observed"], facts)
    assert all(r["id"] in notes for r in facts["routes"]) and "complete list of tests: Test" in notes
    src, must = m.context_for("operations")
    assert any("HandleFunc" in text or "Handle(" in text for text in src.values())
    blocks = [{"heading": "", "style": "paragraph", "text": "No health check endpoint is defined.", "cites": [next(iter(src))]}]
    found = writer.check_blocks("operations", blocks, src, [], facts, {}, m.ctx["observed"]["router"], "")
    assert len(found) == 1 and "does not exist" in found[0][1] and facts["routes"][0]["id"] in found[0][1]


def test_update_explains_what_changed_in_the_docs(bench, origin):
    """First run: no summary. Update: one, in the run and the pull request. A bad answer does not stop the run."""
    first_id, _, first = bench.run()
    assert "summary" not in bench.llm.calls and "summarise" not in [s["state"] for s in bench.store.steps(first_id)]
    assert "What changed" not in report.pr_body(bench.store, first_id, first.ctx, bench.cfg)
    merge(origin, first)
    for change, answers, points in (("vet", [], ["Something changed."]), ("lint", [LLMBadOutput("cut off")] * 3, None)):
        (origin / "Makefile").write_text((origin / "Makefile").read_text() + f"\n{change}:\n\tgo vet ./...\n")
        git(origin, "commit", "-qam", "add make " + change)
        bench.llm.override["summary"] = answers
        run_id, status, m = bench.run()
        assert status == "done", bench.error(run_id)
        assert m.ctx.get("change_summary") == points  # the point with an unknown code name is dropped
        assert ("- Something changed." in report.pr_body(bench.store, run_id, m.ctx, bench.cfg)) == bool(points)
        assert ui.Reader(bench.cfg.data_dir).run(run_id)["change_summary"] == (points or [])
        merge(origin, m)


@pytest.mark.parametrize("moment", ["before", "after"])
def test_power_cut_during_the_summary(bench, origin, moment):
    _, _, first = bench.run()
    merge(origin, first)
    (origin / "Makefile").write_text((origin / "Makefile").read_text() + "\nvet:\n\tgo vet ./...\n")
    git(origin, "commit", "-qam", "add make vet")
    run_id = bench.new()
    broken = bench.machine(run_id)
    work = broken.do_summarise

    def cut():
        if moment == "after":
            work()
        raise PowerCut
    broken.do_summarise = cut
    with pytest.raises(PowerCut):
        broken.go()
    bench.store = Store(bench.cfg.data_dir / "agent.db")
    m = bench.machine(run_id)
    assert m.go() == "done" and m.ctx["change_summary"] == ["Something changed."]
    assert [s["state"] for s in bench.store.steps(run_id) if s["status"] == "interrupted"] == ["summarise"]


def test_run_for_another_target_is_not_continued(bench):
    import dataclasses
    run_id = bench.new()
    bench.cfg = dataclasses.replace(bench.cfg, target_ref="other")
    assert bench.machine(run_id).go() == "failed" and "settings now say" in bench.error(run_id)
    run_id, status, _ = bench.run()
    assert status == "failed" and "has no branch named other" in bench.error(run_id)


def test_a_correction_can_only_touch_the_named_blocks():
    blocks = [{"heading": "", "style": "bullet", "text": t, "cites": ["a.go#F"]} for t in ("One.", "Two.", "Three.")]
    assert writer.named_blocks(["block 2: the number 7 is not in the cited source", 'block 2, "Two.": wrong']) == [2]
    assert writer.named_blocks(["block 2: wrong", "the section never mentions qty"]) == [] == writer.named_blocks([])
    fix = writer.fix_schema(["a.go#F"], 3, [2])["properties"]
    assert fix["replace"]["items"]["properties"]["id"]["enum"] == [2] and fix["replace"]["maxItems"] == 1 and fix["add"]["maxItems"] == 0
    prompt = writer.fix_prompt("errors", {"a.go#F": "func F() {}"}, ["qty"], "", blocks, ["block 2: wrong"], False)
    assert "2. Two." in prompt and "Three." not in prompt and "qty" not in prompt


def test_full_check_only_where_the_quick_check_doubts():
    src = {"a.go#F": "func F() int {\n\treturn limitOfTen\n}"}
    claims = [{"text": t, "block": b, "cites": ["a.go#F"]} for t, b in (("One.", 1), ("Two.", 1), ("Three.", 2), ("Four.", 3))]
    asked = []

    def ask(full, system, prompt, schema):
        asked.append((full, prompt))
        if full:
            return {"verdicts": [{"id": 1, "quote": "return limitOfTen", "reason": "fits", "verdict": "supported"}, {"id": 2, "quote": "return limitOfTen", "reason": "wrong", "verdict": "unsupported"},
                                 {"id": 3, "quote": "return limitOfTen", "reason": "fits", "verdict": "supported"}]}
        assert "2: \treturn limitOfTen" in prompt
        # two is doubted, three is confirmed, four points at a line that proves nothing
        return {"verdicts": [{"id": i, "line": line, "reason": "", "verdict": v} for i, line, v in ((1, 2, "supported"), (2, 2, "unsupported"), (3, 2, "supported"), (4, 3, "supported"))]}
    got = writer.judge(ask, src, claims, "")
    assert [f for f, _ in asked] == [False, True] and "Three." not in asked[1][1]
    assert [(v["id"], v["text"], v["verdict"]) for v in got] == [(1, "One.", "confirmed"), (2, "Two.", "disputed"), (3, "Three.", "confirmed"), (4, "Four.", "confirmed")]


def test_every_sentence_is_judged_alone():
    blocks = [{"text": "It defaults to 1. `qty` is at most 5."}, {"text": "Done."}]
    assert [(c["block"], c["text"]) for c in writer.claims([{**b, "cites": []} for b in blocks])] == [(1, "It defaults to 1."), (1, "`qty` is at most 5."), (2, "Done.")]
    b = {"heading": "", "style": "bullet", "text": "Same text.", "cites": []}
    assert len(writer.apply_fix([b], {"replace": [], "delete": [], "add": [{**b, "text": "Same  text"}]})) == 1


def test_work_lists_name_real_work(bench):
    """Every item the UI lists as always done must really leave an event with that name."""
    run_id, _, _ = bench.run()
    events = bench.store.events(run_id)
    for s in bench.store.steps(run_id):
        for item in progress(s["state"], [e for e in events if e["step_id"] == s["id"]], None, s["status"]):
            assert item["optional"] or item["status"] == "done", (s["state"], item)
    assert bench.store.db.execute("SELECT COUNT(*) FROM activity").fetchone()[0] == 0


def test_spec_that_stays_wrong_stops_the_run(bench):
    bench.llm.override["analyst"] = [wrong(maximum=10)] * 10
    run_id, status, m = bench.run()
    assert status == "failed" and "still fails after 2 retries" in bench.error(run_id)
    assert not (m.dir / "result.patch").exists()


def test_bad_json_is_retried(bench):
    bench.llm.override["analyst"] = [LLMBadOutput("not valid JSON")]
    assert bench.run()[1] == "done"


def test_judge_dispute_goes_back_to_the_writer_then_is_reported(bench):
    def dispute(user, schema):
        a = FakeLLM().correct("judge-errors", user, schema)
        a["verdicts"][0].update(verdict="unsupported", reason="rounds down, not up")
        return a
    bench.llm.doubt = True
    bench.llm.override["judge-errors"] = [dispute] * 3
    run_id, status, m = bench.run()
    assert status == "done"
    assert bench.llm.calls.count("writer-errors") == 3
    assert "rounds down, not up" in (m.ctx["judge"]["errors"]["unsupported"][0]["reason"])


def merge(origin, m):
    git(origin, "pull", "-q", str(m.repo), "HEAD")


def test_second_run_does_nothing_when_nothing_changed(bench, origin):
    _, _, m = bench.run()
    merge(origin, m)
    bench.llm.calls.clear()
    run_id, status, _ = bench.run()
    assert status == "done" and bench.llm.calls == []
    steps = bench.store.steps(run_id)
    assert [s["state"] for s in steps] == ["prepare"] and "no new commits" in steps[0]["summary"]


def test_unmerged_result_is_remembered(bench):
    """The pull request is still open: the next runs must not redo the work, and must not even clone."""
    first, _, _ = bench.run()
    bench.llm.calls.clear()
    for _ in range(2):
        run_id, status, _ = bench.run()
        assert status == "done" and bench.llm.calls == []
        assert f"up to date (run {first})" in bench.store.steps(run_id)[0]["summary"]
        assert {e["name"] for e in bench.store.events(run_id)} == {"git ls-remote"}


def test_new_agent_version_redoes_the_work(bench, monkeypatch):
    bench.run()
    bench.llm.calls.clear()
    monkeypatch.setattr(machine, "VERSIONS", ["newer"])
    assert bench.run()[1] == "done"
    assert bench.store.runs(1)[0]["state"] == "done" and len(bench.store.steps(bench.store.runs(1)[0]["id"])) > 1


def test_publishing_turned_on_later_needs_no_model(bench, monkeypatch):
    """The first run only kept the result. With a token, the next run opens the pull request with the same text."""
    import dataclasses
    _, _, first = bench.run()
    bench.llm.calls.clear()
    bench.cfg = dataclasses.replace(bench.cfg, publish=True, github_token="t")
    pushed = []
    monkeypatch.setattr(publish, "push", lambda trace, cfg, repo, branch, askpass: pushed.append(branch))
    monkeypatch.setattr(publish, "open_pr", lambda *a: "https://example.com/pull/1")
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    assert pushed == ["docagent/" + run_id] and bench.llm.calls == [] and result(m) == result(first)
    _, status, _ = bench.run()
    assert status == "done" and len(pushed) == 1


def test_commit_that_changes_no_code_costs_no_tokens(bench, origin):
    _, _, m = bench.run()
    merge(origin, m)
    (origin / "docs" / "note.txt").write_text("hi")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "note")
    bench.llm.calls.clear()
    assert bench.run()[1] == "done" and bench.llm.calls == []


def test_second_run_updates_only_the_changed_route(bench, origin):
    _, _, m = bench.run()
    merge(origin, m)
    code = origin / "internal/shop/shop.go"
    code.write_text(code.read_text().replace("const maxSize = 5", "const maxSize = 6"))
    git(origin, "commit", "-qam", "raise the limit")
    spec = copy.deepcopy(ITEM)
    spec["params"][1].update(maximum=6, evidence="const maxSize = 6")
    bench.llm.calls.clear()
    bench.llm.override["analyst"] = [spec]
    run_id, status, m2 = bench.run()
    assert status == "done", bench.error(run_id)
    assert bench.llm.calls.count("analyst") == 1
    go = (m2.repo / "internal/shop/shop.go").read_text()
    assert go.count("@Router /items/{id} [get]") == 1 and "maximum(6)" in go and "maximum(5)" not in go


def test_new_branch_builds_on_what_is_documented(bench, origin):
    """A branch with one new commit costs one route, even though main was documented on another branch and not merged."""
    import dataclasses
    bench.run()
    git(origin, "checkout", "-q", "-b", "feature")
    code = origin / "internal/shop/shop.go"
    code.write_text(code.read_text().replace("const maxSize = 5", "const maxSize = 6"))
    git(origin, "commit", "-qam", "raise the limit")
    spec = copy.deepcopy(ITEM)
    spec["params"][1].update(maximum=6, evidence="const maxSize = 6")
    bench.llm.calls.clear()
    bench.llm.override["analyst"] = [spec]
    bench.cfg = dataclasses.replace(bench.cfg, target_ref="feature")
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    assert bench.llm.calls.count("analyst") == 1 and m.ctx["why"] == "new commits"


def test_new_commits_on_the_original_reach_the_fork(bench, origin, tmp_path):
    """The original moves on. The fork, which already has our docs, gets its commits plus updated docs."""
    import dataclasses
    fork = tmp_path / "fork"
    git(tmp_path, "clone", "-q", str(origin), str(fork))
    bench.cfg = dataclasses.replace(bench.cfg, target_repo=str(fork), source_repo=str(origin))
    _, status, m = bench.run()
    assert status == "done"
    merge(fork, m)
    code = origin / "internal/shop/shop.go"
    code.write_text(code.read_text().replace("const maxSize = 5", "const maxSize = 6"))
    git(origin, "commit", "-qam", "raise the limit")
    new = git(origin, "rev-parse", "HEAD")
    spec = copy.deepcopy(ITEM)
    spec["params"][1].update(maximum=6, evidence="const maxSize = 6")
    bench.llm.calls.clear()
    bench.llm.override["analyst"] = [spec]
    run_id, status, m2 = bench.run()
    assert status == "done", bench.error(run_id)
    assert bench.llm.calls.count("analyst") == 1
    assert m2.ctx["commits"] == [f"{new[:7]} raise the limit"] and "+const maxSize = 6" in m2.ctx["diff"]
    assert git(m2.repo, "rev-list", "--parents", "-1", "HEAD").split()[1:] == [git(fork, "rev-parse", "HEAD"), new]
    assert "maximum(6)" in (m2.repo / "internal/shop/shop.go").read_text()
    assert git(origin, "rev-parse", "HEAD") == new and git(origin, "status", "--porcelain") == ""


def test_statement_that_stays_wrong_is_removed_not_published(bench):
    def invent(user, schema):
        a = FakeLLM().correct("writer-errors", user, schema)
        cites = schema["properties"].get("blocks", schema["properties"].get("add"))["items"]["properties"]["cites"]["items"]["enum"]
        a.setdefault("add" if "replace" in a else "blocks", []).append({"heading": "", "style": "bullet", "text": f"The limit is {4000 + len(bench.llm.calls)}.", "cites": [cites[0]]})
        return a
    bench.llm.override["writer-errors"] = [invent] * 3
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    assert "The limit is 40" not in (m.repo / "docs/errors.md").read_text()
    assert len(m.ctx["removed"]) == 3 and "could not be verified" in report.pr_body(bench.store, run_id, m.ctx, bench.cfg)


def test_docs_checks_catch_invented_facts(bench):
    _, _, m = bench.run()
    src, _ = m.context_for("errors")
    key = next(k for k in src if k.endswith("#item"))
    ctx = m.ctx
    check = lambda text: [p for _, p in writer.check_blocks("errors", [{"heading": "", "style": "bullet", "text": text, "cites": [key]}], src, [], ctx["facts"], ctx["files"], ctx["observed"]["router"], m.corpus())]
    assert check("A `size` below 1 returns 400 with `bad_size`.") == []
    assert "number 42" in check("The limit is 42.")[0]
    assert "not in the code" in check("It calls `frobnicate`.")[0]
    assert "does not exist" in check("Use GET /orders instead.")[0]
    assert check("The example GET /items/7 works.") == []
    assert check("See `go.mod` and `shop_test.go`.") == []


def test_secrets_never_reach_the_trace(tmp_path):
    store = Store(tmp_path / "a.db", ["s3cret-token"])
    run_id = store.create_run("prepare", "r", "main", "m")
    step = store.start_step(run_id, "prepare")
    store.event(run_id, step, "tool_call", "x", output="token s3cret-token leaked")
    store.fail_step(step, "bad s3cret-token")
    store.db.close()
    raw = "".join(str(tuple(r)) for t in ("runs", "steps", "events") for r in sqlite3.connect(tmp_path / "a.db").execute(f"SELECT * FROM {t}"))
    assert "s3cret" not in raw and "[secret]" in raw


BASE = {"LLM_BASE_URL": "http://x", "LLM_MODEL": "m", "TARGET_REPO": "me/fork", "PROTECTED_REPOS": "Them/Original", "GITHUB_TOKEN": "t", "PUBLISH": "true"}


def test_the_original_repo_is_always_protected():
    with pytest.raises(ConfigError):
        Config.load(BASE | {"TARGET_REPO": "them/original", "SOURCE_REPO": "x/y"})
    assert "a/b" in Config.load(BASE | {"SOURCE_REPO": "A/b"}).protected_repos


def test_cite_keys_are_removed_from_text():
    prose = "It rounds down (`internal/a.go#T.Price`). Then converts [internal/b.go#Convert][internal/a.go#X]. Uses `a[0]` (twice)."
    assert writer.tidy([{"heading": "[Prices]", "text": prose}])[0] == {"heading": "Prices", "text": "It rounds down. Then converts. Uses `a[0]` (twice)."}
    assert writer.tidy([{"heading": "", "text": "- It logs. (cites: a/b.go#x, a/c.go#y)"}])[0]["text"] == "It logs."


def test_never_publishes_to_a_protected_repo_or_branch():
    with pytest.raises(ConfigError):
        Config.load(BASE | {"TARGET_REPO": "them/original"})
    cfg = Config.load(BASE)
    publish.guard_target(cfg, "docagent/1")
    with pytest.raises(publish.PublishRefused):
        publish.guard_target(cfg, "main")


def test_web_page_data(bench):
    """The page must show the live step, the judge's reasons, the loops and the differences between runs."""
    bench.llm.override["analyst"] = [wrong(maximum=10)] * 2
    a, _, _ = bench.run(full=True)
    b = bench.new(full=True)
    m, seen = bench.machine(b), {}

    def look(user, schema):
        r = ui.Reader(bench.cfg.data_dir)
        run = r.run(b)
        seen.update(activity=run["activity"]["name"], work=r.step(b, run["activity"]["step_id"])["work"])
        return FakeLLM().correct("first-judge-errors", user, schema)
    bench.llm.override["first-judge-errors"] = [look]
    assert m.go() == "done"
    assert seen["activity"] == "first-judge-errors" and [w["status"] for w in seen["work"]] == ["running", "waiting", "waiting"]
    r = ui.Reader(bench.cfg.data_dir)
    assert [x["id"] for x in r.runs()] == [b, a]
    run = r.run(a)
    assert run["activity"] is None and len(run["loops"]) == 1 and "maximum 10" in str(run["loops"][0]["problems"])
    assert max(s["round"] for s in run["steps"] if s["state"] == "analyse") == 2
    judged = r.step(a, next(s["id"] for s in run["steps"] if s["state"] == "judge"))
    verdict = next(e for e in judged["events"] if e["data"].get("verdicts"))["data"]["verdicts"][0]
    assert verdict["verdict"] == "confirmed" and verdict["quote"]
    call = next(e for e in judged["events"] if e["kind"] == "llm_call")
    assert r.transcript(a, call["data"]["transcript"])["user"]
    diff = r.compare(a, b)
    assert all(t["same"] for t in diff["texts"]) and diff["runs"][0]["retries"] == 1 and diff["runs"][1]["retries"] == 0
    for bad in ("../agent.db", "llm/../../agent.db", "llm/x.txt"):
        with pytest.raises(ui.NotFound):
            r.transcript(a, bad)

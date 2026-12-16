import copy
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from agent import analyst, machine, publish, render, report, text, ui, writer
from agent.config import Config, ConfigError
from agent.llm import LLMBadOutput, LLMMisconfigured, LLMUnavailable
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


def test_a_missing_default_is_asked_about_once(bench):
    """The service gives the same answer for size=1 as without size. A stubborn analyst gets its way, and the pull request says so."""
    bench.llm.override["analyst"] = [wrong(default=None)] * 2
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    reasons = [e["data"] for e in bench.store.events(run_id) if e["kind"] == "retry"]
    assert len(reasons) == 1 and "size=1" in reasons[0]
    bench.llm.override["analyst"] = [wrong(default=None)] * 3
    run_id, status, m = bench.run(full=True)
    assert status == "done", bench.error(run_id)
    assert "size has no default, but" in report.pr_body(bench.store, run_id, m.ctx, bench.cfg)


def edit_service(origin, *changes):
    p = origin / "internal/shop/shop.go"
    src = p.read_text()
    for old, new in changes:
        assert old in src
        src = src.replace(old, new, 1)
    p.write_text(src)
    git(origin, "commit", "-qam", "change the service")


def test_a_forgotten_allowed_value_is_caught(bench, origin):
    edit_service(origin, ("const maxSize = 5", 'const maxSize = 5\n\nvar paints = map[string]Color{"red": Red, "blue": Blue}'),
                 ("\tif id != 7 {", '\tif raw := r.URL.Query().Get("paint"); raw != "" {\n\t\tif _, ok := paints[raw]; !ok {\n\t\t\tfail(w, http.StatusBadRequest, "bad_paint")\n\t\t\treturn\n\t\t}\n\t}\n\tif id != 7 {'))

    def analyst_says(values):
        spec = copy.deepcopy(ITEM)
        spec["params"].append({**copy.deepcopy(ITEM["params"][1]), "name": "paint", "type": "string", "default": None, "minimum": None, "maximum": None, "enum": values})
        spec["responses"].append({"status": 400, "error_code": "bad_paint", "when": "The paint is unknown", "evidence": 'fail(w, http.StatusBadRequest, "bad_paint")'})
        return lambda user, schema: spec if "GET /items/{id}" in user.split("\n")[0] else FakeLLM().correct("analyst", user, schema)
    bench.llm.override["analyst"] = [analyst_says(["red"])] * 2 + [analyst_says(["red", "blue"])]
    run_id, status, _ = bench.run()
    assert status == "done", bench.error(run_id)
    reasons = [e["data"] for e in bench.store.events(run_id) if e["kind"] == "retry"]
    assert len(reasons) == 1 and "paint=blue is accepted" in reasons[0]


def test_code_that_could_not_be_read_is_reported(bench, origin):
    edit_service(origin, ('\tmux.HandleFunc("GET /items", list)', '\tmux.HandleFunc("GET /items", list)\n\tmux.HandleFunc("GET /hidden", func(w http.ResponseWriter, _ *http.Request) { w.Write(nil) })'))
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    assert "GET /hidden" in report.pr_body(bench.store, run_id, m.ctx, bench.cfg) and "GET /hidden" in (m.repo / "docs/api.md").read_text()


def test_plain_text_and_empty_answers_reach_the_swagger(bench, origin):
    edit_service(origin, ('\tmux.HandleFunc("GET /items", list)', '\tmux.HandleFunc("GET /items", list)\n\tmux.HandleFunc("GET /ping", ping)'),
                 ("func item(", 'func ping(w http.ResponseWriter, r *http.Request) {\n\tif queryOr(r, "mode", "") == "bad" {\n\t\thttp.Error(w, "bad mode", http.StatusBadRequest)\n\t\treturn\n\t}\n\tw.WriteHeader(http.StatusNoContent)\n}\n\n'
                  'func queryOr(r *http.Request, name, def string) string {\n\tif v := r.URL.Query().Get(name); v != "" {\n\t\treturn v\n\t}\n\treturn def\n}\n\nfunc item('))
    ping = {"summary": "Ping", "description": "Answers without a body.",
            "params": [{"name": "mode", "type": "string", "required": False, "default": None, "enum": [], "minimum": None, "maximum": None, "description": "Mode.", "evidence": 'if queryOr(r, "mode", "") == "bad" {'}],
            "responses": [{"status": 204, "error_code": None, "when": "Normally", "evidence": "w.WriteHeader(http.StatusNoContent)"},
                          {"status": 400, "error_code": None, "when": "The mode is bad", "evidence": 'http.Error(w, "bad mode", http.StatusBadRequest)'}]}
    answer = lambda user, schema: ping if "Route: GET /ping" in user else FakeLLM().correct("analyst", user, schema)
    bench.llm.override["analyst"] = [answer] * 3
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    op = json.loads((m.repo / "docs/swagger/swagger.json").read_text())["paths"]["/ping"]["get"]
    assert [p["name"] for p in op["parameters"]] == ["mode"]
    assert "schema" not in op["responses"]["204"] and op["responses"]["400"]["schema"] == {"type": "string"}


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
    assert all(r["id"] in notes for r in facts["routes"]) and "tests" not in notes
    src, must = m.context_for("operations")
    assert any("HandleFunc" in text or "Handle(" in text for text in src.values())
    blocks = [{"heading": "", "style": "paragraph", "text": "No health check endpoint is defined.", "cites": [next(iter(src))]}]
    found = writer.check_blocks("operations", blocks, src, [], facts, {}, m.ctx["observed"], "")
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


@pytest.mark.parametrize("line", [0, -1, 999])
def test_a_line_that_does_not_exist_is_a_doubt_not_a_crash(line):
    import jsonschema
    quick = {"verdicts": [{"id": 1, "line": line, "reason": "not shown", "verdict": "supported"}]}
    jsonschema.validate(quick, writer.quick_schema(1))
    ask = lambda full, *_: {"verdicts": [{"id": 1, "quote": "return limitOfTen", "reason": "fits", "verdict": "supported"}]} if full else quick
    (got,) = writer.judge(ask, {"a.go#F": "func F() int {\n\treturn limitOfTen\n}"}, [{"text": "One.", "block": 1}], "")
    assert (got["verdict"], got["check"], got["doubt"]) == ("confirmed", "full", "not shown")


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


def test_a_refused_publish_keeps_the_work(bench, monkeypatch):
    import dataclasses
    bench.cfg = dataclasses.replace(bench.cfg, publish=True, github_token="expired")

    def refuse(*a):
        raise publish.PublishRefused("check GITHUB_TOKEN")
    monkeypatch.setattr(publish, "push", refuse)
    assert bench.run()[1] == "failed"
    bench.llm.calls.clear()
    pushed = []
    monkeypatch.setattr(publish, "push", lambda *a: pushed.append(a[3]))
    monkeypatch.setattr(publish, "open_pr", lambda *a: "https://example.com/pull/1")
    run_id, status, _ = bench.run()
    assert status == "done", bench.error(run_id)
    assert bench.llm.calls == [] and pushed == ["docagent/" + run_id]


def test_a_bad_token_stops_the_run_before_the_model(bench, monkeypatch):
    import dataclasses
    bench.cfg = dataclasses.replace(bench.cfg, publish=True, github_token="expired")

    def refuse(cfg):
        raise publish.PublishRefused("GitHub HTTP 401")
    monkeypatch.setattr(publish, "check_access", refuse)
    run_id, status, _ = bench.run()
    assert status == "failed" and "401" in bench.error(run_id) and bench.llm.calls == []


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
    check = lambda text: [p for _, p in writer.check_blocks("errors", [{"heading": "", "style": "bullet", "text": text, "cites": [key]}], src, [], ctx["facts"], ctx["files"], ctx["observed"], m.corpus())]
    assert check("A `size` below 1 returns 400 with `bad_size`.") == []
    assert "number 42" in check("The limit is 42.")[0]
    assert "not in the code" in check("It calls `frobnicate`.")[0]
    assert "does not exist" in check("Use GET /orders instead.")[0]
    assert check("The example GET /items/7 works.") == []
    assert check("See `go.mod` and `shop.go`.") == []
    assert "listed automatically" in check("The tests pin the limit.")[0]
    assert "HEAD /items returned 200" in check("Any method other than GET returns 405.")[0]
    assert "HEAD" in check("Any other path or method is answered by the router.")[0]
    assert check("Any method other than GET and HEAD returns 405.") == []
    assert check("Any other path returns 404.") == []


@pytest.mark.parametrize("text, claim", [
    ("The tests pin both rounding rules.", True),
    ("`TestConvert` needs new values when a rate changes.", True),
    ("The order of the checks is covered by a test.", True),
    ("The panic answer is untested.", True),
    ("`make check` runs the tests, which protect the order of the checks.", True),
    ("`make check` runs `go vet ./...` and then the tests.", False),
    ("Run `go test ./...` to run all tests.", False),
    ("Covers make run, make test.", False),
    ("The tests make sure that prices round down.", True),
    ("The latest price is returned.", False),
])
def test_claims_about_the_tests(text, claim):
    """Four of five mistakes in one run were guesses about what the tests cover."""
    assert bool(writer.test_claim(text)) == claim


def test_the_docs_list_the_real_test_cases(bench):
    _, _, m = bench.run()
    text = (m.repo / "docs/changing-safely.md").read_text()
    assert '- Uses `httptest.NewRequest("GET", "/items/8", nil)`' in text and "- Fails if `rec.Code != 404`" in text
    assert "do not appear in any test file: `bad_id`, `bad_size`, `no_item`." in text
    assert not any("_test.go" in k for k in m.context_for("changing-safely")[0])


def test_a_folder_name_is_not_a_tested_error_code(tmp_path):
    (tmp_path / "a_test.go").write_text('import "shop/internal/shop"\nvar want = "bad_id"\n')
    facts = {"routes": [{"responses": [{"consts": {"code": c}} for c in ("internal", "bad_id")]}], "global_responses": []}
    assert writer.codes_without_test(tmp_path, facts) == ["internal"]


def test_test_cases_survive_markdown():
    facts = {"tests": [{"name": "TestA", "file": "a_test.go", "line": 3, "checks": [{"name": "one", "columns": ["in", "want"], "rows": [['"a|b"', "`x`"]], "fails_if": ["a || b"]}]}]}
    text = render.tests_md(facts, [])
    assert '| `"a\\|b"` | `` `x` `` |' in text and "- Fails if `a || b`" in text and 'Case "one":' in text
    assert "There are no Go tests." in render.tests_md({"tests": []}, [])


def test_head_is_tried_on_the_running_service(bench):
    _, _, m = bench.run()
    assert [(h["request"], h["status"]) for h in m.ctx["observed"]["head"]] == [("HEAD /items", 200), ("HEAD /items/7", 200)]
    assert "HEAD /items/7 -> 200" in writer.notes_for("errors", m.ctx["observed"], m.ctx["facts"])
    assert "`HEAD /items` returned 200" in (m.repo / "docs/api.md").read_text()


STOCK = """// Package stock asks the warehouse service.
package stock

import (
	"net/http"
	"time"
)

const wait = 300 * time.Millisecond

type Client struct{ Base string }

// Left says whether the warehouse still has the item.
func (c Client) Left() bool {
	res, err := (&http.Client{Timeout: wait}).Get(c.Base + "/left")
	if err != nil {
		return true
	}
	res.Body.Close()
	return res.StatusCode == http.StatusOK
}
"""


def add_outside_service(origin):
    """The handler calls another service through an interface. The API stays exactly the same."""
    (origin / "internal/stock").mkdir()
    (origin / "internal/stock/stock.go").write_text(STOCK)
    shop = origin / "internal/shop/shop.go"
    text = shop.read_text().replace("func Router() http.Handler {", "type Warehouse interface{ Left() bool }\n\nvar warehouse Warehouse\n\nfunc Router(w Warehouse) http.Handler {\n\twarehouse = w")
    shop.write_text(text.replace("\tif id != 7 {", "\tif id != 7 || !warehouse.Left() {"))
    main = origin / "cmd/api/main.go"
    main.write_text(main.read_text().replace("shop.Router()", "shop.Router(stock.Client{Base: warehouseURL})").replace('"shop/internal/shop"\n', '"shop/internal/shop"\n\t"shop/internal/stock"\n')
                    .replace("func main() {", 'const warehouseURL = "http://127.0.0.1:1"\n\nfunc main() {'))
    test = origin / "internal/shop/shop_test.go"
    test.write_text(test.read_text().replace("Router().", "Router(full{}).") + "\ntype full struct{}\n\nfunc (full) Left() bool { return true }\n")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "ask the warehouse")


def test_outside_service_reaches_the_docs_though_the_api_is_the_same(bench, origin):
    _, _, m = bench.run()
    assert "The code calls no other system" in (m.repo / "docs/architecture.md").read_text()
    merge(origin, m)
    before = m.ctx["facts"]
    add_outside_service(origin)
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    facts, api = m.ctx["facts"], lambda f: [(r["id"], [p["name"] for p in r["params"]], [(x["status"], x.get("consts")) for x in r["responses"]]) for r in f["routes"]]
    assert api(facts) == api(before)
    assert facts["external"] == [{"kind": "HTTP", "target": "net/http.Client.Get", "symbol": "internal/stock/stock.go#Client.Left"}]
    assert "internal/stock/stock.go#Client.Left" in next(r for r in facts["routes"] if r["id"] == "GET /items/{id}")["slice"]
    text = (m.repo / "docs/architecture.md").read_text()
    assert '-. "HTTP" .-> o0(["Client.Left"])' in text and "`Client.Left` | HTTP | `net/http.Client.Get` |" in text
    assert "Client.Left" in m.context_for("architecture")[1] and "Client.Left (HTTP, in internal/stock/stock.go)" in writer.complete_lists(facts)


@pytest.mark.parametrize("file, old, new", [("internal/stock/stock.go", "300 *", "900 *"), ("cmd/api/main.go", "127.0.0.1:1", "127.0.0.1:2")])
def test_new_address_or_timeout_updates_the_architecture(bench, origin, file, old, new):
    add_outside_service(origin)
    _, _, m = bench.run()
    merge(origin, m)
    (origin / file).write_text((origin / file).read_text().replace(old, new))
    git(origin, "commit", "-qam", "tune")
    bench.llm.calls.clear()
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    assert "writer-architecture" in bench.llm.calls


def test_a_constant_used_only_in_a_table_updates_the_route(bench, origin):
    code = origin / "internal/shop/shop.go"
    code.write_text(code.read_text().replace("const maxSize = 5", "const maxSize = 5\n\nconst known = 7\n\nvar stock = map[int]bool{known: true}").replace("if id != 7 {", "if !stock[id] {"))
    git(origin, "commit", "-qam", "use a table")
    _, _, m = bench.run()
    assert {"internal/shop/shop.go#stock", "internal/shop/shop.go#known"} <= set(next(r for r in m.ctx["facts"]["routes"] if r["id"] == "GET /items/{id}")["slice"])


def test_code_that_no_page_reads_is_reported(bench, origin):
    _, _, m = bench.run()
    assert m.ctx["unread"] == ["internal/shop/shop.go#Blue"]  # declared, never used
    merge(origin, m)
    (origin / "internal/shop/extra.go").write_text("package shop\n\nconst forgotten = 1\n")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "extra")
    run_id, status, m = bench.run()
    assert status == "done", bench.error(run_id)
    assert m.ctx["unread"] == ["internal/shop/extra.go#forgotten", "internal/shop/shop.go#Blue"]
    assert "No page was written from `forgotten`" in report.pr_body(bench.store, run_id, m.ctx, bench.cfg)


def test_secrets_never_reach_the_trace(tmp_path):
    store = Store(tmp_path / "a.db", ["s3cret-token"])
    run_id = store.create_run("prepare", "r", "main", "m")
    step = store.start_step(run_id, "prepare")
    store.event(run_id, step, "tool_call", "x", output="token s3cret-token leaked")
    store.fail_step(step, "bad s3cret-token")
    store.db.close()
    raw = "".join(str(tuple(r)) for t in ("runs", "steps", "events") for r in sqlite3.connect(tmp_path / "a.db").execute(f"SELECT * FROM {t}"))
    assert "s3cret" not in raw and "[secret]" in raw


LOCAL = {"TARGET_REPO": "me/fork", "LOCAL_BASE_URL": "http://local/v1", "LOCAL_MODEL": "small", "LOCAL_REASONING_EFFORT": "none"}
CLOUD = {"OPENAI_API_KEY": "openai-key", "OPENAI_MODEL": "gpt", "ANTHROPIC_API_KEY": "claude-key", "ANTHROPIC_MODEL": "claude"}


def where(env):
    return {r: (m.provider, m.name) for r, m in Config.load(env).models.items()}


def test_one_word_switches_every_role():
    assert set(where(LOCAL | CLOUD).values()) == {("local", "small")}  # filled in keys alone never send anything to a cloud
    assert set(where(LOCAL | CLOUD | {"LLM": "openai"}).values()) == {("openai", "gpt")}
    assert set(where(LOCAL | CLOUD | {"LLM": "anthropic"}).values()) == {("anthropic", "claude")}


def test_every_role_can_have_its_own_model():
    env = LOCAL | CLOUD | {"JUDGE_LLM": "anthropic", "WRITER_MODEL": "medium", "OTHER_BASE_URL": "http://other/v1", "OTHER_MODEL": "third"}
    assert where(env) == {"analyst": ("local", "small"), "writer": ("local", "medium"), "judge": ("anthropic", "claude")}
    assert where(env | {"ANALYST_LLM": "other", "WRITER_LLM": "openai", "WRITER_MODEL": ""}) == {"analyst": ("other", "third"), "writer": ("openai", "gpt"), "judge": ("anthropic", "claude")}
    cfg = Config.load(env | {"JUDGE_REASONING_EFFORT": "low"})
    assert (cfg.writer.effort, cfg.judge.effort) == ("none", "low")
    assert cfg.models_text == "analyst: small, writer: medium, judge: claude" and Config.load(LOCAL).models_text == "small"


def test_a_key_only_goes_to_its_own_server():
    env = LOCAL | CLOUD | {"JUDGE_LLM": "openai", "LOCAL_API_KEY": "local-key"}
    cfg = Config.load(env)
    assert (cfg.writer.api_key, cfg.judge.api_key) == ("local-key", "openai-key")
    assert {"local-key", "openai-key", "claude-key"} <= set(cfg.secrets)
    assert Config.load(env | {"WRITER_BASE_URL": "http://elsewhere/v1"}).writer.api_key == ""
    with pytest.raises(ConfigError, match="API_KEY"):
        Config.load(env | {"JUDGE_BASE_URL": "http://elsewhere/v1"})


@pytest.mark.parametrize("env, says", [
    ({"LLM": "openai"}, "OPENAI_MODEL, OPENAI_API_KEY"),
    ({**CLOUD, "JUDGE_LLM": "anthropic", "ANTHROPIC_API_KEY": ""}, "ANTHROPIC_API_KEY. The judge"),
    ({"JUDGE_LLM": "gpt 9"}, "JUDGE_LLM"),
    ({"LOCAL_MODEL": ""}, "LOCAL_MODEL"),
])
def test_incomplete_model_settings_name_what_is_missing(env, says):
    with pytest.raises(ConfigError, match=says):
        Config.load(LOCAL | env)


def test_the_older_setting_names_still_work():
    old = {"TARGET_REPO": "me/fork", "LLM_BASE_URL": "http://x", "LLM_MODEL": "m", "LLM_CONTEXT_TOKENS": "16384", "LLM_TEMPERATURE": "0.2", "JUDGE_REASONING_EFFORT": "low"}
    cfg = Config.load(old)
    assert cfg.models_text == "m" and cfg.writer.context_tokens == 16384 and cfg.judge.effort == "low" and cfg.judge.temperature == 0.2
    with pytest.raises(ConfigError):  # they mean the local server, so a cloud must not fall back to them
        Config.load(old | {"LLM": "openai"})


@pytest.fixture
def servers():
    """Real HTTP servers with the API of OpenAI and of Anthropic. reply(path, body) returns (status, answer)."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    running = []

    def start(reply):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, answer = reply(body, self.headers)
                if status == 200 and "system" in body:  # Anthropic, as a stream
                    kind, use = "text/event-stream", {"input_tokens": 600_000, "cache_read_input_tokens": 400_000, "output_tokens": 0, "output_tokens_details": {"thinking_tokens": 0}}
                    message = {"id": "m", "type": "message", "role": "assistant", "model": body["model"], "content": [], "stop_reason": None, "stop_sequence": None, "usage": use}
                    events = [{"type": "message_start", "message": message}, {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                              {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": answer["text"]}}, {"type": "content_block_stop", "index": 0},
                              {"type": "message_delta", "delta": {"stop_reason": answer.get("stop", "end_turn"), "stop_sequence": None}, "usage": use}, {"type": "message_stop"}]
                    data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
                else:
                    if status == 200:
                        answer = {"model": body["model"], "choices": [{"message": {"content": answer["text"]}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0}}
                    kind, data = "application/json", json.dumps(answer)
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.end_headers()
                self.wfile.write(data.encode())
        s = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        running.append(s)
        return f"http://127.0.0.1:{s.server_port}"
    yield start
    for s in running:
        s.shutdown()


YES = {"type": "object", "properties": {"ok": {"type": "boolean"}, "n": {"type": "integer", "minimum": 1}, "code": {"enum": ["a", None]}}, "required": ["ok", "n", "code"], "additionalProperties": False}
GOOD = {"text": '{"ok": true, "n": 1, "code": null}'}


def test_each_role_calls_its_own_provider(servers):
    from agent.llm import LLM
    seen = {"local": [], "openai": [], "anthropic": []}

    def reply(name, refuse):
        def answer(body, headers):
            error = refuse(body)
            seen[name].append((body, headers, error))
            return (400, {"type": "error", "error": {"type": "invalid_request_error", "message": error}}) if error else (200, GOOD)
        return answer
    # Like the real ones: this GPT cannot stop thinking, and this Claude knows only its own way to do it.
    openai = servers(reply("openai", lambda b: "Reasoning is mandatory for this endpoint and cannot be disabled." if b.get("reasoning_effort") == "none" else ""))
    claude = servers(reply("anthropic", lambda b: "thinking.type: disabled is not supported" if b.get("thinking") == {"type": "disabled"} else ""))
    cfg = Config.load(LOCAL | CLOUD | {
        "LOCAL_BASE_URL": servers(reply("local", lambda b: "")) + "/v1", "OPENAI_BASE_URL": openai + "/v1", "ANTHROPIC_BASE_URL": claude, "WRITER_LLM": "openai", "JUDGE_LLM": "anthropic",
        "OPENAI_PRICE_INPUT": "2", "ANTHROPIC_PRICE_INPUT": "4", "OPENAI_REASONING_EFFORT": "none", "ANTHROPIC_REASONING_EFFORT": "none"})
    llm = LLM(cfg)
    got = {role: [llm.ask("rules", "question", YES, "x", role, 300) for _ in range(2)][1] for role in cfg.models}
    assert all(a == {"ok": True, "n": 1, "code": None} for a, _ in got.values())
    assert {r: (u["provider"], u["cost"], u["tokens_in"]) for r, (_, u) in got.items()} == {"analyst": ("local", 0, 1_000_000), "writer": ("openai", 2, 1_000_000), "judge": ("anthropic", 4, 1_000_000)}
    assert {k: len(v) for k, v in seen.items()} == {"local": 2, "openai": 3, "anthropic": 3}  # refused once, then remembered

    body, headers, _ = seen["local"][-1]
    assert (headers.get("Authorization"), body["max_tokens"], body["temperature"], body["reasoning_effort"]) == (None, 300, 0.1, "none")
    assert body["response_format"]["json_schema"]["schema"] == YES
    body, headers, _ = seen["openai"][-1]
    assert (headers["Authorization"], body["reasoning_effort"], body["max_completion_tokens"]) == ("Bearer openai-key", "low", 12000)  # it thinks, so the short limit must not apply
    assert "temperature" not in body and "max_tokens" not in body
    assert body["response_format"]["json_schema"]["schema"]["properties"]["code"]["type"] == ["null", "string"]
    body, headers, _ = seen["anthropic"][-1]
    assert (headers["Authorization"], body["thinking"], body["max_tokens"], body["system"]) == ("Bearer claude-key", {"type": "between_tools"}, 300, "rules")
    assert "minimum" not in body["output_config"]["format"]["schema"]["properties"]["n"] and "temperature" not in body


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("status, text, kind", [
    (401, "invalid key", LLMMisconfigured), (404, "model not found", LLMMisconfigured), (400, "bad payload", LLMMisconfigured), (400, "your credit balance is too low", LLMMisconfigured),
    (429, "insufficient_quota", LLMMisconfigured), (429, "slow down", LLMUnavailable), (503, "overloaded", LLMUnavailable)])
def test_the_run_waits_only_when_waiting_helps(servers, monkeypatch, provider, status, text, kind):
    from agent.llm import LLM
    monkeypatch.setattr("anthropic._base_client.BaseClient._calculate_retry_timeout", lambda *a, **k: 0)
    url = servers(lambda body, headers: (status, {"type": "error", "error": {"type": "x", "message": text}}))
    cfg = Config.load(LOCAL | CLOUD | {"LLM": provider, provider.upper() + "_BASE_URL": url})
    with pytest.raises(kind) as e:
        LLM(cfg).ask("s", "u", YES, "x", "judge")
    assert text in str(e.value) and "key" not in str(e.value).replace("invalid key", "")


@pytest.mark.parametrize("stop, says", [("refusal", "refused"), ("max_tokens", "cut off")])
def test_an_unusable_claude_answer_is_tried_again(servers, stop, says):
    from agent.llm import LLM
    cfg = Config.load(LOCAL | CLOUD | {"LLM": "anthropic", "ANTHROPIC_BASE_URL": servers(lambda body, headers: (200, {"text": "{", "stop": stop}))})
    with pytest.raises(LLMBadOutput, match=says) as e:
        LLM(cfg).ask("s", "u", YES, "x")
    assert e.value.usage["provider"] == "anthropic"


def test_calls_use_the_right_role(bench):
    bench.llm.doubt = True
    assert bench.run()[1] == "done"
    for name, role in bench.llm.roles:
        assert role == ("judge" if "judge" in name else "analyst" if name == "analyst" else "writer"), name


def test_the_service_under_test_sees_no_keys(monkeypatch):
    from agent.workspace import sh
    for k in ("GITHUB_TOKEN", "LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "JUDGE_API_KEY"):
        monkeypatch.setenv(k, "s3cret")
    assert "s3cret" not in sh(lambda *a, **k: None, ["env"])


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

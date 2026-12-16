"""The state machine. Each state is one function that returns the next state.

    prepare > extract > detect > analyse* > render > spec_checks > write* > doc_checks > judge* > assemble > final_gates > publish > done
                                    ^__________________|             ^___________|___________|
                                    ^________________________________________________________|

* runs once per route or section, and each of those is saved on its own.
The judge reads the sections and the route descriptions, and sends each back to the step that wrote it.
States rebuild their files from the saved context, so running one twice is safe.
"""
import hashlib
import json
import time
import traceback
from pathlib import Path

from . import analyst, annotate, probe, publish, render, report, summary, writer
from .llm import LLMBadOutput, LLMMisconfigured, LLMUnavailable
from .workspace import ToolError, copy_tree, insert_generated, sh, strip_generated

MANIFEST = "docs/docagent.json"
GO_ENV = {"GOFLAGS": "-buildvcs=false"}
VERSIONS = [analyst.VERSION, writer.VERSION, "render-7"]


class StopRun(Exception):
    """The run cannot produce a correct result. It ends as failed and nothing is published."""


class Outage(Exception):
    """Something outside the agent is down. The run waits and resumes at this step."""


def digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


class Machine:
    FIRST = "prepare"

    def __init__(self, cfg, store, llm, run_id, log=print):
        self.cfg, self.store, self.llm, self.run_id, self.log = cfg, store, llm, run_id, log
        self.dir = cfg.data_dir / "runs" / run_id
        self.repo, self.pristine, self.bin = self.dir / "repo", self.dir / "pristine", self.dir / "service"
        self.step_id = None

    # --- engine ---
    def go(self) -> str:
        """Runs until the end, a failure or an outage. Returns the run's status."""
        self.dir.mkdir(parents=True, exist_ok=True)
        if n := self.store.recover(self.run_id):
            self.log(f"resuming run {self.run_id} at step '{self.store.run(self.run_id)['state']}' ({n} interrupted step)")
        while True:
            row = self.store.run(self.run_id)
            if row["status"] in ("done", "failed"):
                return row["status"]
            state, self.ctx = row["state"], json.loads(row["ctx"])
            if (row["target"], row["ref"]) != (self.cfg.target_repo, self.cfg.target_ref):
                error = f"this run is for {row['target']}@{row['ref']}, but the settings now say {self.cfg.target_repo}@{self.cfg.target_ref}"
                self.store.set_status(self.run_id, "failed", error)
                self.log("    failed: " + error)
                return "failed"
            item = self.item(state)
            self.step_id = self.store.start_step(self.run_id, state, item)
            self.log(f"[{state}{' ' + item if item else ''}]")
            try:
                nxt, summary = getattr(self, "do_" + state)()
            except (LLMUnavailable, LLMMisconfigured, Outage, publish.PublishOutage) as e:
                return self.halt("waiting", e)
            except (StopRun, publish.PublishRefused) as e:
                return self.halt("failed", e)
            except Exception as e:  # a bug or full disk: keep the run resumable, but not forever
                self.store.event(self.run_id, self.step_id, "error", type(e).__name__, ok=False, traceback=traceback.format_exc()[-4000:])
                self.store.fail_step(self.step_id, f"{type(e).__name__}: {e}")
                again = self.store.failures_in_a_row(self.run_id) < 3
                return self.halt("waiting" if again else "failed", e, recorded=True)
            self.store.finish_step(self.run_id, self.step_id, nxt, self.ctx, summary, final="done" if nxt == "done" else None)
            self.log(f"    {summary}")
            report.export(self.store, self.run_id, self.dir)

    def halt(self, status, e, recorded=False):
        if not recorded:
            self.store.event(self.run_id, self.step_id, "error", type(e).__name__, ok=False, message=str(e)[:3000])
            self.store.fail_step(self.step_id, str(e))
        self.store.set_status(self.run_id, status, f"{type(e).__name__}: {e}"[:3000])
        self.log(f"    {status}: {e}")
        report.export(self.store, self.run_id, self.dir)
        return status

    def item(self, state):
        todo = {"analyse": "todo_routes", "write": "todo_sections", "judge": "to_judge"}.get(state)
        return self.ctx[todo][0] if todo and self.ctx.get(todo) else ""

    def trace(self, kind, name, **kw):
        if kind == "begin":
            return self.store.begin(self.run_id, self.step_id, name, kw.get("command", ""))
        self.store.idle(self.run_id)
        self.store.event(self.run_id, self.step_id, kind, name, **kw)

    def ask(self, role, name, system, user, schema, limit=0):
        """One model call, repeated if the answer is not usable JSON."""
        model = self.cfg.models[role]
        if (key := f"{model.provider} {model.name}") not in self.ctx.setdefault("models_checked", []):
            self.llm.check_model(role)
            self.ctx["models_checked"].append(key)
        for attempt in range(self.cfg.max_retries + 1):
            self.trace("begin", name, command=f"waiting for {model.name}, try {attempt + 1}")
            try:
                answer, usage = self.llm.ask(system, user, schema, name, role, limit)
                error = None
            except LLMBadOutput as e:
                answer, usage, error = getattr(e, "text", ""), dict(e.usage), str(e)
            path = self.dir / "llm" / f"{self.step_id:04d}-{name}-{attempt + 1}.json"
            path.parent.mkdir(exist_ok=True)
            path.write_text(self.store.redact(json.dumps({"system": system, "user": user, "answer": answer, "error": error, "usage": usage}, indent=2, ensure_ascii=False)))
            self.trace("llm_call", name, ok=error is None, attempt=attempt + 1, error=error, transcript=str(path.relative_to(self.dir)), **usage)
            if error is None:
                return answer
            self.trace("retry", name, reason=error)
        raise StopRun(f"the model gave no usable answer for {name} in {self.cfg.max_retries + 1} tries: {error}")

    def retry_or_stop(self, key, problems, what):
        """Counts one more round for key. Stops the run when the rounds are used up."""
        n = self.ctx["attempts"][key] = self.ctx["attempts"].get(key, 0) + 1
        if n > self.cfg.max_retries:
            raise StopRun(f"{what} still fails after {self.cfg.max_retries} retries:\n" + "\n".join(f"- {p}" for p in problems))
        self.trace("retry", key, round=n, problems=problems)

    def go_gates(self, where):
        out = []
        for args in (["go", "build", "./..."], ["go", "vet", "./..."], ["go", "test", "./..."]):
            sh(self.trace, args, where, env=GO_ENV)
            out.append(" ".join(args[:2]))
        return out

    # --- states ---
    def remote_head(self, url, ref) -> str:
        try:
            out = sh(self.trace, ["git", "ls-remote", url, f"refs/heads/{ref}"], name="git ls-remote", env={"GIT_TERMINAL_PROMPT": "0"}, timeout=60)
        except ToolError as e:
            raise Outage(f"cannot read {url}: {e}") from e
        if not out.split():
            raise StopRun(f"{url} has no branch named {ref}")
        return out.split()[0]

    def seen_before(self) -> str:
        """Ask only for the latest commits, before cloning. Returns the run that already covers them, if any."""
        if self.ctx.get("full"):
            return ""
        target = self.remote_head(self.cfg.clone_url, self.cfg.target_ref)
        source = self.remote_head(self.cfg.url(self.cfg.source_repo), self.cfg.source_ref) if self.cfg.watches_original else target
        for run in self.store.last_done(self.cfg.target_repo, self.store.run(self.run_id)["created"], self.cfg.target_ref):
            old = json.loads(run["ctx"])
            if target and (old.get("base_sha"), old.get("source_sha"), old.get("versions")) == (target, source, VERSIONS):
                if run["status"] == "failed" or self.can_publish() and not old.get("published"):
                    return ""
                self.ctx.update({k: old.get(k) for k in ("base_sha", "source_sha", "versions", "published", "pr_url")}, documented_by=old.get("documented_by") or run["id"], why="checked, nothing new")
                return self.ctx["documented_by"]
        return ""

    def can_publish(self) -> bool:
        return bool(self.cfg.publish and self.cfg.github_token)

    def do_prepare(self):
        if run := self.seen_before():
            return "done", f"no new commits since {self.ctx['source_sha'][:7]}, the docs are up to date (run {run})"
        if self.can_publish():  # a bad token should cost a second, not a whole run
            publish.check_access(self.cfg)
        sh(self.trace, ["rm", "-rf", str(self.repo)])
        try:
            sh(self.trace, ["git", "clone", "-q", "--branch", self.cfg.target_ref, self.cfg.clone_url, str(self.repo)], name="git clone", env={"GIT_TERMINAL_PROMPT": "0"})
        except ToolError as e:
            raise Outage(f"cannot clone {self.cfg.target_repo}: {e}") from e
        head = lambda ref: sh(self.trace, ["git", "rev-parse", ref], self.repo).strip()
        sha = source = head("HEAD")
        if self.cfg.watches_original:
            try:
                sh(self.trace, ["git", "fetch", "-q", self.cfg.url(self.cfg.source_repo), self.cfg.source_ref], self.repo, name="git fetch original", env={"GIT_TERMINAL_PROMPT": "0"})
            except ToolError as e:
                raise Outage(f"cannot read {self.cfg.source_repo}: {e}") from e
            source = head("FETCH_HEAD")
        previous, where = self.previous_result(source)
        self.ctx = {"base_sha": sha, "source_sha": source, "previous": previous, "attempts": {}, "feedback": {}, "judge": {}, "commits": [], "diff": "", "versions": VERSIONS, "publish_old": False, "published": False,
                    "why": "forced with --fresh" if self.ctx.get("full") else "first run" if not previous else "new commits"}
        if previous:
            self.reuse_unpublished(where)
            if self.nothing_new(previous, sha, source):
                self.ctx["published"] = where == MANIFEST or bool(self.ctx.get("pr_url"))
                self.ctx["why"] = "checked, nothing new"
                return "done", f"no new commits since {source[:7]}, the docs are up to date ({where})"
            if not self.ctx["publish_old"] and previous["versions"] != VERSIONS:
                self.ctx["why"] = "the agent itself changed"
            self.ctx["pr_url"] = None  # that pull request was about the last result
            self.describe_commits(previous, source)
        merged = self.merge_original(source)
        try:
            gates = self.go_gates(self.repo)
        except ToolError as e:
            raise StopRun(f"the service is already broken before any change: {e}") from e
        news = f"{len(self.ctx['commits'])} new commits since {previous['source_sha'][:7]}; " if previous else "first run; "
        return "extract", f"{self.cfg.target_repo} at {sha[:7]}; {news}{merged}baseline passes: {', '.join(gates)}"

    def previous_result(self, source):
        """The last result: from the repo if its pull request was merged, else from our own records.

        A record from another branch counts too, if this branch builds on the commit it describes."""
        if self.ctx.get("full"):
            return {}, ""
        manifest = self.repo / MANIFEST
        if manifest.exists():
            return json.loads(manifest.read_text()), MANIFEST
        for run in self.store.last_done(self.cfg.target_repo, self.store.run(self.run_id)["created"]):
            saved = self.cfg.data_dir / "runs" / run["id"] / "docagent.json"
            if saved.exists() and self.builds_on(json.loads(saved.read_text())["source_sha"], source):
                return json.loads(saved.read_text()), f"run {run['id']}"
        return {}, ""

    def reuse_unpublished(self, where):
        """Publishing was off or refused for the last result: publish it now, without asking the model again."""
        if where == MANIFEST:
            return
        run = self.store.run(where.removeprefix("run "))
        old = json.loads(run["ctx"])
        if run["ref"] != self.cfg.target_ref:
            return
        self.ctx["pr_url"] = old.get("pr_url")
        if run["status"] == "failed" or self.can_publish() and not old.get("published"):
            self.ctx.update(publish_old=True, why="publish the last result", judge=old.get("judge", {}), removed=old.get("removed", []), change_summary=old.get("change_summary", []))

    def nothing_new(self, previous, sha, source) -> bool:
        """Are there commits we have not documented?"""
        if self.ctx["publish_old"]:
            return False
        if previous["versions"] != VERSIONS or previous["source_sha"] != source and self.cfg.watches_original:
            return False
        if previous["base_sha"] == sha:
            return True
        last = sh(self.trace, ["git", "log", "-1", "--format=%H", "--", MANIFEST], self.repo).strip()
        return bool(last) and not sh(self.trace, ["git", "log", "--format=%h", f"{last}..HEAD", "--", ".", ":!docs"], self.repo).strip()

    def describe_commits(self, previous, source):
        """Names the new commits and their diff. They explain an update; hashes decide what to redo."""
        old = previous["source_sha"]
        if not self.builds_on(old, source):
            return
        self.ctx["commits"] = sh(self.trace, ["git", "log", "--no-merges", "--format=%h %s", f"{old}..{source}", "--", ".", ":!docs"], self.repo).splitlines()
        ours = {l.strip() for g in previous["generated"] for l in g.get("lines", [])}
        diff = sh(self.trace, ["git", "diff", "-U2", old, source, "--", ".", ":!docs"], self.repo).splitlines()
        self.ctx["diff"] = "\n".join(l for l in diff if l[1:].strip() not in ours and not l.startswith(("index ", "+// @", "-// @")))[:6000]

    def builds_on(self, old, new) -> bool:
        quiet = lambda *a, **k: None
        try:
            sh(quiet, ["git", "merge-base", "--is-ancestor", old, new], self.repo)
            return True
        except ToolError:  # unknown commit, or not an ancestor
            return False

    def merge_original(self, source) -> str:
        """Bring new commits of the original repo into our working copy of the fork."""
        base = self.ctx["base_sha"]
        self.ctx["merged"] = False
        if not self.cfg.watches_original or sh(self.trace, ["git", "merge-base", base, source], self.repo).strip() == source:
            return ""
        # Without our own comments the fork equals the original, so only real edits can conflict.
        strip_generated(self.repo, self.ctx["previous"].get("generated", []))
        files = sorted({g["file"] for g in self.ctx["previous"].get("generated", []) if (self.repo / g["file"]).exists()})
        if files:
            sh(self.trace, ["gofmt", "-w"] + files, self.repo)
        who = ["-c", "user.name=" + self.cfg.git_author_name, "-c", "user.email=" + self.cfg.git_author_email]
        sh(self.trace, ["git", *who, "commit", "-q", "--allow-empty", "-am", "strip generated comments"], self.repo)
        try:
            sh(self.trace, ["git", *who, "merge", "-q", "--no-edit", source], self.repo, name="git merge original")
        except ToolError as e:
            raise StopRun(f"your fork and {self.cfg.source_repo} changed the same lines; merge them by hand first: {e}") from e
        self.ctx["merged"] = True
        self.ctx["work_sha"] = sh(self.trace, ["git", "rev-parse", "HEAD"], self.repo).strip()
        return f"merged {self.cfg.source_repo} {source[:7]}; "

    def do_extract(self):
        sh(self.trace, ["git", "reset", "-q", "--hard", self.ctx.get("work_sha") or self.ctx["base_sha"]], self.repo)
        sh(self.trace, ["git", "clean", "-fdxq"], self.repo)
        copy_tree(self.repo, self.pristine)
        prev = self.ctx["previous"]
        strip_generated(self.pristine, prev.get("generated", []))
        if prev.get("generated"):
            sh(self.trace, ["gofmt", "-w"] + sorted({g["file"] for g in prev["generated"] if (self.pristine / g["file"]).exists()}), self.pristine)
        facts = json.loads(sh(self.trace, ["gofacts", "facts", str(self.pristine)], self.pristine, env=GO_ENV, name="gofacts facts"))
        if not facts["routes"]:
            raise StopRun("no routes found: the extractor understands net/http ServeMux registrations with constant patterns")
        if not facts["main_file"]:
            raise StopRun("no main package found")
        files = {n: (self.pristine / n).read_text() for n in ("README.md", "Makefile", "Dockerfile", ".dockerignore", "go.mod") if (self.pristine / n).exists()}
        self.ctx.update(facts=facts, files=files)
        (self.dir / "facts.json").write_text(json.dumps(facts, indent=2))
        n, unread = sum(len(r["params"]) for r in facts["routes"]), facts["unresolved"]
        self.trace("check", "everything in the API code was understood", ok=not unread, unresolved=unread)
        for u in unread:
            self.log(f"    NOT DOCUMENTED: {u['what']} ({u['file']}:{u['line']})")
        return "detect", (f"{len(unread)} places the extractor could not read, see the pull request; " if unread else "") + f"{len(facts['routes'])} routes, {n} params, {len(facts['schemas'])} schemas, {len(facts['symbols'])} symbols"

    def route_source(self, route):
        src = {k: writer.symbol_source(self.pristine, self.ctx["facts"], k) for k in route["slice"]}
        return writer.render_source(src)

    def do_detect(self):
        c, prev = self.ctx, self.ctx["previous"]
        facts = c["facts"]
        strip = lambda rs: [{k: v for k, v in r.items() if k not in ("line", "file")} for r in rs]
        tree = {str(p.relative_to(self.pristine)): digest(p.read_text(errors="replace")) for p in sorted(self.pristine.rglob("*"))
                if p.is_file() and not str(p.relative_to(self.pristine)).startswith("docs/")}
        c["hashes"] = {"tree": digest(tree, VERSIONS), "routes": {}, "sections": {}}
        c["specs"], c["old_specs"], c["sections"], c["todo_routes"], c["todo_sections"] = {}, {}, {}, [], []
        c["confirmed"] = prev.get("confirmed", {})
        for r in facts["routes"]:
            h = digest(analyst.VERSION, self.route_source(r), strip(r["params"]), strip(r["responses"]), strip(facts["global_responses"]))
            c["hashes"]["routes"][r["id"]] = h
            old = prev.get("specs", {}).get(r["id"])
            if old and prev["hashes"]["routes"].get(r["id"]) == h:
                c["specs"][r["id"]] = old
            else:
                c["todo_routes"].append(r["id"])
                if old:
                    c["old_specs"][r["id"]] = old
        for sid in writer.SECTIONS:
            src, must = writer.section_context(self.pristine, facts, c["files"], sid)
            h = digest(writer.VERSION, src, must)
            c["hashes"]["sections"][sid] = h
            old = prev.get("sections", {}).get(sid)
            if old:
                c["sections"][sid] = writer.tidy(old)
            if not old or prev["hashes"]["sections"].get(sid) != h:
                c["todo_sections"].append(sid)
        c["unread"] = writer.unread(facts, [writer.section_context(self.pristine, facts, c["files"], sid)[0] for sid in writer.SECTIONS])
        self.trace("check", "code no page was written from", unread=c["unread"])
        self.trace("check", "hashes", todo=c["todo_routes"] + c["todo_sections"], unchanged=[x for x in [*c["hashes"]["routes"], *c["hashes"]["sections"]] if x not in c["todo_routes"] + c["todo_sections"]])
        if prev and prev["hashes"]["tree"] == c["hashes"]["tree"] and not c["merged"] and not c["publish_old"]:
            return "done", "the new commits do not change the code"
        c["to_judge"], c["updating"] = [], [s for s in c["todo_sections"] if s in c["sections"]]
        return ("analyse" if c["todo_routes"] else "render"), f"to do: {len(c['todo_routes'])} of {len(facts['routes'])} routes, {len(c['todo_sections'])} of {len(writer.SECTIONS)} sections"

    def do_analyse(self):
        c = self.ctx
        rid = c["todo_routes"][0]
        route = next(r for r in c["facts"]["routes"] if r["id"] == rid)
        feedback = c["feedback"].pop(rid, None)
        spec = self.ask("analyst", "analyst", analyst.SYSTEM, analyst.prompt(route, c["facts"], self.route_source(route), feedback, c["specs"].get(rid) or c["old_specs"].get(rid), c["diff"]), analyst.schema(route), limit=3000)
        c["specs"][rid] = spec
        c["todo_routes"].pop(0)
        if rid not in c["to_judge"]:
            c["to_judge"].append(rid)
        return ("analyse" if c["todo_routes"] else "render"), f"described {rid}" + (" again, with feedback" if feedback else "")

    def titles(self):
        name = self.ctx["facts"]["module"].split("/")[-1]
        readme = [l.strip() for l in self.ctx["files"].get("README.md", "").split("\n")]
        first = next((l for l in readme if l and not l.startswith(("#", "[", "!", "<", "`"))), f"HTTP API of {name}")
        return f"{name} API", first

    def annotated_tree(self):
        """Rebuild repo = base commit + fresh comments + swagger. Safe to repeat."""
        c = self.ctx
        for p in sorted(self.repo.iterdir()):
            if p.name != ".git":
                sh(lambda *a, **k: None, ["rm", "-rf", str(p)])
        sh(self.trace, ["cp", "-R", f"{self.pristine}/.", str(self.repo)], name="restore clean code")
        title, desc = self.titles()
        c["generated"] = insert_generated(self.repo, annotate.additions(c["facts"], c["specs"], title, desc))
        sh(self.trace, ["gofmt", "-w"] + sorted({g["file"] for g in c["generated"]}), self.repo)
        sh(self.trace, ["rm", "-rf", "docs/swagger"], self.repo)
        sh(self.trace, ["swag", "init", "-q", "-g", c["facts"]["main_file"], "-o", "docs/swagger", "--outputTypes", "json,yaml", "--parseInternal"], self.repo, name="swag init", env=GO_ENV)
        return json.loads((self.repo / "docs/swagger/swagger.json").read_text())

    def do_render(self):
        try:
            swagger = self.annotated_tree()
            sh(self.trace, ["gofacts", "guard", str(self.pristine), str(self.repo)], name="gofacts guard")
        except ToolError as e:
            raise StopRun(f"annotations could not be rendered: {e}") from e
        return "spec_checks", f"{len(self.ctx['generated'])} comments written, swagger has {len(swagger['paths'])} paths, code unchanged"

    def do_spec_checks(self):
        c = self.ctx
        facts = c["facts"]
        swagger = json.loads((self.repo / "docs/swagger/swagger.json").read_text())
        if hard := analyst.check_swagger(facts, swagger):
            raise StopRun("the generated swagger differs from the code, which is a bug in the agent:\n" + "\n".join(hard))
        problems = {}
        for r in facts["routes"]:
            if p := analyst.check(r, c["specs"][r["id"]], self.route_source(r)):
                problems[r["id"]] = p
        static = sum(map(len, problems.values()))
        sh(self.trace, ["go", "build", "-o", str(self.bin), "./" + str(Path(facts["main_file"]).parent)], self.repo, env=GO_ENV)
        self.trace("begin", "probe", command="calling the running service")
        start = time.time()
        live, warnings, observed, doubts = probe.probe_all(self.bin, self.cfg.service_port_env, facts, c["specs"], swagger)
        self.trace("tool_call", "probe", duration=time.time() - start, command="call the running service")
        for rid, p in live.items():
            problems.setdefault(rid, []).extend(p)
        for rid, d in doubts.items():
            # Ask once about a spec written in this run. If the analyst stays with its answer, a person decides.
            if rid in c["to_judge"] and not c["attempts"].get("spec " + rid) and self.cfg.max_retries:
                live.setdefault(rid, []).extend(d)
                problems.setdefault(rid, []).extend(d)
            else:
                warnings += [f"{rid}: {x}" for x in d]
        self.trace("check", "spec matches code", ok=not static, problems=static)
        self.trace("check", "spec matches running service", ok=not live, problems=live, warnings=warnings)
        c["observed"], c["spec_warnings"] = observed, warnings
        if problems:
            for rid, p in problems.items():
                self.retry_or_stop("spec " + rid, p, f"the spec of {rid}")
            c["feedback"].update(problems)
            c["todo_routes"] = list(problems)
            return "analyse", f"{sum(map(len, problems.values()))} problems in {len(problems)} routes, back to the analyst"
        return ("write" if c["todo_sections"] else "judge" if c["to_judge"] else "assemble"), f"all specs match the code and the running service ({len(warnings)} notes)"

    def context_for(self, sid):
        return writer.section_context(self.pristine, self.ctx["facts"], self.ctx["files"], sid)

    def do_write(self):
        c = self.ctx
        sid = c["todo_sections"][0]
        src, must = self.context_for(sid)
        notes, feedback, old = writer.notes_for(sid, c["observed"], c["facts"]), c["feedback"].pop(sid, None), c["sections"].get(sid)
        updating = sid in c["updating"]
        if old:
            fix = self.ask("writer", f"writer-{sid}", writer.WRITE_SYSTEM, writer.fix_prompt(sid, src, must, notes, old, feedback or [], updating and not feedback, c["diff"]), writer.fix_schema(src, len(old), writer.named_blocks(feedback or [])), limit=3000)
            c["sections"][sid] = writer.tidy(writer.apply_fix(old, fix))
            summary = f"{sid}: {len(fix['replace'])} replaced, {len(fix['add'])} added, {len(fix['delete'])} deleted"
        else:
            c["sections"][sid] = self.ask("writer", f"writer-{sid}", writer.WRITE_SYSTEM, writer.write_prompt(sid, src, must, notes), writer.write_schema(src), limit=4500)["blocks"]
            c["sections"][sid] = writer.tidy(c["sections"][sid])
            summary = f"{sid}: {len(c['sections'][sid])} blocks"
        c["updating"] = [s for s in c["updating"] if s != sid]
        c["todo_sections"].pop(0)
        if sid not in c["to_judge"]:
            c["to_judge"].append(sid)
        return ("write" if c["todo_sections"] else "doc_checks"), summary

    def corpus(self):
        files = {str(p.relative_to(self.pristine)): p for p in self.pristine.rglob("*") if p.is_file()}
        text = [name + "\n" + p.read_text(errors="replace") for name, p in files.items() if not name.startswith("docs/")]
        return "\n".join(text) + json.dumps(self.ctx["facts"]) + json.dumps(self.ctx["observed"])

    def do_doc_checks(self):
        c, corpus, failing, removed = self.ctx, self.corpus(), {}, []
        for sid, blocks in c["sections"].items():
            src, must = self.context_for(sid)
            check = lambda b: writer.check_blocks(sid, b, src, must, c["facts"], c["files"], c["observed"], corpus)
            found = check(blocks)
            if found and c["attempts"].get("doc " + sid, 0) >= self.cfg.max_retries:
                # Out of retries: better no statement than one we cannot verify.
                bad = {i: p for i, p in found if i}
                removed += [{"section": sid, "text": blocks[i - 1]["text"], "reason": p} for i, p in bad.items()]
                c["sections"][sid] = blocks = [b for i, b in enumerate(blocks, 1) if i not in bad]
                found = check(blocks)
            if found:
                failing[sid] = [f"block {i}: {p}" if i else p for i, p in found]
        c["removed"] = c.get("removed", []) + removed
        self.trace("check", "docs match code", ok=not failing, problems=failing, removed=removed)
        if failing:
            for sid, p in failing.items():
                self.retry_or_stop("doc " + sid, p, f"the section {sid}")
            c["feedback"].update(failing)
            c["todo_sections"] = list(failing)
            return "write", f"{sum(map(len, failing.values()))} problems in {', '.join(failing)}, back to the writer"
        return ("judge" if c["to_judge"] else "assemble"), "citations, numbers, names and coverage are correct" + (f"; removed {len(removed)} statements that could not be verified" if removed else "")

    def do_judge(self):
        c = self.ctx
        sid = c["to_judge"][0]
        is_route = sid in c["specs"]
        if is_route:
            route = next(r for r in c["facts"]["routes"] if r["id"] == sid)
            src = {k: writer.symbol_source(self.pristine, c["facts"], k) for k in route["slice"]}
            claims, notes = analyst.claims(c["specs"][sid]), writer.head_notes(c["observed"], [sid]) + writer.observed_notes(c["observed"], [sid], router=False)
        else:
            src, _ = self.context_for(sid)
            claims, notes = writer.claims(c["sections"][sid]), writer.notes_for(sid, c["observed"], c["facts"])
        # A sentence stays confirmed while it and the code it cites are the same. A paragraph is judged as a whole.
        key_of = lambda x: digest(writer.JUDGE_VERSION, x["text"], {k: src[k] for k in (x.get("cites") or src) if k in src})
        known = set(c["confirmed"].get(sid, []))
        open_blocks = {x.get("block") for x in claims if key_of(x) not in known}
        total, claims = len(claims), [x for x in claims if (x["block"] in open_blocks if "block" in x else key_of(x) not in known)]
        if not claims:
            c["to_judge"].pop(0)
            c["judge"][sid] = {"claims": total, "unsupported": [], "unproven": []}
            self.trace("check", "judge- skipped", already_confirmed=total)
            self.trace("check", "verdicts", verdicts=[], already_confirmed=total)
            return self.after_judge(), f"{sid}: nothing new to judge, {total} claims were confirmed before"
        name = "judge-" + ("api" if is_route else sid)
        verdicts = writer.judge(lambda full, *prompt: self.ask("judge", name if full else "first-" + name, *prompt, limit=400 + len(claims) * (200 if full else 100)), src, claims, notes)
        bad, unproven = [v for v in verdicts if v["verdict"] == "disputed"], [v for v in verdicts if v["verdict"] == "not proven"]
        self.trace("check", "verdicts", ok=not bad, verdicts=verdicts, already_confirmed=total - len(claims))
        c["confirmed"][sid] = sorted(known | {key_of(x) for x, v in zip(claims, verdicts) if v["verdict"] == "confirmed"})
        c["judge"][sid] = {"claims": total, "unsupported": bad, "unproven": unproven}
        c["to_judge"].pop(0)
        summary = f"{sid}: {total - len(bad) - len(unproven)} of {total} claims confirmed, {len(bad)} disputed" + (f" ({total - len(claims)} were confirmed before)" if total > len(claims) else "")
        key = "judge " + sid
        if bad and c["attempts"].get(key, 0) < self.cfg.max_retries:
            self.retry_or_stop(key, [b["reason"] for b in bad], key)
            c["feedback"][sid] = [f"{'' if is_route else 'block ' + str(b['block']) + ', '}\"{b['text']}\": {b['reason']}" for b in bad]
            c["todo_routes" if is_route else "todo_sections"].append(sid)
        return self.after_judge(), summary

    def after_judge(self):
        c = self.ctx
        return "judge" if c["to_judge"] else "analyse" if c["todo_routes"] else "write" if c["todo_sections"] else "assemble"

    def do_assemble(self):
        c = self.ctx
        swagger = self.annotated_tree()
        after = json.loads(sh(self.trace, ["gofacts", "facts", str(self.repo)], self.repo, env=GO_ENV, name="gofacts facts"))
        facts = {**c["facts"], "symbols": after["symbols"]}  # annotations moved the lines
        docs, (title, desc) = self.repo / "docs", self.titles()
        for sid, blocks in c["sections"].items():
            extra = render.architecture_diagrams(facts) if sid == "architecture" else ""
            (docs / writer.SECTIONS[sid]["file"]).write_text(render.section_md(sid, blocks, facts, extra) + (render.tests_md(facts, writer.codes_without_test(self.pristine, facts)) if sid == "changing-safely" else ""))
        (docs / "api.md").write_text(render.api_md(facts, c["specs"], c["observed"], title, swagger))
        (docs / "README.md").write_text(render.index_md(title, desc, facts, c["source_sha"]))
        manifest = json.dumps({"note": "Written by go-docs-agent so the next run can update only what changed.", "source_sha": c["source_sha"], "base_sha": c["base_sha"], "versions": VERSIONS,
                               "hashes": c["hashes"], "generated": c["generated"], "specs": c["specs"], "sections": c["sections"], "confirmed": c["confirmed"]}, indent=1, ensure_ascii=False) + "\n"
        (self.repo / MANIFEST).write_text(manifest)
        (self.dir / "docagent.json").write_text(manifest)
        return "final_gates", f"{len(list(docs.glob('*.md')))} documentation files written"

    def do_final_gates(self):
        try:
            gates = self.go_gates(self.repo)
            sh(self.trace, ["gofacts", "guard", str(self.pristine), str(self.repo)], name="gofacts guard")
        except ToolError as e:
            raise StopRun(f"final gate failed: {e}") from e
        if bad := render.broken_links(self.repo / "docs"):
            raise StopRun(f"broken links in the docs: {bad}")
        # A first run has nothing to compare with, so it skips the summary.
        return "summarise" if self.ctx["previous"] and self.doc_changes() else "publish", f"{', '.join(gates)} pass; Go code identical apart from comments; links work"

    def doc_changes(self) -> str:
        c = self.ctx
        return summary.changed_lines(summary.doc_lines(c["previous"].get("specs"), c["previous"].get("sections")), summary.doc_lines(c["specs"], c["sections"]),
                                     room=self.cfg.writer.context_tokens * 3 // 2)

    def do_summarise(self):
        """Nice to have, so a bad answer never stops a run that passed every check."""
        changes = self.doc_changes()
        try:
            answer = self.ask("writer", "summary", summary.SYSTEM, summary.prompt(self.ctx["commits"], changes), summary.SCHEMA, limit=summary.LIMIT)
        except StopRun as e:
            return "publish", f"no summary: {e}"
        points, dropped = summary.clean(answer["points"], changes)
        self.trace("check", "names in the summary", ok=not dropped, dropped=dropped)
        self.ctx["change_summary"] = points
        return "publish", "; ".join(points)

    def do_publish(self):
        c, branch = self.ctx, publish.PREFIX + self.run_id
        sh(self.trace, ["git", "reset", "-q", "--soft", c["base_sha"]], self.repo)
        if not sh(self.trace, ["git", "status", "--porcelain"], self.repo).strip():
            return "done", "the docs were already up to date"
        update = bool(c["previous"])
        title = "Update generated docs and Swagger" if update else "Add generated docs and Swagger"
        body = report.pr_body(self.store, self.run_id, c, self.cfg)
        message = f"{title}\n\nRun {self.run_id}, describes {c['source_sha'][:7]}. Only comments and files in docs/ were added."
        sha = publish.commit(self.trace, self.cfg, self.repo, branch, message, c["source_sha"] if c["merged"] else None)
        (self.dir / "result.patch").write_text(sh(self.trace, ["git", "diff", "--binary", c["base_sha"], sha], self.repo, name="git diff result"))
        sh(self.trace, ["git", "bundle", "create", "-q", str(self.dir / "result.bundle"), f"{c['base_sha']}..{branch}"], self.repo)
        c["result_sha"] = sha
        if not self.can_publish():
            return "done", f"committed {sha[:7]} on local branch {branch}; not pushed: {'GITHUB_TOKEN is empty in local.env' if self.cfg.publish else 'PUBLISH is false in local.env'}"
        publish.push(self.trace, self.cfg, self.repo, branch, self.dir / "askpass.sh")
        c["pr_url"] = publish.open_pr(self.trace, self.cfg, branch, title, body)
        c["published"] = True
        return "done", f"pull request: {c['pr_url']}"

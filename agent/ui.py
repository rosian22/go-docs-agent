"""A read-only web page about the runs. It only reads the database and the run folders.

It runs in its own container, so restarting it never disturbs a run, and it gets no secrets.
"""
import difflib
import json
import re
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .report import LABELS
from .work import progress

PAGE = Path(__file__).with_name("ui.html")
TOTALS = ("COALESCE(SUM(kind='llm_call'),0) llm_calls, COALESCE(SUM(kind='tool_call'),0) tool_calls, COALESCE(SUM(kind='retry'),0) retries, "
          "COALESCE(SUM(tokens_in),0) tokens_in, COALESCE(SUM(tokens_out),0) tokens_out, COALESCE(SUM(tokens_reasoning),0) tokens_reasoning, "
          "COALESCE(SUM(cost),0) cost, COALESCE(SUM(reference_cost),0) reference_cost")


class NotFound(Exception):
    pass


class Reader:
    def __init__(self, data_dir: Path):
        self.dir = data_dir
        if not (data_dir / "agent.db").exists():
            raise NotFound("no runs yet")
        self.db = sqlite3.connect(f"file:{data_dir / 'agent.db'}?mode=ro", uri=True, timeout=10)
        self.db.row_factory = sqlite3.Row

    def rows(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql, *args):
        found = self.rows(sql, *args)
        if not found:
            raise NotFound("no such run or step")
        return found[0]

    def activity(self, run_id):
        try:
            return next(iter(self.rows("SELECT * FROM activity WHERE run_id=?", run_id)), None)
        except sqlite3.OperationalError:  # a database from before live activity existed
            return None

    def steps(self, run_id):
        out = self.rows(f"SELECT s.id, s.state, s.item, s.status, s.started, s.ended, s.next_state, s.summary, s.error, t.* FROM steps s LEFT JOIN "
                        f"(SELECT step_id, {TOTALS} FROM events WHERE run_id=? GROUP BY step_id) t ON t.step_id=s.id WHERE s.run_id=? ORDER BY s.id", run_id, run_id)
        seen = {}
        for s in out:
            s["label"] = LABELS.get(s["state"], s["state"])
            # The same work again, because a check sent it back or the process stopped.
            s["round"] = seen[s["state"], s["item"]] = seen.get((s["state"], s["item"]), 0) + 1
            for k in ("llm_calls", "tool_calls", "retries", "tokens_in", "tokens_out", "tokens_reasoning", "cost", "reference_cost"):
                s[k] = s[k] or 0
        return out

    def runs(self):
        out = self.rows(f"SELECT r.id, r.status, r.state, r.ctx, r.target, r.ref, r.base_sha, r.model, r.error, r.created, r.updated, r.finished, t.* FROM runs r LEFT JOIN "
                         f"(SELECT run_id, {TOTALS} FROM events GROUP BY run_id) t ON t.run_id=r.id ORDER BY r.created DESC, r.id DESC LIMIT 200")
        last = {r["run_id"]: r["summary"] for r in self.rows("SELECT run_id, summary FROM steps WHERE id IN (SELECT MAX(id) FROM steps WHERE status='done' GROUP BY run_id)")}
        for r in out:
            ctx = json.loads(r.pop("ctx"))
            r.update(source_sha=ctx.get("source_sha"), why=ctx.get("why", "forced with --fresh" if ctx.get("full") else ""), result=last.get(r["id"], ""))
        return out

    def run(self, run_id):
        run = self.one("SELECT * FROM runs WHERE id=?", run_id)
        ctx = json.loads(run.pop("ctx"))
        loops = [{"step_id": e["step_id"], "name": e["name"], "at": e["ts"], **json.loads(e["data"])} for e in self.rows("SELECT * FROM events WHERE run_id=? AND kind='retry' ORDER BY id", run_id)]
        return {"run": run, "totals": self.one(f"SELECT {TOTALS} FROM events WHERE run_id=?", run_id), "steps": self.steps(run_id), "loops": loops,
                "activity": self.activity(run_id), "now": time.time(), "commits": ctx.get("commits", []), "source_sha": ctx.get("source_sha"), "pr_url": ctx.get("pr_url"),
                "left": {k: ctx.get(k, []) for k in ("todo_routes", "todo_sections", "to_judge")}, "judge": ctx.get("judge", {})}

    def step(self, run_id, step_id):
        step = next((s for s in self.steps(run_id) if s["id"] == step_id), None)
        if not step:
            raise NotFound("no such step")
        events = self.rows("SELECT * FROM events WHERE run_id=? AND step_id=? ORDER BY id", run_id, step_id)
        for e in events:
            e["data"] = json.loads(e["data"])
        activity = self.activity(run_id)
        activity = activity if activity and activity["step_id"] == step_id else None
        return {"step": step, "events": events, "activity": activity, "now": time.time(), "work": progress(step["state"], events, activity, step["status"])}

    def transcript(self, run_id, path):
        if not re.fullmatch(r"[0-9-]+", run_id) or not re.fullmatch(r"llm/[\w-]+\.json", path):
            raise NotFound("no such file")
        f = self.dir / "runs" / run_id / path
        if not f.exists():
            raise NotFound("no such file")
        return json.loads(f.read_text())

    def result(self, run_id):
        """The text a run produced: every section and every route description."""
        ctx = json.loads(self.one("SELECT ctx FROM runs WHERE id=?", run_id)["ctx"])
        out = {}
        for rid, s in ctx.get("specs", {}).items():
            lines = [s["summary"], s["description"]]
            lines += [f"{p['name']}: {p['type']}, {'required' if p['required'] else 'optional'}, default {p['default']}, allowed {p['enum'] or 'any'}, from {p['minimum']} to {p['maximum']}. {p['description']}" for p in s["params"]]
            lines += [f"{r['status']} {r['error_code'] or ''}: {r['when']}" for r in s["responses"]]
            out["API · " + rid] = lines
        for sid, blocks in ctx.get("sections", {}).items():
            out["Docs · " + sid] = [(f"[{b['heading']}] " if b["heading"] else "") + b["text"] for b in blocks]
        return out

    def compare(self, a, b):
        out = {"runs": [], "steps": [], "texts": []}
        per = []
        for run_id in (a, b):
            r = self.one("SELECT id, status, model, base_sha, created, finished, updated FROM runs WHERE id=?", run_id)
            out["runs"].append(r | self.one(f"SELECT {TOTALS} FROM events WHERE run_id=?", run_id))
            groups = {}
            for s in self.steps(run_id):
                g = groups.setdefault(s["label"] + (" · " + s["item"] if s["item"] else ""), {"times": 0, "seconds": 0, "tokens_in": 0, "tokens_out": 0})
                g["times"] += 1
                g["seconds"] += (s["ended"] or time.time()) - s["started"]
                g["tokens_in"] += s["tokens_in"]
                g["tokens_out"] += s["tokens_out"]
            per.append(groups)
        out["steps"] = [{"name": n, "a": per[0].get(n), "b": per[1].get(n)} for n in dict.fromkeys([*per[0], *per[1]])]
        ra, rb = self.result(a), self.result(b)
        for name in dict.fromkeys([*ra, *rb]):
            x, y = ra.get(name, []), rb.get(name, [])
            diff = [l for l in difflib.ndiff(x, y) if l[0] in "+- "]
            out["texts"].append({"name": name, "same": x == y, "added": sum(l[0] == "+" for l in diff), "removed": sum(l[0] == "-" for l in diff), "diff": diff if x != y else []})
        return out


def handler(data_dir):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path == "/":
                    return self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
                calls = {"/api/runs": lambda r: r.runs(), "/api/run": lambda r: r.run(q["id"]), "/api/step": lambda r: r.step(q["run"], int(q["id"])),
                         "/api/transcript": lambda r: r.transcript(q["run"], q["path"]), "/api/compare": lambda r: r.compare(q["a"], q["b"])}
                if url.path not in calls:
                    raise NotFound("no such page")
                reader = Reader(data_dir)
                try:
                    self.reply(200, json.dumps(calls[url.path](reader), default=str).encode())
                finally:
                    reader.db.close()
            except (NotFound, KeyError, ValueError) as e:
                self.reply(404, json.dumps({"error": str(e)}).encode())
            except sqlite3.Error as e:
                self.reply(503, json.dumps({"error": f"database: {e}"}).encode())

        def reply(self, status, body, kind="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src data:; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    return Handler


def serve(data_dir: Path, port: int):
    print(f"UI on port {port}, reading {data_dir}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), handler(data_dir)).serve_forever()

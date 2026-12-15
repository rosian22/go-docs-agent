"""Run state and trace, in one SQLite file.

The database is the single source of truth. A step's output and the move to the
next state are written in the same transaction, so after a crash or power cut a
run is always exactly at the start of some step, never half way through one.
"""
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, status TEXT NOT NULL, state TEXT NOT NULL, ctx TEXT NOT NULL,
  target TEXT, ref TEXT, base_sha TEXT, model TEXT, error TEXT,
  created REAL NOT NULL, updated REAL NOT NULL, finished REAL);
CREATE TABLE IF NOT EXISTS steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, state TEXT NOT NULL, item TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL, started REAL NOT NULL, ended REAL, next_state TEXT, summary TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, step_id INTEGER, ts REAL NOT NULL,
  kind TEXT NOT NULL, name TEXT NOT NULL, ok INTEGER NOT NULL DEFAULT 1, duration REAL NOT NULL DEFAULT 0,
  tokens_in INTEGER NOT NULL DEFAULT 0, tokens_out INTEGER NOT NULL DEFAULT 0, tokens_reasoning INTEGER NOT NULL DEFAULT 0,
  cost REAL NOT NULL DEFAULT 0, reference_cost REAL NOT NULL DEFAULT 0, data TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS activity (run_id TEXT PRIMARY KEY, step_id INTEGER, name TEXT NOT NULL, detail TEXT NOT NULL, started REAL NOT NULL);
CREATE INDEX IF NOT EXISTS steps_run ON steps(run_id);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, step_id);
"""

# queued -> running -> done | failed.  waiting = stopped by an outage, will resume by itself.
ACTIVE = ("queued", "running", "waiting")


class Store:
    def __init__(self, path: Path, secrets=()):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")  # survive power loss, not only process crashes
        self.db.executescript(SCHEMA)
        self.secrets = [s for s in secrets if s]

    def redact(self, text):
        for s in self.secrets:
            text = text.replace(s, "[secret]") if text else text
        return text

    @contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # --- runs ---
    def create_run(self, first_state, target, ref, model, ctx=None) -> str:
        now = time.time()
        base = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
        with self.tx():
            run_id, n = base, 1
            while self.db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone():
                n += 1
                run_id = f"{base}-{n}"
            self.db.execute("INSERT INTO runs(id,status,state,ctx,target,ref,model,created,updated) VALUES(?,?,?,?,?,?,?,?,?)",
                            (run_id, "queued", first_state, json.dumps(ctx or {}), target, ref, model, now, now))
        return run_id

    def run(self, run_id):
        return self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()

    def runs(self, limit=20):
        return self.db.execute("SELECT * FROM runs ORDER BY created DESC, id DESC LIMIT ?", (limit,)).fetchall()

    def active_run(self):
        return self.db.execute("SELECT * FROM runs WHERE status IN (?,?,?) ORDER BY created, id LIMIT 1", ACTIVE).fetchone()

    def last_done(self, target, before, ref=None):
        """Earlier runs with a finished result on the same target, newest first. Any branch, unless ref is given.

        A run that failed at publish counts: its result had passed every check."""
        return self.db.execute("SELECT * FROM runs WHERE (status='done' OR status='failed' AND state='publish') AND target=? AND ref=COALESCE(?,ref) AND created<? ORDER BY created DESC, id DESC", (target, ref, before)).fetchall()

    def ctx(self, run_id) -> dict:
        return json.loads(self.run(run_id)["ctx"])

    def set_status(self, run_id, status, error=None):
        now = time.time()
        self.db.execute("UPDATE runs SET status=?, error=?, updated=?, finished=? WHERE id=?",
                        (status, self.redact(error), now, now if status in ("done", "failed") else None, run_id))

    # --- steps ---
    def recover(self, run_id) -> int:
        """Close steps that were running when the process died. Returns how many."""
        return self.db.execute("UPDATE steps SET status='interrupted', ended=?, error='the process stopped during this step' "
                               "WHERE run_id=? AND status='running'", (time.time(), run_id)).rowcount

    def start_step(self, run_id, state, item="") -> int:
        with self.tx():
            self.db.execute("UPDATE runs SET status='running', error=NULL, updated=? WHERE id=?", (time.time(), run_id))
            return self.db.execute("INSERT INTO steps(run_id,state,item,status,started) VALUES(?,?,?,'running',?)",
                                   (run_id, state, item, time.time())).lastrowid

    def finish_step(self, run_id, step_id, next_state, ctx, summary, final=None):
        """Save the step's output and move the run forward, atomically."""
        now = time.time()
        with self.tx():
            self.db.execute("UPDATE steps SET status='done', ended=?, next_state=?, summary=? WHERE id=?",
                            (now, next_state, self.redact(summary), step_id))
            self.db.execute("UPDATE runs SET state=?, ctx=?, base_sha=?, updated=? WHERE id=?",
                            (next_state, json.dumps(ctx), ctx.get("base_sha"), now, run_id))
            if final:
                self.db.execute("UPDATE runs SET status=?, finished=? WHERE id=?", (final, now, run_id))

    def fail_step(self, step_id, error):
        self.db.execute("UPDATE steps SET status='failed', ended=?, error=? WHERE id=?", (time.time(), self.redact(error), step_id))

    def steps(self, run_id):
        return self.db.execute(
            "SELECT s.*, COALESCE(SUM(e.tokens_in),0) tokens_in, COALESCE(SUM(e.tokens_out),0) tokens_out,"
            " COALESCE(SUM(e.cost),0) cost, COALESCE(SUM(e.reference_cost),0) reference_cost,"
            " COALESCE(SUM(e.kind='llm_call'),0) llm_calls FROM steps s LEFT JOIN events e ON e.step_id=s.id"
            " WHERE s.run_id=? GROUP BY s.id ORDER BY s.id", (run_id,)).fetchall()

    def failures_in_a_row(self, run_id) -> int:
        n = 0
        for s in self.db.execute("SELECT status FROM steps WHERE run_id=? ORDER BY id DESC", (run_id,)):
            if s["status"] != "failed":
                break
            n += 1
        return n

    # --- trace ---
    def event(self, run_id, step_id, kind, name, ok=True, duration=0.0, tokens_in=0, tokens_out=0, tokens_reasoning=0,
              cost=0.0, reference_cost=0.0, **data):
        self.db.execute(
            "INSERT INTO events(run_id,step_id,ts,kind,name,ok,duration,tokens_in,tokens_out,tokens_reasoning,cost,reference_cost,data)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, step_id, time.time(), kind, name, int(ok), duration, tokens_in, tokens_out, tokens_reasoning, cost, reference_cost,
             self.redact(json.dumps(data, ensure_ascii=False, default=str))))

    def begin(self, run_id, step_id, name, detail=""):
        """What is running right now. Only for people watching; recovery does not use it."""
        self.db.execute("INSERT OR REPLACE INTO activity VALUES(?,?,?,?,?)", (run_id, step_id, name, self.redact(detail), time.time()))

    def idle(self, run_id):
        self.db.execute("DELETE FROM activity WHERE run_id=?", (run_id,))

    def events(self, run_id):
        return self.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY id", (run_id,)).fetchall()

    def totals(self, run_id):
        return self.db.execute(
            "SELECT COALESCE(SUM(kind='llm_call'),0) llm_calls, COALESCE(SUM(kind='tool_call'),0) tool_calls,"
            " COALESCE(SUM(kind='retry'),0) retries, COALESCE(SUM(tokens_in),0) tokens_in, COALESCE(SUM(tokens_out),0) tokens_out,"
            " COALESCE(SUM(tokens_reasoning),0) tokens_reasoning, COALESCE(SUM(cost),0) cost,"
            " COALESCE(SUM(reference_cost),0) reference_cost FROM events WHERE run_id=?", (run_id,)).fetchone()

"""Command line: serve, run, status, trace, runs, doctor, ui."""
import argparse
import fcntl
import os
import sys
import time
from pathlib import Path

from . import publish, ui
from .config import Config, ConfigError
from .llm import LLM, LLMBadOutput, LLMMisconfigured, LLMUnavailable
from .machine import Machine
from .report import status_text
from .store import Store

EXIT = {"done": 0, "failed": 1, "waiting": 2}


class Lock:
    """Only one process may work on runs. The kernel frees the lock if it dies."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, "w")

    def take(self) -> bool:
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


def log(msg):
    print(time.strftime("%H:%M:%S ") + str(msg), flush=True)


def request_run(store, cfg, fresh):
    active = store.active_run()
    if active and fresh:
        store.set_status(active["id"], "failed", "abandoned: a fresh run was requested")
        active = None
    if active:
        log(f"continuing unfinished run {active['id']} (use --fresh to start over)")
        return active["id"]
    run_id = store.create_run(Machine.FIRST, cfg.target_repo, cfg.target_ref, cfg.models_text, {"full": True} if fresh else None)
    log(f"new run {run_id}")
    return run_id


def cmd_run(cfg, store, args):
    lock = Lock(cfg.data_dir / "agent.lock")
    if lock.take():
        return EXIT[Machine(cfg, store, LLM(cfg), request_run(store, cfg, args.fresh), log).go()]
    run_id = request_run(store, cfg, args.fresh)
    log("the agent service will work on it; following. Ctrl+C stops following, not the run.")
    last = None
    while True:
        run = store.run(run_id)
        if (run["state"], run["updated"]) != last:
            last = (run["state"], run["updated"])
            log(f"{run['status']}: {run['state']}")
        if run["status"] in EXIT:
            print("\n" + status_text(store, run_id, cfg))
            return EXIT[run["status"]]
        time.sleep(1)


def cmd_serve(cfg, store, args):
    """Stays up, works on queued runs and resumes unfinished ones after a crash or reboot."""
    lock = Lock(cfg.data_dir / "agent.lock")
    while not lock.take():
        log("another agent process is working, waiting")
        time.sleep(5)
    log(f"ready, target {cfg.target_repo}, model {cfg.models_text}")
    not_before = 0
    while True:
        run = store.active_run()
        if run and (run["status"] != "waiting" or time.time() >= not_before):
            if Machine(cfg, store, LLM(cfg), run["id"], log).go() == "waiting":
                not_before = time.time() + cfg.resume_delay_seconds
                log(f"will resume in {cfg.resume_delay_seconds}s")
        time.sleep(1)


def pick(store, run_id):
    run = store.run(run_id) if run_id else next(iter(store.runs(1)), None)
    if not run:
        sys.exit("no such run" if run_id else "no runs yet")
    return run["id"]


def cmd_status(cfg, store, args):
    while True:
        run_id = pick(store, args.id)
        text = status_text(store, run_id, cfg)
        print(("\033[2J\033[H" if args.watch else "") + text, flush=True)
        if not args.watch or store.run(run_id)["status"] in ("done", "failed"):
            return 0
        time.sleep(2)


def cmd_trace(cfg, store, args):
    print((cfg.data_dir / "runs" / pick(store, args.id) / "trace.jsonl").read_text(), end="")
    return 0


def cmd_runs(cfg, store, args):
    for r in store.runs():
        print(f"{r['id']}  {r['status']:<8} {r['state']:<12} {r['target']}@{(r['base_sha'] or r['ref'])[:7]}  {(r['error'] or '').splitlines()[0][:90] if r['error'] else ''}")
    return 0


def cmd_doctor(cfg, store, args):
    ok, llm, seen = True, LLM(cfg), {}
    for role, m in cfg.models.items():
        seen.setdefault((m.base_url, m.api_key, m.name, m.effort), []).append(role)
    for roles in seen.values():
        role, m = roles[0], cfg.models[roles[0]]
        who = f"{', '.join(roles)}: {m.name} on {m.provider}"
        try:
            llm.check_model(role)
            answer, u = llm.ask("Answer in JSON.", "Is 2 + 2 equal to 4?", {"type": "object", "properties": {"yes": {"type": "boolean"}}, "required": ["yes"], "additionalProperties": False}, "doctor", role)
            print(f"ok  {who}. Answers in JSON: {answer}, {u['duration']:.1f}s, {u['tokens_out'] / max(u['duration'], .01):.0f} tokens/s, served by {u['served_by']}")
        except LLMBadOutput as e:
            ok = False
            print(f"BAD {who}: {e}. The agent needs a server that can answer with a JSON schema")
        except (LLMUnavailable, LLMMisconfigured) as e:
            ok = False
            print(f"BAD {who}: {e}")
    where = f"target {cfg.target_repo}, protected: {', '.join(cfg.protected_repos) or 'none'}"
    if not cfg.publish:
        print(f"ok  publishing is off; {where}")
    elif not cfg.github_token:
        ok = False
        print(f"BAD publishing is on, token MISSING; {where}")
    else:
        try:
            publish.check_access(cfg)
            print(f"ok  publishing is on, GitHub accepts the token (write access is only known at the push); {where}")
        except (publish.PublishRefused, publish.PublishOutage) as e:
            ok = False
            print(f"BAD publishing is on: {e}; {where}")
    return 0 if ok else 1


def main():
    p = argparse.ArgumentParser(prog="agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="stay up, run queued work, resume after a crash")
    r = sub.add_parser("run", help="start a run, or continue the unfinished one")
    r.add_argument("--fresh", action="store_true", help="give up any unfinished run and redo everything, ignoring earlier results")
    s = sub.add_parser("status", help="steps, time, tokens, cost and errors of a run")
    s.add_argument("id", nargs="?")
    s.add_argument("--watch", action="store_true")
    t = sub.add_parser("trace", help="print a run's trace.jsonl")
    t.add_argument("id", nargs="?")
    sub.add_parser("runs", help="list runs")
    sub.add_parser("doctor", help="check the connections in local.env")
    sub.add_parser("ui", help="serve the read-only web page")
    args = p.parse_args()
    if args.cmd == "ui":  # needs no settings and gets no secrets
        return ui.serve(Path(os.environ.get("DATA_DIR", "/data")), int(os.environ.get("UI_PORT", "8090")))
    try:
        cfg = Config.load()
        sys.exit(globals()["cmd_" + args.cmd](cfg, Store(cfg.data_dir / "agent.db", cfg.secrets), args))
    except ConfigError as e:
        sys.exit(f"config: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()

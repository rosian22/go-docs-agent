"""Views on the trace: live status, trace.jsonl, summary.md and the pull request text."""
import json
import time

LABELS = {"prepare": "Clone the fork", "extract": "Extract facts", "detect": "Detect changes", "analyse": "API analyst", "render": "Render annotations",
          "spec_checks": "Spec checks", "write": "Doc writer", "doc_checks": "Doc checks", "judge": "Judge", "assemble": "Assemble docs",
          "final_gates": "Final gates", "summarise": "Summarise the changes", "publish": "Commit + PR", "done": "Done"}


def dur(s):
    s = int(round(s))
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def status_text(store, run_id, cfg=None) -> str:
    run, steps, t = store.run(run_id), store.steps(run_id), store.totals(run_id)
    now = time.time()
    out = [f"Run {run_id}   {run['status']}   {run['target']}@{run['ref']} {(run['base_sha'] or '')[:7]}   model {run['model']}", "",
           f"{'step':<38}{'status':<13}{'time':>8}{'calls':>7}{'in':>9}{'out':>8}{'cost $':>9}{'ref $':>9}"]
    for s in steps:
        label = LABELS.get(s["state"], s["state"]) + (f" · {s['item']}" if s["item"] else "")
        out.append(f"{label[:37]:<38}{s['status']:<13}{dur((s['ended'] or now) - s['started']):>8}{s['llm_calls'] or '':>7}{s['tokens_in'] or '':>9}{s['tokens_out'] or '':>8}"
                   f"{s['cost']:>9.4f}{s['reference_cost']:>9.4f}")
        if s["error"] and s["status"] != "done":
            out.append("    ! " + s["error"].split("\n")[0][:150])
    busy = sum((s["ended"] or now) - s["started"] for s in steps)
    out += ["", f"total: {dur(busy)}, {t['llm_calls']} model calls, {t['tool_calls']} tool calls, {t['retries']} retries, {t['tokens_in']:,} tokens in, {t['tokens_out']:,} out "
            f"({t['tokens_reasoning']:,} thinking), cost ${t['cost']:.4f}" + (f", same tokens on {cfg.reference_name}: ${t['reference_cost']:.4f}" if cfg and cfg.reference_input else "")]
    if run["status"] == "waiting":
        out.append("waiting: it resumes by itself at the failed step, or when you run the same command again")
    if run["error"]:
        out += ["", "error: " + run["error"]]
    ctx = json.loads(run["ctx"])
    if ctx.get("pr_url"):
        out += ["", "pull request: " + ctx["pr_url"]]
    return "\n".join(out)


def export(store, run_id, folder):
    """Rewrites trace.jsonl and summary.md from the database."""
    run, lines = store.run(run_id), []
    ts = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z" if t else None
    lines.append({"type": "run", "id": run_id, "status": run["status"], "target": run["target"], "ref": run["ref"], "base_sha": run["base_sha"], "model": run["model"],
                  "started": ts(run["created"]), "finished": ts(run["finished"]), "error": run["error"], "totals": dict(store.totals(run_id))})
    events = {}
    for e in store.events(run_id):
        events.setdefault(e["step_id"], []).append(e)
    for s in store.steps(run_id):
        lines.append({"type": "step", "id": s["id"], "state": s["state"], "item": s["item"], "status": s["status"], "started": ts(s["started"]), "ended": ts(s["ended"]),
                      "seconds": round((s["ended"] or time.time()) - s["started"], 3), "next": s["next_state"], "summary": s["summary"], "error": s["error"],
                      "tokens_in": s["tokens_in"], "tokens_out": s["tokens_out"], "cost_usd": round(s["cost"], 6), "reference_cost_usd": round(s["reference_cost"], 6)})
        for e in events.get(s["id"], []):
            row = {"type": e["kind"], "step": s["id"], "name": e["name"], "ok": bool(e["ok"]), "at": ts(e["ts"]), "seconds": round(e["duration"], 3)}
            if e["kind"] == "llm_call":
                row |= {"tokens_in": e["tokens_in"], "tokens_out": e["tokens_out"], "tokens_reasoning": e["tokens_reasoning"], "cost_usd": round(e["cost"], 6), "reference_cost_usd": round(e["reference_cost"], 6)}
            lines.append(row | json.loads(e["data"]))
    tmp = folder / "trace.jsonl.tmp"
    tmp.write_text("".join(json.dumps(l, ensure_ascii=False) + "\n" for l in lines))
    tmp.replace(folder / "trace.jsonl")
    (folder / "summary.md").write_text(summary_md(store, run_id))


def summary_md(store, run_id):
    run, t = store.run(run_id), store.totals(run_id)
    rows = ["| Step | Status | Time | Model calls | Tokens in | Tokens out | Cost | Reference cost | Result |", "|---|---|---|---|---|---|---|---|---|"]
    for s in store.steps(run_id):
        note = (s["summary"] if s["status"] == "done" else s["error"] or "").split("\n")[0].replace("|", "\\|")[:160]
        rows.append(f"| {LABELS.get(s['state'], s['state'])}{' · ' + s['item'] if s['item'] else ''} | {s['status']} | {dur((s['ended'] or time.time()) - s['started'])} | {s['llm_calls']} | "
                    f"{s['tokens_in']} | {s['tokens_out']} | ${s['cost']:.4f} | ${s['reference_cost']:.4f} | {note} |")
    return (f"# Run {run_id}\n\nStatus: {run['status']}. Target: {run['target']}@{run['ref']} ({(run['base_sha'] or '')[:7]}). Model: {run['model']}.\n\n"
            f"{t['llm_calls']} model calls, {t['tool_calls']} tool calls, {t['retries']} retries, {t['tokens_in']:,} tokens in, {t['tokens_out']:,} tokens out "
            f"({t['tokens_reasoning']:,} thinking). Cost ${t['cost']:.4f}, reference cost ${t['reference_cost']:.4f}.\n\n" + "\n".join(rows) + "\n")


def pr_body(store, run_id, ctx, cfg):
    t = store.totals(run_id)
    disputed = [(s, b) for s, j in ctx["judge"].items() for b in j["unsupported"]]
    unproven = [(s, b) for s, j in ctx["judge"].items() for b in j["unproven"]]
    claims = sum(j["claims"] for j in ctx["judge"].values())
    out = [f"Generated by go-docs-agent, run `{run_id}`, from `{ctx['base_sha'][:7]}`.", "Start reading at `docs/README.md`.", "## Checked by code",
           "- Go code is identical apart from comments\n- `go build`, `go vet` and `go test` pass\n- Routes, parameters, statuses, error codes and fields in the Swagger file equal the code\n"
           "- Defaults, limits and allowed values were tested on the running service\n- Every statement in the docs cites existing code, and its numbers and names appear there",
           "## Please review"]
    if ctx.get("commits"):
        out.insert(2, "## New commits covered\n\n" + "\n".join(f"- `{c.split(' ', 1)[0]}` {c.split(' ', 1)[-1]}" for c in ctx["commits"][:30]))
    if ctx.get("change_summary"):
        out.insert(2, "## What changed in the documentation\n\n" + "\n".join(f"- {p}" for p in ctx["change_summary"]) + "\n\nWritten by the model from the changed lines.")
    if ctx["judge"]:
        same = cfg.judge.name == cfg.writer.name
        out.append(f"{'The same model wrote and judged the prose' if same else f'{cfg.writer.name} wrote the prose and {cfg.judge.name} judged it'}, so treat this as a hint, not proof. It confirmed {claims - len(disputed) - len(unproven)} of {claims} statements.")
    items = [f"- Disputed, in {s}: {b['text']}\n  - {b['reason']}" for s, b in disputed] + [f"- Not confirmed, in {s}: {b['text']}" for s, b in unproven]
    items += [f"- Removed from {r['section']}, could not be verified: {r['text']}\n  - {r['reason']}" for r in ctx.get("removed", [])]
    items += [f"- **Not documented**, the agent could not read this code: {u['what']} ({u['file']}:{u['line']})" for u in ctx["facts"].get("unresolved", [])]
    items += [f"- {w}" for w in ctx.get("spec_warnings", [])]
    items += [f"- No page was written from `{k.split('#')[1]}` in {k.split('#')[0]}, so changes there do not update the docs" for k in ctx.get("unread", [])]
    out.append("\n".join(items) if items else "No open points.")
    out.append(f"{t['llm_calls']} model calls ({cfg.models_text}), {t['retries']} retries, {t['tokens_in']:,} tokens in and {t['tokens_out']:,} out.")
    return "\n\n".join(out)

"""The doc writer and the judge. Prose is a list of blocks; every block cites the code it describes."""
import json
import re

from .text import real_quote, sentences, squash

VERSION = "writer-7"
JUDGE_VERSION = "judge-4"
WRITE_SYSTEM = """You write documentation for a Go HTTP service, for an engineer who has never seen it. You get source code, each piece under its cite key.

Rules:
- State only what the source and the observed answers show. If you are not sure, leave it out.
- You see only a part of the code. Never write that the service lacks something only because you do not see it. The complete lists show what exists.
- Every block lists the keys that prove it in cites. Cite the code that does the thing, not code nearby. Never write cite keys inside text.
- Write specific facts: exact names, limits, defaults, order of steps, and how rounding works. No filler, no praise, no advice that the code does not support.
- Use only numbers that appear in the cited source. Never calculate example values; real examples are added automatically.
- Put code names, paths and commands in `backticks`, spelled exactly as in the source.
- One idea per block, at most 3 sentences. Do not repeat what another block already says. Short, plain English sentences. No Markdown headings, tables or links inside text.
- heading starts a new sub-section above the block. Use "" to stay in the current one."""

JUDGE_SYSTEM = """You check documentation against source code. You did not write it, and you should expect mistakes.

For each numbered claim, read the source and decide:
- supported: the source shows that every part of the claim is true.
- unsupported: any part is wrong, even one word such as "missing", "invalid", "always" or "only", or the source does not show it. Say which part and what the code really does.
The source is only a part of the service. Not seeing something there does not prove that it does not exist. A claim that something is missing, not defined or not tested is supported only if the complete lists or the code itself prove it. The lists are complete: if a claim says that something on them does not exist, it is unsupported.
Check direction and order carefully: rounding up or down, which check runs first, > or >=, before or after conversion, always or only sometimes. Check units too: an amount in a response is in the currency itself, even if the code calculates in minor units.
quote is one line copied exactly from the source or from the observed answers that decides the matter. A key such as file.go#Name is not a quote.
reason is one short sentence that says what the quoted code does and why that fits or contradicts the claim."""


# The quick check: a line number instead of a copied quote, and a reason only for doubts.
QUICK_SYSTEM = JUDGE_SYSTEM.split("quote is one line")[0] + """Every line starts with its number. line is the number of the one line that decides the matter.
reason: for an unsupported claim, one short sentence that says what the code really does. For a supported claim, leave it empty ("")."""


def makefile_targets(files):
    return [t for t in re.findall(r"^([A-Za-z][\w-]*)\s*:(?!=)", files.get("Makefile", ""), flags=re.M)]


def _codes(facts):
    return sorted({(r.get("consts") or {}).get("code") for route in facts["routes"] for r in route["responses"] + facts["global_responses"]} - {None})


def _in_dirs(facts, *kinds):
    return [k for k, s in facts["symbols"].items() if s["kind"] in kinds]


def _slices(facts):
    return sorted({s for r in facts["routes"] for s in r["slice"]})


def _router(facts):
    """Functions outside any handler: main, the router and the middleware."""
    inside = set(_slices(facts))
    return [k for k in _in_dirs(facts, "func") if k not in inside]


HEALTH = re.compile(r"health|ready|live|ping|status", re.I)
SECTIONS = {
    "overview": {"file": "overview.md", "title": "Overview", "files": ["README.md", "go.mod"],
                 "symbols": lambda f: _router(f) + [r["handler"] for r in f["routes"]] + [k for k in _in_dirs(f, "type") if k in _slices(f)],
                 "brief": "What the service does, what data it serves and where that data comes from, and what each route is for and what its answer tells the caller. Do not list every field; the API reference does that. Mention what it deliberately does not do (storage, writes) only if the code shows it. 4 to 8 blocks.",
                 "must": lambda f, files: [r["path"] for r in f["routes"]]},
    "architecture": {"file": "architecture.md", "title": "Architecture and request flow", "files": [],
                     "symbols": lambda f: _in_dirs(f, "func", "type"),
                     "brief": "What each package is responsible for and how they depend on each other. Then follow one request from the server through the middleware, router, handler and store to the JSON response. Then start-up and shutdown. 8 to 14 blocks.",
                     "must": lambda f, files: [p["dir"] for p in f["packages"]]},
    "business-rules": {"file": "business-rules.md", "title": "Business rules", "files": [], "symbols": _slices,
                       "brief": "Every rule behind the numbers and flags in the responses: prices and discounts, currencies and conversion, quantity, totals, stock and availability, and fields that appear only sometimes. Say in which unit and at which moment each calculation and rounding happens. Compare rules that look alike but differ between routes. 10 to 18 blocks.",
                       "must": lambda f, files: sorted({p["name"] for r in f["routes"] for p in r["params"]} | {v for x in f["fields"] for v in x.get("enum", []) if x["json"] == "currency"} | {x["json"] for x in f["fields"] if x.get("optional")})},
    "errors": {"file": "errors.md", "title": "Error model", "files": [],
               "symbols": lambda f: sorted(set(_router(f)) | {k for r in f["routes"] if len(r["responses"]) > 1 for k in r["slice"] if f["symbols"][k]["kind"] in ("func", "const")} | {k for k in _slices(f) if "Error" in k}),
               "brief": "The JSON shape of errors, every error code with its status and cause, the order in which checks run and what that means when several things are wrong, how panics are handled, and how answers from the router itself differ from handler errors. 8 to 14 blocks.",
               "must": lambda f, files: _codes(f)},
    "operations": {"file": "operations.md", "title": "Configure, run, test and ship", "files": ["Makefile", "Dockerfile", "go.mod", "README.md", ".dockerignore"],
                   "symbols": lambda f: _router(f) + [r["handler"] for r in f["routes"] if HEALTH.search(r["path"])],
                   "brief": "Configuration with defaults, how to run it, how to test it, how the Docker image is built and what it contains, timeouts, shutdown behaviour, health check and logs. Point out version differences between files if there are any. 8 to 14 blocks.",
                   "must": lambda f, files: [e["name"] for e in f["env_vars"]] + [f"make {t}" for t in makefile_targets(files)]},
    "changing-safely": {"file": "changing-safely.md", "title": "Changing the service safely", "files": [],
                        "symbols": lambda f: sorted(set(_in_dirs(f, "test")) | {k for k in _slices(f) if f["symbols"][k]["kind"] != "type"} | {k for k in _router(f) if "main" not in k}),
                        "brief": "What a person changing this code must know: which tests protect which behaviour, which behaviour has no test, values that must be changed in more than one place, and comments in the code that state a deliberate decision such as privacy or rounding. 6 to 12 blocks.",
                        "must": lambda f, files: []},
}


def symbol_source(root, facts, key):
    s = facts["symbols"][key]
    return "\n".join((root / s["file"]).read_text().split("\n")[s["start"] - 1:s["end"]])


def section_context(root, facts, files, sid):
    """(sources by cite key, must-mention list) for one section."""
    sec, src = SECTIONS[sid], {}
    for k in sec["symbols"](facts):
        if k in facts["symbols"] and k not in src:
            src[k] = symbol_source(root, facts, k)
    for f in sec["files"]:
        if f in files:
            src[f] = files[f]
    return src, list(dict.fromkeys(sec["must"](facts, files)))


def render_source(src):
    """Declarations that share lines, such as a const block, are printed once."""
    groups = {}
    for k, text in src.items():
        groups.setdefault(text, []).append(k)
    return "\n\n".join(f"### {' , '.join(keys)}\n{text}" for text, keys in groups.items())


def observed_notes(observed, routes=None, router=True) -> str:
    """What the running service really answered, one line per case."""
    lines = [f"- no handler matches: {r['request']} -> {r['status']} {r['type']}: {json.dumps(r['text'])}" for r in observed["router"]] if router else []
    for rid, cases in observed["cases"].items():
        if routes is None or rid in routes:
            lines += [f"- {c['case']}: {c['request']} -> {c['status']}{' ' + c['code'] if c['code'] else ''}" for c in cases]
    return "\n".join(lines)


def complete_lists(facts) -> str:
    """What exists, from the parser. Without it, "not in the code I was shown" turns into "does not exist"."""
    tests = [k.split("#")[1] for k in _in_dirs(facts, "test")]
    lists = {"routes": [r["id"] for r in facts["routes"]], "environment variables": [e["name"] for e in facts["env_vars"]], "error codes": _codes(facts), "tests": tests}
    return "".join(f"- complete list of {name}: {', '.join(dict.fromkeys(items)) or 'none'}\n" for name, items in lists.items())


def notes_for(sid, observed, facts) -> str:
    if sid == "operations":
        return complete_lists(facts).strip()
    chain = [k.split("#")[1] for k in facts.get("middleware", [])]
    order = f"- order of every request: {', then '.join(chain)}, then the router, then the handler\n" if chain else ""
    return complete_lists(facts) + order + observed_notes(observed, routes=[] if sid == "architecture" else None, router=sid in ("errors", "architecture"))


def _obj(props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def block_schema(cites):
    return _obj({"heading": {"type": "string"}, "style": {"type": "string", "enum": ["paragraph", "bullet"]}, "text": {"type": "string"},
                 "cites": {"type": "array", "items": {"type": "string", "enum": sorted(cites)}, "minItems": 1}})


def write_schema(cites):
    return _obj({"blocks": {"type": "array", "items": block_schema(cites), "minItems": 3}})


def named_blocks(feedback) -> list:
    """The block numbers a review complained about. Empty if a complaint is about the whole section."""
    found = [re.match(r"block (\d+)[,:]", f) for f in feedback]
    return sorted({int(m[1]) for m in found}) if found and all(found) else []


def fix_schema(cites, n, only=()):
    """With only, the model cannot touch any other block. Otherwise it tends to repeat correct ones, which costs time."""
    ids = {"type": "integer", "enum": list(only) or list(range(1, max(n, 1) + 1))}
    most = {"maxItems": len(only)} if only else {}
    return _obj({"replace": {"type": "array", "items": _obj({"id": ids, "block": block_schema(cites)}), **most},
                 "delete": {"type": "array", "items": ids, **most}, "add": {"type": "array", "items": block_schema(cites), **({"maxItems": 0} if only else {})}})


def numbered(blocks, only=()):
    """cites are on their own line, or the model copies them into the text."""
    return "\n".join(f"{i}. {('[' + b['heading'] + '] ') if b['heading'] else ''}{b['text']}\n   cites = {json.dumps(b['cites'])}" for i, b in enumerate(blocks, 1) if not only or i in only)


def source_prompt(src, notes):
    out = [f"Source code:\n\n{render_source(src)}"]
    if notes:
        out.append("Complete lists from a parser, and answers observed on the running service. Use them to get the behaviour right, and cite the code that causes it (the routing code when no handler matches):\n" + notes)
    return out


def write_prompt(sid, src, must, notes):
    s = SECTIONS[sid]
    out = source_prompt(src, notes)
    out.append(f"Write the section \"{s['title']}\".\n{s['brief']}")
    if must:
        out.append("It must mention each of these, spelled like this: " + ", ".join(must))
    return "\n\n".join(out)


KEY_IN_TEXT = re.compile(r"\s*\bcites?\s*[=:]\s*\[[^\]]*\]|\s*\((?:cites?|source)s?:[^)]*\)|\s*[\[(]`?[\w./-]+\.go#[\w.]+`?(?:,\s*`?[^\])]*`?)?[\])]")


def tidy(blocks):
    """Cites belong in cites. Some models repeat them in the text."""
    return [{**b, "heading": b["heading"].strip("[]#* "), "text": re.sub(r"^[-*] ", "", KEY_IN_TEXT.sub("", b["text"]).strip())} for b in blocks]


def fix_prompt(sid, src, must, notes, blocks, feedback, updated, diff=""):
    if only := named_blocks(feedback):
        return "\n\n".join([*source_prompt(src, notes), f"These blocks of the section \"{SECTIONS[sid]['title']}\" need a correction:\n" + numbered(blocks, only),
                            "A review found these problems:\n" + "\n".join(f"- {f}" for f in feedback),
                            "Return each of these blocks corrected in replace, by its number. Change only what the problem names. Use delete if a block has nothing true left to say."])
    why = (("The source code changed since this section was written." if diff else "This section was written by an older version of these instructions.") + " Find the blocks that are wrong or incomplete."
           + (f"\nWhat changed in the code (lines with - are gone, lines with + are new):\n{diff}" if diff else "") if updated else
           "A review found these problems:\n" + "\n".join(f"- {f}" for f in feedback))
    return "\n\n".join([write_prompt(sid, src, must, notes), "The section already exists:\n" + numbered(blocks), why,
                        "Return only the changes: replace blocks by id, delete blocks by id, add blocks at the end. Leave correct blocks alone. Use empty lists if nothing needs to change."])


def apply_fix(blocks, fix):
    new = {r["id"]: r["block"] for r in fix["replace"]}
    out = [new.get(i, b) for i, b in enumerate(blocks, 1) if i not in fix["delete"] or i in new]
    seen, unique = set(), []
    for b in out + fix["add"]:  # models sometimes add a block that is already there
        key = re.sub(r"\W+", "", b["text"]).lower()
        if key not in seen:
            seen.add(key)
            unique.append(b)
    return unique


# --- checks by code ---------------------------------------------------------
# "No health endpoint is defined". Code cannot prove such a sentence, so the docs say what exists instead. "If no route matches" is fine.
ABSENT = re.compile(r"\b(?:no|lacks?(?: an?)?|without(?: an?)?) (?:[\w/`-]+ ){0,4}?(?:endpoint|route|environment variable)s?\b(?! (?:match|fits))", re.I)
NUMBER = re.compile(r"(?<![\w.\-/#])\d+(?:,\d{3})*(?:\.\d+)?(?![\w\-]|\.\d)")
OK_WORDS = set("""GET POST PUT PATCH DELETE HEAD HTTP JSON curl docker localhost true false null nil make http https
application json text plain charset utf Content-Type Content Type Allow error string int""".split())


def numbers(text):
    return {n.replace(",", "") for n in NUMBER.findall(text)}


def norm(n):
    return str(float(n))


def check_blocks(sid, blocks, src, must, facts, files, router, corpus) -> list:
    """Returns [(block id or None, problem)]."""
    problems = []
    statuses = {str(r["status"]) for route in facts["routes"] for r in route["responses"] + facts["global_responses"]} | {str(r["status"]) for r in router}
    known_paths = [re.compile("^" + re.sub(r"\\\{\w+\\\}", r"[^/]+", re.escape(r["path"])) + "$") for r in facts["routes"]]
    observed = {r["request"].split(" ", 1)[1] for r in router}
    for i, b in enumerate(blocks, 1):
        if m := ABSENT.search(b["text"]):
            problems.append((i, f"\"{m[0]}\" says that something does not exist. Say what exists instead, or delete the sentence. Routes: {', '.join(r['id'] for r in facts['routes'])}. "
                                f"Environment variables: {', '.join(e['name'] for e in facts['env_vars']) or 'none'}"))
        if leaked := re.search(r"\bcites\b|\.go#\w", b["text"]):
            problems.append((i, f"the text contains a cite key or \"{leaked[0]}\"; cite keys belong in cites only"))
        bad = [c for c in b["cites"] if c not in src]
        if bad:
            problems.append((i, f"cites unknown keys {bad}"))
        cited = "\n".join(src[c] + " " + facts["symbols"].get(c, {}).get("value", "") for c in b["cites"] if c in src)
        have = {norm(n) for n in re.findall(r"\d+(?:\.\d+)?", cited.replace("_", ""))} | {norm(s) for s in statuses}
        for n in sorted(numbers(b["text"])):
            if norm(n) not in have:
                consts_first = sorted(src, key=lambda k: facts["symbols"].get(k, {}).get("value") != n)
                where = [k for k in consts_first if norm(n) in {norm(x) for x in re.findall(r"\d+(?:\.\d+)?", src[k])}]
                problems.append((i, f"the number {n} is not in the cited source" + (f"; cite {where[0]} if you mean that one" if where else "; remove it, do not calculate values")))
        for code in re.findall(r"`([^`]+)`", b["text"]):
            unknown = [w for w in re.findall(r"[A-Za-z_][\w]{2,}", code) if w not in corpus and w not in OK_WORDS]
            if unknown:
                problems.append((i, f"`{code}` uses names that are not in the code: {', '.join(unknown)}"))
        for path in re.findall(r"\b(?:GET|POST|PUT|PATCH|DELETE) (/[^\s`\"',;)]*)", b["text"]):
            path = path.split("?")[0].rstrip(".") or "/"
            if path not in observed and not any(p.match(path) for p in known_paths) and path not in [r["path"] for r in facts["routes"]]:
                problems.append((i, f"route {path} does not exist"))
    text = "\n".join(b["heading"] + " " + b["text"] for b in blocks)
    for m in must:
        if not re.search(r"(?<![\w-])" + re.escape(m) + r"(?![\w-])", text):
            problems.append((None, f"the section never mentions {m}"))
    return problems


# --- judge ------------------------------------------------------------------
def judge_schema(n):
    s = {"type": "string"}
    return _obj({"verdicts": {"type": "array", "minItems": n, "maxItems": n, "items": _obj({
        "id": {"type": "integer", "minimum": 1, "maximum": n}, "quote": s, "reason": s, "verdict": {"type": "string", "enum": ["supported", "unsupported"]}})}})


def claims(blocks):
    """Every sentence is judged on its own. In a paragraph, one wrong half-sentence is easy to miss."""
    return [{"text": s, "block": i, "cites": b["cites"]} for i, b in enumerate(blocks, 1) for s in sentences(b["text"])]


def quick_schema(n, last_line):
    number = {"type": "integer", "minimum": 1}
    return _obj({"verdicts": {"type": "array", "minItems": n, "maxItems": n, "items": _obj({
        "id": {**number, "maximum": n}, "line": {**number, "maximum": last_line}, "reason": {"type": "string"}, "verdict": {"type": "string", "enum": ["supported", "unsupported"]}})}})


def evidence_text(src, notes) -> str:
    return f"Source code:\n\n{render_source(src)}" + (f"\n\nComplete lists from a parser, and answers observed on the running service:\n{notes}" if notes else "")


def number_lines(text):
    """(text with numbered lines, the lines). Empty lines and titles get no number."""
    lines, out = [], []
    for line in text.split("\n"):
        if line.strip() and not line.startswith(("### ", "Source code:", "Complete lists from ")):
            lines.append(line)
            line = f"{len(lines)}: {line}"
        out.append(line)
    return "\n".join(out), lines


def judge_prompt(evidence, claims):
    out = [evidence]
    lines = ["Claims. An empty line starts a new paragraph, so \"it\" refers to the claim above."]
    for i, c in enumerate(claims, 1):
        if i > 1 and c.get("block") != claims[i - 2].get("block"):
            lines.append("")
        lines.append(f"{i}. {c['text']}")
    out.append("\n".join(lines))
    out.append(f"Give one verdict for each claim, 1 to {len(claims)}.")
    return "\n\n".join(out)


def read_verdicts(verdicts, claims, src, notes):
    """One entry per claim: confirmed, disputed or not proven. Agreement without a real quote proves nothing."""
    text = squash("\n".join(src.values()) + "\n" + notes)
    by_id, out = {v["id"]: v for v in verdicts}, []
    for i, b in enumerate(claims, 1):
        v = by_id.get(i, {"verdict": "", "quote": "", "reason": "the judge gave no verdict"})
        result = "disputed" if v["verdict"] == "unsupported" else "confirmed" if v["verdict"] and real_quote(v["quote"], text) else "not proven"
        out.append({"id": i, "block": b.get("block"), "text": b["text"], "verdict": result, "quote": v["quote"], "reason": v["reason"]})
    return out


def judge(ask, src, claims, notes):
    """Quick check of every claim, then a full check of every paragraph with a doubt.

    ask(full, system, prompt, schema) calls the model. The quick check costs half the time and is
    just as good at finding mistakes, but it doubts more correct claims. See evals/judge_eval.py."""
    evidence = evidence_text(src, notes)
    numbered_evidence, lines = number_lines(evidence)
    answer = ask(False, QUICK_SYSTEM, judge_prompt(numbered_evidence, claims), quick_schema(len(claims), len(lines)))
    quick = [{**v, "quote": lines[v["line"] - 1]} for v in answer["verdicts"]]
    verdicts = read_verdicts(quick, claims, src, notes)
    doubts = [i for i, v in enumerate(verdicts) if v["verdict"] != "confirmed"]
    quick_by_id = {v["id"]: v for v in quick}
    blocks = {claims[i]["block"] for i in doubts if "block" in claims[i]}
    again = [i for i, c in enumerate(claims) if i in doubts or c.get("block") in blocks]
    if again:
        part = [claims[i] for i in again]
        answer = ask(True, JUDGE_SYSTEM, judge_prompt(evidence, part), judge_schema(len(part)))
        for i, v in zip(again, read_verdicts(answer["verdicts"], part, src, notes)):
            doubt = quick_by_id.get(i + 1, {}).get("reason") or "the line it pointed to proves nothing"
            verdicts[i] = {**v, "id": i + 1, "check": "full", "doubt": doubt if i in doubts else ""}
    return verdicts

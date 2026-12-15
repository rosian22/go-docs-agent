"""The API analyst: one model call per route, then checks against the facts."""
import json
import re

from .text import real_quote, sentences, squash

VERSION = "analyst-5"
NULL_STR, NULL_INT = {"type": ["string", "null"]}, {"type": ["integer", "null"]}

SYSTEM = """You describe one route of a Go HTTP service for its API reference. You get the facts a parser found and the source code of everything the route uses.

Rules:
- Describe what the code does, not what it should do. If the code does not show something, leave it out.
- List exactly the parameters and responses in the facts. Do not add or drop any.
- A parameter that has a default is never wrong by being missing. Do not write "missing" in when, unless the code refuses a missing value.
- default is the value the code uses when the parameter is missing, as a string. null if there is none.
- enum holds the allowed values, spelled as in the code. Empty if any value is accepted.
- minimum and maximum come from the checks in the code. null if there is no such limit.
- type is what the code parses the value into, so a value parsed with strconv.Atoi is an integer.
- evidence is exactly ONE line copied from the source, unchanged. Never join lines with ; and never shorten with "...". For a parameter, copy the line that checks or parses it.
- Give the unit of amounts as the caller sees it in the response, not the unit used inside the code.
- Mention behaviour a caller would not guess: letter case, empty values, rounding, when an optional field appears, which check runs first.
- Write short, plain English sentences."""


def obj(props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def schema(route):
    """The allowed names and codes are fixed here, so the model cannot invent any."""
    s = {"type": "string"}
    codes = sorted({(r.get("consts") or {}).get("code") for r in route["responses"]} - {None})
    names = [p["name"] for p in route["params"]]
    param = obj({"name": {"type": "string", "enum": names} if names else s, "type": {"type": "string", "enum": ["string", "integer", "number", "boolean"]},
                 "required": {"type": "boolean"}, "default": NULL_STR, "enum": {"type": "array", "items": s},
                 "minimum": NULL_INT, "maximum": NULL_INT, "description": s, "evidence": s})
    resp = obj({"status": {"type": "integer", "enum": sorted({r["status"] for r in route["responses"]})},
                "error_code": {"enum": codes + [None]}, "when": s, "evidence": s})
    return obj({"summary": s, "description": s, "params": {"type": "array", "items": param, "minItems": len(names), "maxItems": len(names)},
                "responses": {"type": "array", "items": resp, "minItems": 1}})


def prompt(route, facts, source, feedback, previous, diff=""):
    wanted = [{"status": r["status"], "error_code": (r.get("consts") or {}).get("code"), "body": r.get("body_type")} for r in route["responses"]]
    out = [f"Route: {route['id']}", "Facts from the parser:",
           json.dumps({"params": [{"name": p["name"], "in": p["in"]} for p in route["params"]], "responses": wanted}, indent=1), "Source code:", source]
    if feedback:
        out += ["Your previous answer:", json.dumps(previous, indent=1), "It failed these checks. Fix them and keep the rest:", "\n".join(f"- {f}" for f in feedback)]
    elif previous:
        out += ["The code changed since this description was written:", json.dumps(previous, indent=1)]
        out += [f"What changed (lines with - are gone, lines with + are new):\n{diff}"] if diff else []
        out.append("Keep every sentence that is still true exactly as it is. Change only what the new code makes wrong or incomplete.")
    out.append("Describe this route. summary is at most 10 words. description is 1 to 4 sentences.")
    return "\n\n".join(out)


def claims(spec):
    """Everything the model wrote about a route, one checkable statement at a time, for the judge."""
    texts = sentences(spec["description"]) + ["Summary: " + spec["summary"]]
    texts += [f"Parameter `{p['name']}`: {p['description']}" for p in spec["params"]]
    texts += [f"Status {r['status']}{' with `' + r['error_code'] + '`' if r['error_code'] else ''} is returned when: {r['when']}" for r in spec["responses"]]
    return [{"text": t} for t in texts]


def check(route, spec, source) -> list:
    """Static checks: the same params and responses as the code, and real evidence."""
    problems = []
    want, got = [p["name"] for p in route["params"]], [p["name"] for p in spec["params"]]
    if sorted(want) != sorted(got):
        problems.append(f"params must be exactly {want}, got {got}")
    want = {(r["status"], (r.get("consts") or {}).get("code")) for r in route["responses"]}
    got = [(r["status"], r["error_code"]) for r in spec["responses"]]
    for s, c in sorted(want - set(got), key=str):
        problems.append(f"missing response: status {s}, error_code {c}")
    for s, c in sorted(set(got) - want, key=str):
        problems.append(f"response not in the code: status {s}, error_code {c}")
    if not any(p["required"] and p["in"] == "query" for p in ({**p, "in": w["in"]} for p in spec["params"] for w in route["params"] if w["name"] == p["name"])) and not route.get("request_type"):
        for r in spec["responses"]:
            if r["status"] == 400 and re.search(r"\b(missing|omitted|absent|not provided|not given|not set)\b", r["when"], re.I):
                problems.append(f"{r['error_code'] or 400}: no parameter of this route can cause an error by being missing, but when says: {r['when']!r}")
    if len(got) != len(set(got)):
        problems.append("the same status and error_code appear more than once in responses")
    text = squash(source)
    for kind, items in (("param", spec["params"]), ("response", spec["responses"])):
        for i in items:
            if not real_quote(i["evidence"], text):
                problems.append(f"evidence for {kind} {i.get('name') or i.get('error_code') or i.get('status')} is not in the source: {i['evidence'][:100]!r}")
    return problems


def check_swagger(facts, swagger) -> list:
    """The generated file must list the same routes, params, statuses and fields as the code."""
    problems = []
    want = {(r["path"], r["method"].lower()): r for r in facts["routes"]}
    got = {(p, m): op for p, ms in swagger.get("paths", {}).items() for m, op in ms.items()}
    if set(want) != set(got):
        problems.append(f"routes differ: code has {sorted(want)}, swagger has {sorted(got)}")
    for key in set(want) & set(got):
        r, op = want[key], got[key]
        a, b = {(p["name"], p["in"]) for p in r["params"]}, {(p["name"], p["in"]) for p in op.get("parameters", [])}
        if a != b:
            problems.append(f"{r['id']}: params differ: code {sorted(a)}, swagger {sorted(b)}")
        a, b = {str(x["status"]) for x in r["responses"] + facts["global_responses"]}, set(op["responses"])
        if a != b:
            problems.append(f"{r['id']}: statuses differ: code {sorted(a)}, swagger {sorted(b)}")
    for name, d in swagger.get("definitions", {}).items():
        s = facts["schemas"].get(name)
        if s is None:
            problems.append(f"definition {name} is not a response type in the code")
        elif set(d.get("properties", {})) != set(s["properties"]):
            problems.append(f"definition {name}: fields differ: code {sorted(s['properties'])}, swagger {sorted(d.get('properties', {}))}")
    return problems

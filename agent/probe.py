"""Starts the real service and checks every claim in the specs against it."""
import json
import os
import re
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import jsonschema

BIG = 1_000_000
BOGUS = "zzz-invalid"
MAX_TRIES = 200  # constants from the code tried as parameter values


class Service:
    def __init__(self, binary: Path, port_env: str):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        env = {"PATH": os.environ.get("PATH", ""), port_env: str(self.port)}
        self.proc = subprocess.Popen([str(binary)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def __enter__(self):
        for _ in range(100):
            if self.proc.poll() is not None:
                raise RuntimeError(f"the service exited with {self.proc.returncode} at start-up")
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return self
            except OSError:
                time.sleep(0.1)
        self.__exit__()
        raise RuntimeError("the service did not open its port within 10 seconds; check SERVICE_PORT_ENV")

    def __exit__(self, *_):
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def call(self, path, method="GET") -> dict:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                status, headers, raw = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            status, headers, raw = e.code, e.headers, e.read()
        text = raw.decode(errors="replace")
        try:
            body = json.loads(text)
        except ValueError:
            body = None
        return {"request": f"{method} {path}", "status": status, "type": headers.get("Content-Type", ""), "json": body, "text": text}


def strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from strings(x)


def error_code(resp, codes):
    return next((s for s in strings(resp["json"]) if s in codes), None) if resp["status"] >= 400 else None


def fill(path, values):
    return re.sub(r"\{(\w+)\}", lambda m: urllib.parse.quote(str(values[m[1]]), safe=""), path)


def find_path_values(svc, routes, route):
    """Find a real id by reading links returned by routes that need no path value."""
    names = re.findall(r"\{(\w+)\}", route["path"])
    if not names:
        return {}
    pattern = re.compile("^" + re.sub(r"\\\{(\w+)\\\}", r"(?P<\1>[^/]+)", re.escape(route["path"])) + "$")
    for r in routes:
        if r["method"] == "GET" and "{" not in r["path"]:
            for s in strings(svc.call(r["path"])["json"]):
                if m := pattern.match(s):
                    return m.groupdict()
    for guess in ("1", "2", "3"):
        values = {n: guess for n in names}
        if svc.call(fill(route["path"], values))["status"] < 400:
            return values
    return None


def check_body(resp, schema, root, problems, label):
    try:
        jsonschema.Draft4Validator({**schema, **root}).validate(resp["json"])
    except jsonschema.ValidationError as e:
        problems.append(f"{resp['request']}: the body does not match the {label} at {'/'.join(map(str, e.absolute_path)) or 'top level'}: {e.message[:200]}")


def special_cases(route, spec, values, get):
    """What really happens with left out, empty, odd and several wrong values. Plain facts for the docs, the writer and the judge."""
    out, wrong = [], []
    params = {p["name"]: p for p in spec["params"]}

    def note(case, v, query):
        r = get(v, query)
        out.append({"case": case, "request": r["request"], "status": r["status"], "code": r["code"]})
        return r
    for p in route["params"]:
        name = p["name"]
        if p["in"] == "path":
            wrong.append((name, f"`{name}` is malformed", {name: BOGUS}, {}))
            if note(f"`{name}` is well formed but unknown", {**values, name: BIG}, {})["status"] >= 400:
                wrong.append((name, f"`{name}` is unknown", {name: BIG}, {}))
        elif p["in"] == "query":
            note(f"`{name}` is left out", values, {})
            note(f"`{name}` is empty", values, {name: ""})
            if note(f"`{name}` is invalid", values, {name: BOGUS})["status"] >= 400:
                wrong.append((name, f"`{name}` is invalid", {}, {name: BOGUS}))
            if params[name]["enum"]:
                v = params[name]["enum"][-1]
                note(f"`{name}` is in the other letter case", values, {name: v.swapcase()})
                note(f"`{name}` has spaces around it", values, {name: f" {v} "})
            for bound, step in (("minimum", -1), ("maximum", 1)):
                if params[name][bound] is not None:
                    note(f"`{name}` is one {'below the minimum' if step < 0 else 'above the maximum'}", values, {name: params[name][bound] + step})
    for i, a in enumerate(wrong):
        for b in wrong[i + 1:]:
            if a[0] != b[0] and len(out) < 30:
                note(f"{a[1]} and {b[1]}", {**values, **a[2], **b[2]}, {**a[3], **b[3]})
    return out


def default_doubt(name, s, route, base, send):
    """A default shows itself: one value gives the same answer as leaving the parameter out, another value does not."""
    tries = [*s["enum"], *[v for v in (s["minimum"], s["maximum"]) if v is not None]]
    if s["type"] == "boolean":
        tries += ["true", "false"]
    elif not s["enum"]:
        number = re.compile(r"-?\d+(\.\d+)?")
        tries += [v for v in route.get("constants", [])[:MAX_TRIES] if s["type"] == "string" or number.fullmatch(v)]
    answers = [(v, r) for v in dict.fromkeys(map(str, tries)) if (r := send(v))["status"] < 400]
    same = [v for v, r in answers if r["json"] == base["json"] and r["text"] == base["text"]]
    if not same or len(same) == len(answers):
        return []
    return [f"{name} has no default, but leaving it out gives the same answer as {' or '.join(f'{name}={v}' for v in same[:3])}. Set default if the code uses one; keep null if it does not"]


def probe_route(svc, facts, route, spec, swagger):
    """Returns (problems, warnings, examples, special cases, doubts).

    A doubt is a likely mistake that the service alone cannot prove."""
    problems, warnings, seen, examples, doubts = [], [], set(), [], []
    if route["method"] != "GET":
        return [], [f"{route['id']}: not probed, only GET routes are safe to call"], [], [], []
    codes = {(r.get("consts") or {}).get("code") for r in route["responses"] + facts["global_responses"]} - {None}
    declared = {(r["status"], r["error_code"]) for r in spec["responses"]} | {(r["status"], (r.get("consts") or {}).get("code")) for r in facts["global_responses"]}
    types = {(r["status"], (r.get("consts") or {}).get("code")): r.get("body_schema") for r in route["responses"] + facts["global_responses"]}
    operation = swagger["paths"][route["path"]][route["method"].lower()]
    schemas = {"schemas": facts["schemas"]}

    def get(values, query=None):
        # A space as %20, not +. The docs once said that "+HUF+" is accepted.
        url = fill(route["path"], values) + ("?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote) if query else "")
        r = svc.call(url)
        r["code"] = error_code(r, codes)
        key = (r["status"], r["code"])
        if key not in seen:
            seen.add(key)
            examples.append({"request": r["request"], "status": r["status"], "code": r["code"], "body": r["json"]})
            if key not in declared:
                problems.append(f"{r['request']} returned {r['status']} {r['code'] or ''}, which the spec does not list")
        if types.get(key):
            check_body(r, types[key], schemas, problems, "Go response type")
        sw = operation["responses"].get(str(r["status"]), {}).get("schema")
        if sw and types.get(key, True) is not None:  # plain text has no JSON to check
            check_body(r, sw, {"definitions": swagger.get("definitions", {})}, problems, "swagger schema")
        return r

    values = find_path_values(svc, facts["routes"], route)
    if values is None:
        return [], [f"{route['id']}: not probed, no working path value found"], [], [], []
    base = get(values)
    if base["status"] >= 400:
        return [f"{base['request']} should succeed but returned {base['status']}"], warnings, examples, [], []
    params = {p["name"]: p for p in spec["params"]}

    for p in route["params"]:
        s, name = params[p["name"]], p["name"]
        if p["in"] == "header":
            warnings.append(f"{route['id']}: header {name} is not probed")
            continue
        send = (lambda v: get({**values, name: v})) if p["in"] == "path" else (lambda v: get(values, {name: v}))
        bogus = send(BOGUS)
        refusal = (bogus["status"], bogus["code"])
        refuses = bogus["status"] >= 400
        refused = lambda r: refuses and (r["status"], r["code"]) == refusal
        if p["in"] == "query" and s["required"]:
            if base["status"] < 400:
                problems.append(f"{name} is marked required, but {base['request']} works without it")
        if p["in"] == "path" and not s["required"]:
            problems.append(f"path parameter {name} must be required")
        if p["in"] == "query" and s["default"] is not None:
            r = send(s["default"])
            if r["json"] != base["json"]:
                problems.append(f"default {s['default']} for {name} is wrong: sending it gives a different answer than leaving {name} out")
        if p["in"] == "query" and s["default"] is None and not s["required"]:
            doubts += default_doubt(name, s, route, base, send)
        if s["enum"]:
            if refuses:
                listed = {v.strip().lower() for v in s["enum"]}
                for v in (v for v in route.get("constants", [])[:MAX_TRIES] if v.lower() not in listed):
                    if send(v)["status"] < 400:
                        problems.append(f"{name}={v} is accepted, but {v} is not in the allowed values")
            if not refuses:
                problems.append(f"{name} lists allowed values, but {bogus['request']} was accepted")
            for v in s["enum"]:
                if refused(send(v)) or (p["in"] == "query" and send(v)["status"] >= 400):
                    problems.append(f"allowed value {v} for {name} was refused")
        if s["type"] in ("integer", "number"):
            if not refuses:
                problems.append(f"{name} is typed {s['type']}, but {bogus['request']} was accepted")
            lo, hi = s["minimum"], s["maximum"]
            if lo is not None:
                if refused(send(lo)):
                    problems.append(f"minimum {lo} for {name} was refused")
                if not refused(send(lo - 1)):
                    problems.append(f"{name}={lo - 1} is below the declared minimum {lo} but was accepted")
            elif refused(send(-BIG)):
                problems.append(f"{name}={-BIG} was refused, so a minimum exists but none is declared")
            if hi is not None:
                if refused(send(hi)):
                    problems.append(f"maximum {hi} for {name} was refused")
                if not refused(send(hi + 1)):
                    problems.append(f"{name}={hi + 1} is above the declared maximum {hi} but was accepted")
            elif refused(send(BIG)):
                problems.append(f"{name}={BIG} was refused, so a maximum exists but none is declared")
        elif s["type"] == "string" and refuses and not s["enum"] and p["in"] == "query":
            problems.append(f"{bogus['request']} was refused, so {name} has allowed values or a stricter type, but the spec gives none")
    cases = special_cases(route, spec, values, get) if route["params"] else []
    for status, code in sorted(declared - seen, key=str):
        warnings.append(f"{route['id']}: {status} {code or ''} is in the code but no probe could trigger it")
    return problems, warnings, examples, cases, doubts


def probe_router(svc, routes):
    """What the server itself answers when no handler matches."""
    out = [svc.call("/no-such-path")]
    if routes:
        out.append(svc.call(re.sub(r"\{\w+\}", "1", routes[-1]["path"]), method="POST"))
    return [{"request": r["request"], "status": r["status"], "type": r["type"], "text": r["text"].strip()[:200]} for r in out]


def probe_head(svc, routes):
    """Go also answers HEAD on a GET route. Nobody sees that in the code, so we ask the service."""
    out = []
    for route in routes:
        values = find_path_values(svc, routes, route)
        if values is not None:
            r = svc.call(fill(route["path"], values), method="HEAD")
            out.append({"route": route["id"], "request": r["request"], "status": r["status"]})
    return out


def probe_all(binary, port_env, facts, specs, swagger):
    """Returns (problems by route, warnings, what was observed, doubts by route)."""
    problems, warnings, examples, cases, doubts = {}, [], {}, {}, {}
    with Service(binary, port_env) as svc:
        gets = [r for r in facts["routes"] if r["method"] == "GET"]
        router, head = probe_router(svc, gets), probe_head(svc, gets)
        for r in facts["routes"]:
            p, w, e, c, d = probe_route(svc, facts, r, specs[r["id"]], swagger)
            if p:
                problems[r["id"]] = list(dict.fromkeys(p))
            if d:
                doubts[r["id"]] = d
            warnings += w
            examples[r["id"]], cases[r["id"]] = e, c
    return problems, warnings, {"examples": examples, "cases": cases, "router": router, "head": head}, doubts

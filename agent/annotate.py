"""Turns endpoint specs into swag comments. Plain code: the model never edits Go files."""
import json
import re


def one_line(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).replace('"', "'").strip()


def sentence(s) -> str:
    s = one_line(s)
    return s if not s or s[-1] in ".!?" else s + "."


def status_groups(route: dict, spec: dict, global_responses: list) -> list:
    """One entry per status: body type, known error codes and when each happens."""
    when = {(r["status"], r["error_code"]): sentence(r["when"]) for r in spec["responses"]}
    groups = {}
    for r in route["responses"] + global_responses:
        code = (r.get("consts") or {}).get("code")
        g = groups.setdefault(r["status"], {"status": r["status"], "type": r.get("body_type", ""), "codes": {}, "when": ""})
        if code is None:
            g["when"] = when.get((r["status"], None), "")
        elif code not in g["codes"]:
            fallback = "An unexpected error or panic in the service." if r in global_responses else ""
            g["codes"][code] = when.get((r["status"], code)) or fallback
    return [groups[s] for s in sorted(groups)]


def operation_comment(route: dict, spec: dict, facts: dict, package: str) -> list:
    def body(t):
        if t == "text/plain":
            return "{string} string"
        if t.startswith(("map[", "struct{", "interface", "any")):
            return "{object} object"
        kind = "{array}" if t.startswith("[]") else "{object}"
        t = t.removeprefix("[]").removeprefix("*")
        return kind + " " + t.removeprefix(package + ".")
    name = route["handler"].split("#")[1].split(".")[-1]
    types = {r.get("body_type") for r in route["responses"]}
    out = [f"{name} serves {route['id']}.", "", f"@Summary {one_line(spec['summary'])}", f"@Description {sentence(spec['description'])}", "@Produce " + ("json,plain" if "text/plain" in types else "json")]
    for p in route["params"]:
        s = next(x for x in spec["params"] if x["name"] == p["name"])
        kind = {"integer": "int", "number": "number", "boolean": "bool"}.get(s["type"], "string")
        attrs = ""
        if s["enum"]:
            attrs += f" Enums({', '.join(s['enum'])})"
        if s["minimum"] is not None:
            attrs += f" minimum({s['minimum']})"
        if s["maximum"] is not None:
            attrs += f" maximum({s['maximum']})"
        if s["default"] is not None:
            attrs += f" default({s['default']})"
        out.append(f"@Param {p['name']} {p['in']} {kind} {str(s['required']).lower()} \"{sentence(s['description'])}\"{attrs}")
    codes = {}
    for g in status_groups(route, spec, facts["global_responses"]):
        tag = "@Success" if g["status"] < 400 else "@Failure"
        text = " ".join(f"{c}: {w}" for c, w in g["codes"].items()) or g["when"] or "Success."
        out.append(f"{tag} {g['status']} {body(g['type']) + ' ' if g['type'] else ''}\"{one_line(text)}\"")
        if g["codes"]:
            codes[str(g["status"])] = list(g["codes"])
    if codes:
        out.append("@x-error-codes " + json.dumps(codes))
    variants = {f["json"]: f["variants"] for f in facts["fields"] if f.get("variants") and f["type"] in {r.get("body_type", "").removeprefix("[]") for r in route["responses"]}}
    if variants:  # Swagger 2.0 has no oneOf, so the exact shapes go in an extension
        out.append("@x-field-variants " + json.dumps({k: {v: inline(facts["schemas"][v], facts["schemas"]) for v in vs} for k, vs in variants.items()}))
    out.append(f"@Router {route['path']} [{route['method'].lower()}]")
    return out


def inline(schema, schemas):
    if isinstance(schema, dict):
        if "$ref" in schema:
            return inline(schemas[schema["$ref"].split("/")[-1]], schemas)
        return {k: inline(v, schemas) for k, v in schema.items()}
    return [inline(v, schemas) for v in schema] if isinstance(schema, list) else schema


def field_comment(f: dict):
    if f.get("variants"):
        return "Shape depends on the product: " + ", ".join(f["variants"]) + "."
    parts = []
    if f.get("enum"):
        parts.append("One of: " + ", ".join(f["enum"]) + ".")
    if f.get("optional"):
        parts.append("Left out of the JSON when empty.")
    return " ".join(parts)


def additions(facts: dict, specs: dict, title: str, description: str) -> list:
    sym, out = facts["symbols"], []
    main = sym[facts["main_file"] + "#main"]
    out.append({"kind": "block", "file": main["file"], "line": main["decl"], "text": [
        f"@title {title}", "@version unversioned", f"@description {sentence(description)}", "@BasePath /"]})
    for r in facts["routes"]:
        s = sym[r["handler"]]
        out.append({"kind": "block", "file": s["file"], "line": s["decl"], "text": operation_comment(r, specs[r["id"]], facts, s["package"])})
    for f in facts["fields"]:
        c = field_comment(f)
        if c:
            out.append({"kind": "trailing", "file": f["file"], "line": f["line"], "text": c})
    return out

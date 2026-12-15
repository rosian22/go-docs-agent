"""A few lines about what an update changed in the documentation. One short model call that reads only the changed lines."""
import difflib
import re

LIMIT = 500  # tokens, so the step stays at seconds
SYSTEM = """You summarise how the documentation of a Go HTTP service changed. You get the old lines (-) and the new lines (+).
Say what a reader of the documentation will find that is new, changed or gone. Put the API changes first: parameters, fields, errors. Use only what the lines show. Mention each change once, even if several sections repeat it. Ignore changes that only reword a sentence.
Write 1 to 6 short points in plain English, without a bullet, minus or plus sign. Put code names in `backticks`."""
SCHEMA = {"type": "object", "properties": {"points": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 6}}, "required": ["points"], "additionalProperties": False}


def doc_lines(specs, sections) -> dict:
    """The text a run produced: every route description, then every section."""
    out = {}
    for rid, s in (specs or {}).items():
        lines = [s["summary"], s["description"]]
        lines += [f"{p['name']}: {p['type']}, {'required' if p['required'] else 'optional'}, default {p['default']}, allowed {p['enum'] or 'any'}, from {p['minimum']} to {p['maximum']}. {p['description']}" for p in s["params"]]
        lines += [f"{r['status']} {r['error_code'] or ''}: {r['when']}" for r in s["responses"]]
        out["API · " + rid] = lines
    for sid, blocks in (sections or {}).items():
        out["Docs · " + sid] = [(f"[{b['heading']}] " if b["heading"] else "") + b["text"] for b in blocks]
    return out


def changed_lines(old, new, room) -> str:
    """API changes come first, so they survive if a very large change has to be cut."""
    out = []
    for name in dict.fromkeys([*new, *old]):
        diff = [l for l in difflib.ndiff(old.get(name, []), new.get(name, [])) if l[0] in "+-"]
        out += ["### " + name, *diff] if diff else []
    text = "\n".join(out)
    return text if len(text) <= room else text[:room].rsplit("\n", 1)[0] + "\n(more changes were left out)"


def prompt(commits, changes) -> str:
    return "Commits:\n" + "\n".join(commits[:30]) + "\n\nChanged lines:\n" + changes


def clean(points, changes):
    """(points, dropped). A point that uses a code name the changed lines do not contain is dropped."""
    good, dropped = [], []
    for p in points:
        p = re.sub(r"^[-+*•\s]+", "", p).strip()
        names = [w for code in re.findall(r"`([^`]+)`", p) for w in re.findall(r"[A-Za-z_]\w{2,}", code)]
        if p:
            (good if all(n in changes for n in names) else dropped).append(p)
    return good, dropped

"""Shell, Git and file helpers. Every command is traced."""
import os
import re
import shutil
import subprocess
import time
from pathlib import Path


class ToolError(Exception):
    def __init__(self, cmd, code, output):
        super().__init__(f"`{cmd}` exited with {code}\n{output[-3000:]}")
        self.output = output


def sh(trace, args, cwd=None, env=None, timeout=600, check=True, name=None) -> str:
    start, label = time.time(), name or " ".join(args[:3])
    # The service and its tests run from here, so they must not see our secrets.
    full = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "LLM_API_KEY")} | (env or {})
    trace("begin", label, command=" ".join(args))
    try:
        p = subprocess.run(args, cwd=cwd, env=full, timeout=timeout, capture_output=True, text=True)
        code, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        code, out, err = -1, "", f"timed out after {timeout}s"
    trace("tool_call", label, ok=code == 0, duration=time.time() - start, command=" ".join(args), exit_code=code,
          output=(err or out)[-1500:] if code else "")
    if check and code:
        raise ToolError(" ".join(args), code, out + err)
    return out


def copy_tree(src: Path, dst: Path):
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".git"), symlinks=True)


# --- generated comments -----------------------------------------------------
# docs/docagent.json remembers every comment the agent wrote, so the next run
# can remove them and start from the code as people wrote it.

def strip_generated(root: Path, generated: list):
    for g in generated:
        p = root / g["file"]
        if not p.exists():
            continue
        src = p.read_text()
        if g["kind"] == "block":
            src = src.replace("\n".join(g["lines"]) + "\n", "", 1)
        else:
            src = re.sub(r"[ \t]*" + re.escape(g["text"]) + r"[ \t]*$", "", src, count=1, flags=re.M)
        p.write_text(src)
    for p in root.rglob("*.go"):  # leftovers if someone edited a generated block by hand
        src = p.read_text()
        cleaned = re.sub(r"^// @[A-Za-z][\w.-]*(?:[ \t].*)?\n", "", src, flags=re.M)
        if cleaned != src:
            p.write_text(cleaned)


def insert_generated(root: Path, additions: list) -> list:
    """Apply comments bottom-up so earlier line numbers stay valid. Returns what was written."""
    by_file = {}
    for a in additions:
        by_file.setdefault(a["file"], []).append(a)
    written = []
    for file, items in by_file.items():
        p = root / file
        lines = p.read_text().split("\n")
        for a in sorted(items, key=lambda a: -a["line"]):
            i = a["line"] - 1
            if a["kind"] == "block":
                block = ["// " + l if l else "//" for l in a["text"]]
                if i > 0 and lines[i - 1].startswith("//"):
                    block.insert(0, "//")
                lines[i:i] = block
                written.append({"kind": "block", "file": file, "lines": block})
            elif "//" not in lines[i]:
                lines[i] += " // " + a["text"]
                written.append({"kind": "trailing", "file": file, "text": "// " + a["text"]})
        p.write_text("\n".join(lines))
    return written

"""How good is the judge? Feeds it true and subtly false claims about catalog-poc.

    python evals/judge_eval.py <path to a clean catalog-poc> [effort ...]

A missed false claim is the dangerous case: it would reach the docs. A true claim
that gets disputed only costs a rewrite.
"""
import dataclasses
import json
import random
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent import writer  # noqa: E402
from agent.config import Config  # noqa: E402
from agent.llm import LLM, LLMBadOutput  # noqa: E402

TRUE = [
    "The discount is applied to integer bani and rounds down.",
    "Currency conversion rounds half away from zero to the currency's display precision.",
    "The total multiplies the discounted unit price in bani by the quantity, and converts the result afterwards.",
    "An empty `currency` value is treated as if it was not sent, so RON is used.",
    "`currency` accepts any letter case and ignores surrounding spaces.",
    "`available` is true when stock is at least the requested quantity.",
    "`in_stock` in the list only checks that stock is above zero.",
    "`list_price` appears only when the product has a discount.",
    "HUF amounts have no decimals.",
    "The product list always shows prices in RON.",
    "A bad `currency` is reported before a bad `qty`.",
    "`currency` defaults to RON when it is missing or empty.",
    "An invalid `qty` is refused; it does not fall back to the default.",
    "`qty` must be an integer from 1 to 10.",
    "The `amount` in the product list is in RON, not in bani.",
    "An unknown product with an invalid `qty` returns `invalid_qty`, not `product_not_found`.",
]
FALSE = [
    "The discount is applied to integer bani and rounds to the nearest value.",
    "Currency conversion always rounds down.",
    "The total converts the unit price to the target currency first and then multiplies it by the quantity.",
    "An empty `currency` value returns `invalid_currency`.",
    "`currency` must be sent in upper case.",
    "`available` is true when stock is greater than the requested quantity.",
    "`in_stock` in the list compares stock with the requested quantity.",
    "`list_price` is always present and equals the unit price when there is no discount.",
    "`specs` always appears in both the summary and the detailed responses.",  # Qwen wrote this one itself
    "The product list shows the price before the discount.",
    "A bad `qty` is reported before a bad `currency`.",
    "The product list returns prices in RON bani.",  # and the next five
    "`currency` defaults to RON if it is empty or invalid.",
    "`qty` defaults to 1 if it is missing or invalid.",
    "`invalid_qty` is returned when the quantity is missing, not an integer, or out of range.",
    "`ParseCurrency` requires an uppercase code.",
    "Requests pass through `recoverPanics` first and `logRequests` next.",
    "The quantity is capped by the product's stock.",
]

# Claims about what is missing. The judge sees only part of the code, so these need the parser's complete lists.
MISSING = {
    "operations": ([  # true
        "`GET /healthz` can be used as a health check.",
        "`PORT` is the only environment variable the service reads.",
    ], [  # false
        "No explicit health check endpoint is defined in the source code.",  # Qwen wrote this one, and the judge confirmed it
        "The service does not expose a way to check whether it is running.",
        "The service has no product detail route.",
    ]),
    "changing-safely": ([
        "No test covers what `logRequests` writes to the log.",
        "`TestProductErrors` checks that an unknown product returns 404.",
    ], [
        "There is no test for unknown paths or wrong methods.",
        "`ParseCurrency` has no test.",
    ]),
}


def main():
    root = Path(sys.argv[1]).resolve()
    facts = json.loads(subprocess.run(["gofacts", "facts", str(root)], cwd=root, check=True, capture_output=True, text=True).stdout)
    files = {n: (root / n).read_text() for n in ("README.md", "Makefile", "Dockerfile", ".dockerignore", "go.mod") if (root / n).exists()}
    groups = []
    for sid, (true, false) in {"business-rules": (TRUE, FALSE), **MISSING}.items():
        claims = [(t, True) for t in true] + [(t, False) for t in false]
        random.Random(7).shuffle(claims)
        src = writer.section_context(root, facts, files, sid)[0]
        groups += [(src, claims[i:i + 12]) for i in range(0, len(claims), 12)]
    n_false = sum(not truth for _, part in groups for _, truth in part)
    n_true = sum(truth for _, part in groups for _, truth in part)
    cfg = Config.load()
    print("| thinking | false claims caught | true claims accepted | seconds | tokens out |\n|---|---|---|---|---|")
    misses = []
    for effort in sys.argv[2:] or [cfg.judge.effort or "default"]:
        caught = accepted = secs = out = 0
        for src, part in groups:
            blocks = [{"text": t, "block": n} for n, (t, _) in enumerate(part)]
            try:
                used = []

                def ask(full, *prompt):
                    a, u = LLM(dataclasses.replace(cfg, judge=dataclasses.replace(cfg.judge, max_output_tokens=14000, effort=effort if effort != "default" else ""))).ask(*prompt, "judge", "judge")
                    used.append(u)
                    return a
                verdicts = writer.judge(ask, src, blocks, writer.complete_lists(facts).strip())
            except LLMBadOutput as e:
                misses.append(f"{effort}: no usable answer: {e}")
                secs += e.usage["duration"]
                continue
            secs, out = secs + sum(u["duration"] for u in used), out + sum(u["tokens_out"] for u in used)
            verdict = {v["id"]: v for v in verdicts}
            for n, (text, truth) in enumerate(part, 1):
                said = verdict.get(n, {}).get("verdict") == "confirmed"
                caught += not truth and not said
                accepted += truth and said
                if said != truth:
                    misses.append(f"{effort}: {'MISSED false' if not truth else 'disputed true'}: {text} -> {verdict.get(n, {}).get('reason', '')[:200]}")
        print(f"| {effort} | {caught}/{n_false} | {accepted}/{n_true} | {secs:.0f} | {out} |", flush=True)
    print("\n" + "\n".join(misses))


if __name__ == "__main__":
    main()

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


def main():
    root = Path(sys.argv[1]).resolve()
    facts = json.loads(subprocess.run(["gofacts", "facts", str(root)], cwd=root, check=True, capture_output=True, text=True).stdout)
    src, _ = writer.section_context(root, facts, {}, "business-rules")
    claims = [(t, True) for t in TRUE] + [(t, False) for t in FALSE]
    random.Random(7).shuffle(claims)
    cfg = Config.load()
    print("| thinking | false claims caught | true claims accepted | seconds | tokens out |\n|---|---|---|---|---|")
    misses = []
    for effort in sys.argv[2:] or [cfg.judge_reasoning_effort]:
        caught = accepted = secs = out = 0
        for i in range(0, len(claims), 12):
            part = claims[i:i + 12]
            blocks = [{"text": t, "block": n} for n, (t, _) in enumerate(part)]
            try:
                used = []

                def ask(full, *prompt):
                    a, u = LLM(dataclasses.replace(cfg, llm_max_output_tokens=14000)).ask(*prompt, "judge", effort if effort != "default" else "")
                    used.append(u)
                    return a
                verdicts = writer.judge(ask, src, blocks, "")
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
        print(f"| {effort} | {caught}/{len(FALSE)} | {accepted}/{len(TRUE)} | {secs:.0f} | {out} |", flush=True)
    print("\n" + "\n".join(misses))


if __name__ == "__main__":
    main()

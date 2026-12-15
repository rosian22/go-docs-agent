# Example run

Run `20261215-221513` documented [catalog-poc](https://github.com/mihai-iorga-emag/catalog-poc) at `0538694` from scratch, with Claude Haiku 5.5 for all roles: 1 min 54 s, 26 model calls, 2 retries, 2.4 cents. Nothing was edited by hand.

| File | What it shows |
|---|---|
| [summary.md](20261215-221513/summary.md) | Every step with its time, tokens, cost and result |
| [trace.jsonl](20261215-221513/trace.jsonl) | Every step, model call, command, check and retry, one JSON object per line |
| [llm/](20261215-221513/llm) | The full prompt and answer of every model call |

Start with the summary. To see only what was sent back and why:

```sh
jq -c 'select(.type == "retry") | {name, problems}' examples/20261215-221513/trace.jsonl
```

One statement could not be verified after two tries, so the agent removed it. Reading all 133 remaining sentences against the code, 1 is wrong and 4 are imprecise. See "Known limitations" in [DESIGN.md](../DESIGN.md).

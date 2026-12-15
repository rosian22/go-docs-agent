# Design

## The flow

A fixed pipeline with three narrow model roles, not a free-roaming agent. The work is known in advance, so plain code decides what happens next. The model does only what needs judgement: explain code, and check explanations. On an update, one extra short call summarises what changed in the docs, about 10 seconds. Diagrams: [docs/architecture.md](docs/architecture.md).

```
clone > facts > changes > ANALYST > annotations + swag > spec checks > WRITER > doc checks > JUDGE > assemble > gates > summary > PR
                             ^______________________________|            ^___________|__________|
                             ^_________________________________________________________|
```

| Role | Job | Tools |
|---|---|---|
| Analyst | Per route: defaults, limits, allowed values, what causes each error | none, answers in a strict JSON schema |
| Writer | Per section: short statements, each citing code | none, same |
| Judge | Per route and section: is each statement true? Must point to the code that proves it | none, same |

Each role can use its own model: local, OpenAI or Anthropic.

The roles have no tools on purpose. Code gathers the context and applies the answers, so each call is small, repeatable and easy to trace. The tools belong to the pipeline: a Go type-checker program (`gofacts`), `swag`, `go`, `git` and an HTTP prober.

**Stop conditions:** 2 retries per route, per section and for the judge. A route that still contradicts the code stops the run and nothing is published. A statement that still fails a check by code is removed. Claims the judge still disputes are listed in the pull request.

**State:** every step is saved in SQLite in the same transaction as the move to the next state. After a crash, only the interrupted step runs again.

## Context strategy

- **Analyst:** one route's facts and only the functions, types and constants its handler reaches. About 500 to 2,600 tokens.
- **Writer:** the code relevant to one section, selected by rules, plus a list of things it must mention. On an update it also gets the existing text and the diff, and returns only edits. That keeps unchanged text unchanged. The analyst does the same for a changed route.
- **Judge:** single sentences, the same code and the live answers, but not the citations, so it cannot simply agree with them. Sentences confirmed in an earlier run are skipped while they and the code they cite are unchanged.
- **Retries:** the previous answer and the exact failed checks.

## Verification

| Checked by code (decides) | Judged by the model (advises) |
|---|---|
| Go code identical apart from comments: syntax trees compared, plus struct tags and `//go:` lines | Whether each statement matches the code it describes |
| `go build`, `go vet`, `go test` | |
| Routes, params, statuses, error codes and fields in the swagger equal the code | |
| Defaults, limits and allowed values, tested on the running service, including one below and one above each limit. Constants from the code are tried too, to find a forgotten value or default | |
| Every answer of the service matches both the swagger and the Go types | |
| Docs: citations exist; numbers and code names appear in the cited code; required topics are covered; links work | |

Writer and judge are the same model, so agreement is not proof. Three things make the judge useful anyway:

- A "supported" verdict counts only with a real line or quote from the code.
- It judges one sentence at a time and sees what the running service really answered. Our first version judged whole paragraphs, and reading its output by hand we found three false half-sentences it had accepted, such as "defaults to RON if empty *or invalid*".
- We measure it. On 43 claims about catalog-poc it caught 23 of 23 false ones, including those it had missed, and accepted 18 of 20 true ones (`evals/judge_eval.py`).

The judge was also the slowest part, 57% of a full run. It now does a quick check with only a line number per sentence, and a full check with quote and reason only where the quick one has a doubt.

## Decisions

- **Python, no agent framework.** The flow is a fixed graph of 13 states. A framework would hide the two things that matter here: the transitions and the trace.
- **A small Go program for facts.** Go's own type checker follows `writeError()` wrappers, `Specs: p.Specs` copies and constants. Regular expressions or the model would guess.
- **A local model (Qwen3.6 35B A3B, 4-bit).** Good enough because the checks are strict. Thinking is off: it was 3 to 7 times slower and no more accurate in a small comparison (one route, one section and 24 judge claims).
- **Swagger 2.0 with swag v1**, the stable release. It has no `oneOf`, so the three shapes of `specs` are in an `x-field-variants` extension and in the docs.
- **No extra route.** "Only comments changed" can be proven. Serving the spec would need a code change for little benefit in a POC.
- **Comments only, no struct tags.** `enums:` tags would be more standard, but tags are code. Allowed values are in field comments instead.
- **`docs/docagent.json`** stores the last documented commit, hashes and generated comments, so any machine can continue from the repo alone.

## Known limitations

- A wrong explanation with a valid citation is caught only by the judge, and its test is small: 43 claims, one service, and we tuned the judge on some of them. After one run the judge had confirmed every statement, but a separate review of all 190 sentences found 4 wrong and 7 imprecise: 94% fully right. The worst said there is no health check, because writer and judge were not shown the router. Both now get complete lists of routes, settings, error codes and tests. That fixed this one, and the next run scored 95%. The other three wrong sentences passed the judge again.
- An update is not fast yet. Small commits took 8 to 12 minutes with the local model, against 13 to 17 for a full run. One new query parameter took 11.5, because it touches most sections and the model answers one call at a time.
- The extractor knows `net/http` with constant route patterns and named handlers. Chi, Gin or generated routers need an adapter. API code it sees but cannot read, such as an inline handler or a status computed at run time, is listed in the pull request and in `docs/api.md`.
- Only GET routes are probed. Request bodies are extracted but their limits are not tested.
- Error codes are recognised by a helper parameter named `code`.
- If the fork and the original change the same lines, the run stops and asks for a manual merge.

## With one more week

- **Is it good, not just valid?** A question set a new engineer should be able to answer from the docs alone ("what does `qty=11` return?"), answered by a model that sees only the docs and scored against the running service. Plus a mutation set: 20 scripted code changes, measuring whether the docs follow.
- **500k-line monorepo:** facts per package with a cache, one run per service, package summaries as context instead of full source. Change detection already limits model calls to what changed.
- **Every merge request:** the checks by code run as a fast CI gate without a model. The agent runs after merge, or on request, and proposes the docs update.
- A second model as judge, OpenTelemetry export, and swag v2 (OpenAPI 3.1) once it is stable.

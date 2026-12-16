# Design

## The flow

A fixed pipeline with three narrow model roles, not a free-roaming agent. The work is known in advance, so plain code decides what happens next. The model only explains code and checks explanations. On an update, one extra short call summarises what changed. Diagrams: [docs/architecture.md](docs/architecture.md).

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

All three use Claude Haiku 5.5 by default. Each can use its own model: Anthropic, OpenAI or local.

The roles have no tools on purpose. Code gathers the context and applies the answers, so each call is small, repeatable and easy to trace. The tools belong to the pipeline: a Go type-checker program (`gofacts`), `swag`, `go`, `git` and an HTTP prober.

**Stop conditions:** 2 retries per route, per section and for the judge. A route that still contradicts the code stops the run and nothing is published. A statement that still fails a check by code is removed. Claims the judge still disputes are listed in the pull request.

**State:** every step is saved in SQLite in the same transaction as the move to the next state. After a crash, only the interrupted step runs again.

## Context strategy

- **Analyst:** one route's facts and only the functions, types and constants its handler reaches, also through interfaces.
- **Writer:** the code relevant to one section, selected by rules, plus a list of things it must mention. On an update it also gets the existing text and the diff, and returns only edits. The analyst does the same for a changed route.
- **Judge:** a quick check, then a full one with quote and reason where there is a doubt. It gets single sentences, the same code and the live answers, but not the citations, so it cannot simply agree with them. Sentences it confirmed before are skipped while they and their code are unchanged.
- **Retries:** the previous answer and the exact failed checks.

## Verification

| Checked by code (decides) | Judged by the model (advises) |
|---|---|
| Go code identical apart from comments: syntax trees compared, plus struct tags and `//go:` lines | Whether each statement matches the code it describes |
| `go build`, `go vet`, `go test` | |
| Routes, params, statuses, error codes and fields in the swagger equal the code | |
| Defaults, limits and allowed values, tested on the running service, including one below and one above each limit. Constants from the code are tried too, to find a forgotten value or default | |
| Every answer of the service matches both the swagger and the Go types | |
| Docs: citations exist; numbers and code names appear in the cited code; required topics are covered, including every call to another system; no claims about what the tests cover; links work | |

Writer and judge are the same model, so agreement is not proof. Three things make the judge useful anyway:

- A "supported" verdict counts only with a real line or quote from the code.
- It judges one sentence at a time and sees what the running service really answered. Judging whole paragraphs let false half-sentences through.
- We measure it. On 43 claims about catalog-poc, Haiku caught 22 of 23 false ones and accepted 17 of 20 true ones (`evals/judge_eval.py`). Real mistakes are harder: of 11 we found by reading one finished document, it caught 2. The checks by code carry the weight.

**What an update redoes** is decided by a hash of the code behind each route and page, not by the Swagger file. So a new outside service behind an unchanged API still updates the docs. We tested that twice: the diagram, addresses, timeouts and fallbacks were all picked up. Code that no page was written from is listed in the pull request.

## Decisions

- **Python, no agent framework.** The flow is a fixed graph of 13 states. A framework would hide the two things that matter here: the transitions and the trace.
- **A small Go program for facts.** Go's own type checker follows `writeError()` wrappers, `Specs: p.Specs` copies and constants. Regular expressions would guess.
- **Claude Haiku 5.5 as the default.** About 2 minutes and 3 cents per full run, and the most accurate of the cheap models we tried. A local Qwen3.6 35B is free and keeps the code on your network, but takes about 15 minutes and makes more mistakes. Thinking is off: slower, and no more accurate in a small test.
- **Swagger 2.0 with swag v1**, the stable release. It has no `oneOf`, so the three shapes of `specs` are in an `x-field-variants` extension and in the docs.
- **Comments only: no extra route, no struct tags.** "Only comments changed" can be proven. Serving the spec or adding `enums:` tags would change code, so allowed values are in field comments instead.
- **`docs/docagent.json`** stores the last documented commit, hashes and generated comments, so any machine can continue from the repo alone.

## Known limitations

- **The prose is not 100% right.** A wrong explanation with a valid citation is caught only by the judge, which misses most. Of the 133 sentences in the example run, 1 is wrong and 4 are imprecise: 96% fully right. The local model scored 93%. One strict reading of one run each, not an independent review. The usual mistake is too general: "errors use one JSON shape" forgets the router's own plain-text 404 and 405.
- The wording differs between runs. The facts and checks do not. An update can take as long as a full run when most pages use the changed code.
- With a cloud model, the source code goes to its provider. The service runs for real while it is tested. If it calls other systems, so do our probes.
- The extractor knows `net/http` with constant route patterns and named handlers. Chi, Gin or generated routers need an adapter. API code it sees but cannot read, such as an inline handler, is listed in the pull request and in `docs/api.md`. Only GET routes are probed; limits of request bodies are not tested.
- Error codes are recognised by a helper parameter named `code`. If the fork and the original change the same lines, a person has to merge.

## With one more week

- **Is it good, not just valid?** A question set a new engineer should be able to answer from the docs alone ("what does `qty=11` return?"), answered by a model that sees only the docs. Plus 20 scripted code changes, measuring whether the docs follow.
- **500k-line monorepo:** facts per package with a cache, one run per service, package summaries as context instead of full source.
- **Every merge request:** the checks by code run as a fast CI gate without a model. The agent runs after merge, or on request, and proposes the docs update.
- A second model as judge, OpenTelemetry export, and swag v2 (OpenAPI 3.1) once it is stable.

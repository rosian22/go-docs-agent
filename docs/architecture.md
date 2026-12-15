# Architecture

## The whole system

```mermaid
flowchart TB
  you["You<br/>./docagent and a web browser"]
  original[("Original repo<br/>read only")]
  fork[("Your fork")]
  llm["Language model servers, local or cloud<br/>each role can use its own"]
  env["local.env<br/>connections, settings, secrets"]

  subgraph host["Docker host"]
    subgraph container["Container: agent serve"]
      machine["State machine"]
      steps["Steps<br/>Go tools, checks, model calls"]
    end
    ui["Container: ui<br/>read-only web page, no secrets"]
    volume[("Volume /data<br/>agent.db, traces, workspaces")]
  end

  you -->|starts and watches| machine
  env --> container
  you -->|looks at runs| ui
  volume -->|read only| ui
  machine -->|runs one step at a time| steps
  machine <-->|state and trace| volume
  original -->|new commits| steps
  fork -->|clone| steps
  steps <-->|prompts and JSON answers| llm
  steps -->|docagent/* branch and pull request| fork
```

## One run

```mermaid
flowchart TB
  prepare["Clone the fork<br/>new commits? baseline build and tests"]
  extract["Extract facts<br/>Go type checker to facts.json"]
  detect["Detect changes<br/>which routes and sections are affected"]
  analyse["API analyst<br/>one call per route"]
  render["Render annotations<br/>swag comments, swag init"]
  spec{"Spec checks<br/>facts, swagger, live service"}
  write["Doc writer<br/>one call per section"]
  doc{"Doc checks<br/>citations, numbers, names, coverage"}
  judge{"Judge<br/>one call per route and section"}
  assemble["Assemble docs<br/>links, tables, diagrams, examples"]
  gates{"Final gates<br/>build, vet, test, code unchanged"}
  summary["Summarise what changed<br/>in the documentation"]
  publish["Commit and open PR"]
  stop(["Stop, nothing published"])
  idle(["Done, nothing to do"])

  prepare --> extract --> detect --> analyse --> render --> spec
  prepare -. no new commits .-> idle
  spec -- wrong, up to 2 times --> analyse
  spec -- still wrong --> stop
  spec -- correct --> write --> doc
  doc -- wrong, up to 2 times --> write
  doc -- still wrong: remove the statement --> judge
  doc -- correct --> judge
  judge -- section disputed, up to 2 times --> write
  judge -- route disputed, up to 2 times --> analyse
  judge --> assemble --> gates
  gates -- fail --> stop
  gates -- first run --> publish
  gates -- update --> summary --> publish

  classDef model fill:#EEEDFE,stroke:#534AB7,color:#26215C
  classDef check fill:#E1F5EE,stroke:#0F6E56,color:#04342C
  class analyse,write,judge,summary model
  class spec,doc,gates check
```

Purple steps call the model. Green steps decide. Everything else is plain code.

After the last retry:

- A route that still contradicts the code or the running service stops the run.
- A statement in the docs that fails a check by code is removed and listed in the pull request.
- A claim the judge still disputes is kept and listed in the pull request, for a person to decide.

Two kinds of mistakes came back with every model we tried, so code now handles them:

- **What the tests cover.** The models guessed, and the judge believed them. The writer no longer sees the test code and may not write about it. "Changing the service safely" ends with a list read from the test code: inputs, table cases and the conditions that fail the test. It also names error codes that no test file contains.
- **Other HTTP methods.** "Anything but `GET` returns 405" looks right in the code, but Go also answers `HEAD` on a `GET` route. The agent now sends `HEAD` and gives the answer to the writer and the judge. A sentence that forgets `HEAD` goes back to the writer.

A third kind we found by testing a change: **a new outside service behind the same API**. The Swagger file does not change, and a handler that calls the client through an interface looks almost the same. `gofacts` now lists every call that leaves the service (HTTP, database, network, email, programs, third-party libraries) and follows interfaces to the code behind them. The architecture page must explain each one, and code adds a table and an arrow in the diagram.

## What each step sees and does

| Step | Sees | Produces | Tools |
|---|---|---|---|
| Clone the fork | Fork, original repo, last result | Working copy, list of new commits | git, go |
| Extract facts | All Go code | `facts.json`: routes, params, error codes, JSON schemas, env vars, symbols, calls to other systems, and what each Go test tries | `gofacts` (our Go program) |
| Detect changes | Hash of the code behind each route and section | To-do list, and code that no page was written from | none |
| API analyst | One route: its facts and only the code it reaches | Summary, defaults, limits, allowed values, causes of errors | model |
| Render annotations | Facts and specs | swag comments, `swagger.json`, `swagger.yaml` | swag, gofmt, `gofacts guard` |
| Spec checks | Facts, specs, swagger, the running service | Problems per route, example answers, special cases such as an empty or wrong value, and how each `GET` route answers `HEAD` | go, HTTP |
| Doc writer | One section's brief, the code for it and the special cases | Short blocks of text, each citing code | model |
| Doc checks | Blocks, cited code, facts | Problems per section | none |
| Judge | Single sentences about one route or section, its code and the special cases, but not the citations | Supported or not, with the line that proves it. Where there is doubt, a second check with a quote and a reason | model |
| Assemble docs | Blocks, facts, recorded answers | Markdown files, with the list of real test cases | `gofacts` |
| Final gates | Clean code and result | Pass or fail | go, `gofacts guard` |
| Summarise the changes | Only on an update: the changed lines of the docs | Up to 6 points, for the pull request and the web page | model |
| Commit and open PR | Result | Branch, patch, pull request | git, GitHub API |

## How new commits are found

```mermaid
flowchart LR
  a{"Ask GitHub: commits newer than<br/>the last documented one?"}
  a -- no --> z["Stop. One second, no tokens"]
  a -- yes --> b["List commits and diff"]
  b --> c["Hash the code each route<br/>and section depends on"]
  c --> d["Analyst and writer get the old text<br/>and the diff, and return edits"]
  d --> e["Judge only new sentences and<br/>sentences about changed code"]
```

The last documented commit is saved in `docs/docagent.json`, next to the docs, and in the agent's volume. The volume copy matters while a pull request is still open.

Commits decide **whether** to work. Hashes decide **what** to redo, because a diff alone is misleading: a change to `UnitPrice()` in `pricing.go` touches no handler, yet it changes the answers of two routes.

The Swagger file plays no part in this decision. It is only compared with the code at the end. So a change inside the service, such as a new outside service, a timeout or a pricing rule, updates the pages written from that code even when the API stays the same. Code that no page was written from is listed in the pull request, so a gap cannot stay hidden.

## Why the model cannot invent an endpoint

1. The answer's JSON schema lists the allowed parameter names, status codes, error codes and citation keys. The server enforces it while the model writes.
2. Code writes the Go comments from that JSON. The model never edits a file.
3. The spec is compared with the facts, then with the running service.
4. Every statement in the docs must cite code that exists. Its numbers and code names must appear there.

## Which model a role uses

```mermaid
flowchart LR
  analyst["Analyst"] --> a{"ANALYST_LLM<br/>or else LLM"}
  writer["Writer<br/>and change summary"] --> w{"WRITER_LLM<br/>or else LLM"}
  judge["Judge"] --> j{"JUDGE_LLM<br/>or else LLM"}
  a & w & j --> local["local<br/>LOCAL_BASE_URL, LOCAL_MODEL"]
  a & w & j --> openai["openai<br/>OPENAI_API_KEY, OPENAI_MODEL"]
  a & w & j --> anthropic["anthropic, the default<br/>ANTHROPIC_API_KEY, ANTHROPIC_MODEL"]
  classDef model fill:#EEEDFE,stroke:#534AB7,color:#26215C
  class analyst,writer,judge model
```

`agent/config.py` resolves this once, when the agent starts. Every call then names its role, and `agent/llm.py` picks the server, key and model. Local servers and OpenAI speak the same API; Claude is called through Anthropic's SDK. If a model cannot stop thinking, the client falls back to its lowest setting.

## Code map

| Path | Purpose |
|---|---|
| `agent/machine.py` | The states, in order. Start reading here |
| `agent/store.py` | Runs, steps and trace in SQLite |
| `agent/analyst.py` | Analyst prompt, schema and static checks |
| `agent/probe.py` | Starts the service and tests every claim |
| `agent/writer.py` | Doc sections, writer and judge prompts, doc checks |
| `agent/annotate.py`, `agent/render.py` | Go comments and Markdown, written by code |
| `agent/publish.py` | Commit, push and pull request, with the safety rules |
| `agent/summary.py` | The short summary of what an update changed |
| `agent/text.py` | Sentence splitting and quote matching |
| `agent/config.py` | Settings from `local.env`, and which model each role uses |
| `agent/llm.py` | Client for local servers, OpenAI and Anthropic |
| `agent/ui.py`, `agent/ui.html` | The read-only web page |
| `agent/work.py` | What each step is made of, for the web page |
| `agent/report.py` | Status, `trace.jsonl`, `summary.md`, pull request text |
| `tools/gofacts/` | Go program: fact extractor and the "only comments changed" guard |
| `tests/` | Tests with a scripted model and a small Go service |
| `evals/judge_eval.py` | Measures how many planted errors the judge catches |

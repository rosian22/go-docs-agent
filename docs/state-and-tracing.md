# State machine and tracing

## Crash recovery

Every step ends with one SQLite transaction that saves its output **and** moves the run to the next state. A crash can only happen before that transaction, so a run is always at the start of some step.

```mermaid
stateDiagram-v2
  [*] --> queued: run requested
  queued --> running
  running --> running: step saved, next step
  running --> waiting: model server or GitHub is down
  waiting --> running: after RESUME_DELAY_SECONDS
  running --> done: published, or nothing to do
  running --> failed: a check still fails after the retries
  running --> running: crash or power cut, same step again
  done --> [*]
  failed --> [*]
```

```mermaid
sequenceDiagram
  participant D as Docker
  participant A as Agent
  participant S as agent.db
  participant M as Model
  A->>S: step "judge errors" is running
  A->>M: claims and code
  Note over D,M: power cut
  D->>A: start the container again
  A->>S: which run is unfinished?
  S-->>A: run 42, state "judge", item "errors"
  A->>S: mark the old step as interrupted
  A->>M: claims and code, again
  M-->>A: verdicts
  A->>S: save the verdicts and the next state, together
```

- Each route and each doc section is its own step, so a crash loses one model call at most.
- Steps rebuild their files from saved state, so running one twice gives the same result.
- `restart: unless-stopped` brings the container back after a reboot, and `serve` resumes by itself.
- A file lock makes sure two processes never work at the same time.
- An unexpected error also keeps the run resumable. After 3 failures in a row at the same step, the run ends as failed.

`tests/test_agent.py` cuts the power before and after the work of each of the 13 states. Every time, only that step repeats and the resulting files are identical.

## What is recorded

| For each | Recorded |
|---|---|
| Run | Status, current state, commit, model, error, totals |
| Step | Start, end, duration, status, result, error, tokens, cost |
| Model call | Tokens in, out and thinking, duration, cost, attempt, which model really answered, full prompt and answer |
| Tool call | Command, exit code, duration, output if it failed |
| Check | Pass or fail, and every problem found. For the judge: every claim with its verdict and proof, and the reason where there was a doubt |
| Retry | Round number and the problems sent back |

The GitHub token and every `*_API_KEY` in `local.env` are removed before anything is written.

## Looking at a run

The web page shows everything above: live progress, loops, the judge's reasons and a comparison of two runs. See [The web page](web-page.md). It runs in its own container, so restarting it never disturbs a run.

From the terminal:

```sh
./docagent status          # the last run
./docagent watch           # live
./docagent trace           # JSON lines, for jq or another tool
./docagent results         # copy everything to ./results
```

Each run has a folder with `trace.jsonl`, `summary.md`, `facts.json`, `llm/` (every prompt and answer) and `result.patch`.

## Cost

Cost is tokens times the prices in `local.env`, with the price of the model that made the call. A local model costs 0, so the trace also shows a reference cost: what the same tokens would cost on the model named in `REFERENCE_PRICE_NAME`. It does not include electricity.

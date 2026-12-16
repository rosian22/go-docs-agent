# go-docs-agent

Point it at a Go HTTP service. It writes the documentation, adds Swagger annotations to the code, generates the Swagger file, and opens a pull request on your fork.

Plain code collects the facts and checks every result against the code and the running service. A language model, local or cloud, only explains. If the result cannot be verified, nothing is published.

```mermaid
flowchart LR
  code[("Go service")] --> facts["Extract facts<br/>Go type checker"]
  facts --> model["Explain<br/>language model"]
  model --> check{"Check<br/>code + live service"}
  check -- wrong --> model
  check -- correct --> pr["Pull request<br/>on your fork"]
  classDef m fill:#EEEDFE,stroke:#534AB7,color:#26215C
  classDef c fill:#E1F5EE,stroke:#0F6E56,color:#04342C
  class model m
  class check c
```

## Start it

You need Docker with Compose, and a language model: an Anthropic API key for the default, Claude Haiku 5.5, or an OpenAI key, or a local model through LM Studio, Ollama or vLLM. Go and Python are in the container.

**1. Create your settings**

```sh
cp local.env.example local.env
```

Set at least these in `local.env`:

| Setting | Value |
|---|---|
| `TARGET_REPO` | Your fork, as `owner/name` |
| `ANTHROPIC_API_KEY` | Your key from the [Claude Console](https://platform.claude.com/) |

Your source code is sent to the model's provider. To keep it on your own network, use a local model: see [Choose the models](#choose-the-models).

**2. Check the connections**

```sh
./docagent up && ./docagent doctor
```

**3. Run it**

```sh
./docagent run
```

This one command builds the container, clones the repo fresh and documents it. With Claude Haiku 5.5 a full run takes about 2 minutes and 3 cents for catalog-poc. With a local 35B model it takes about 15 minutes.

Without the helper script: `docker compose build && docker compose run --rm agent run`.

## Watch it

Open the web page at `http://localhost:8090`, or at the address you set in `UI_BIND`.

[![The web page: totals, steps and the details of one step](docs/images/web-run.png)](docs/web-page.md)

It is read-only and shows:

- **Run:** what the agent does right now, and every step with its time, tokens and result. Click a step to see its list of work, its log, the input and output of each model call, and the judge's verdicts.
- **Loops:** what was sent back, by which check, and why.
- **All runs** and **Compare:** differences between two runs in tokens, time and text.

More pictures: [The web page](docs/web-page.md).

The page has no login. Keep `UI_BIND` on localhost or a private network.

In the terminal, `./docagent watch` shows the same steps. `./docagent results` copies the trace, every prompt and answer, and the patch to `./results`. All commands: `./docagent help`.

If the container, the machine or the model server goes down, the run continues at the step it was on. See [State machine and tracing](docs/state-and-tracing.md).

## Choose the models

The agent has three roles that use a model: the **analyst** describes each route, the **writer** writes the text and the **judge** checks it. Out of the box all three use Claude Haiku 5.5. You change this in `local.env`.

**Switch everything with one word:**

```sh
LLM=anthropic    # or openai, or local
```

| Provider | What you fill in once |
|---|---|
| `anthropic` (default) | `ANTHROPIC_API_KEY`, and `ANTHROPIC_MODEL` if you want another model |
| `openai` | `OPENAI_API_KEY`, and `OPENAI_MODEL` if you want another model |
| `local` | `LOCAL_BASE_URL`, ending in `/v1`, `LOCAL_MODEL`, exactly as the server lists it, and `LOCAL_CONTEXT_TOKENS`, the context length it is loaded with. LM Studio, Ollama or vLLM |

**Give each role its own model.** An empty setting means "the same as `LLM`".

| You want | Set |
|---|---|
| Another provider only for the judge | `JUDGE_LLM=openai` |
| Three providers | `ANALYST_LLM=local`, `WRITER_LLM=openai`, `JUDGE_LLM=anthropic` |
| Three models on one server | `ANALYST_MODEL=...`, `WRITER_MODEL=...`, `JUDGE_MODEL=...` |
| A second local server | `JUDGE_LLM=other`, and `OTHER_BASE_URL`, `OTHER_MODEL` |
| More thinking for one role | `JUDGE_REASONING_EFFORT=low` |

A setting of a role wins over the one of its provider: `JUDGE_MODEL`, then `OPENAI_MODEL`. If you switch providers, check that no `*_MODEL` of a role still names a model of the old one.

Then load the settings and test every model with one small question:

```sh
./docagent up && ./docagent doctor
```

Good to know:

- With a cloud model, your source code is sent to that provider and you pay for every call. A key alone sends nothing: `LLM` or a role must name the provider.
- Set the `*_PRICE_INPUT` and `*_PRICE_OUTPUT` of your model to see the real cost of each run.
- Thinking is off by default (`*_REASONING_EFFORT=none`). Some cloud models cannot stop thinking, and then the agent uses their lowest setting.
- A key is only sent to its own server. Keys never appear in logs, and the service under test cannot see them.
- Changing a model does not redo documentation that is up to date. Use `./docagent run --fresh` for that.

## Publish a pull request

By default the result stays a local branch and a patch file. To open pull requests:

1. On GitHub, create a [fine-grained token](https://github.com/settings/personal-access-tokens/new) for **only your fork**, with read and write access to *Contents* and *Pull requests*.
2. In `local.env`, set `GITHUB_TOKEN` and `PUBLISH=true`.
3. Run `./docagent run` again. If the last result is still current, it is published as it is, without using the model.

The agent pushes only to `docagent/*` branches of `TARGET_REPO`. It refuses to push to `SOURCE_REPO` and to anything in `PROTECTED_REPOS`.

## Run it again

Run the same command. The agent looks for commits newer than the last documented one.

- **None:** it stops after about a second and uses no tokens.
- **Some:** it edits the routes and sections whose code changed. The judge checks only new sentences and sentences about changed code. An update took 2 to 3 minutes with Claude Haiku 5.5 in our tests, and 8 to 12 with a local model. At the end it writes a short summary of what changed in the documentation, about 10 seconds extra, for the pull request and the web page.

A new branch counts as "some" if it builds on a documented commit. To try a change on a branch, set `TARGET_REF` to it.

`./docagent run --fresh` ignores earlier results and starts over.

## Run Docker on another machine

Set `DOCKER_SSH_HOST` in `local.env` to an SSH host. The same commands then copy the code there and run it there. You need key-based SSH login and Docker on that machine.

## What you get

In your fork:

| Path | Content |
|---|---|
| `docs/README.md` | Start page |
| `docs/*.md` | Overview, architecture, business rules, errors, operations, changing safely with the real test cases, API reference with real examples |
| `docs/swagger/` | `swagger.json` and `swagger.yaml`, generated by [swag](https://github.com/swaggo/swag) |
| `*.go` | swag annotations, as comments only |
| `docs/docagent.json` | What the next run needs to update only what changed |

## If something goes wrong

| Message | What to do |
|---|---|
| `the model ... is not on the server` | Copy a name from the list in the message |
| `missing in local.env: OPENAI_...` or `ANTHROPIC_...` | `LLM` or a role uses that provider, but its key or model is empty |
| `leaves too little of LOCAL_CONTEXT_TOKENS` | Load the model with a larger context and raise the setting |
| `waiting: cannot reach the LLM server` | Start the server. The run resumes by itself |
| `the service did not open its port` | Set `SERVICE_PORT_ENV` to the variable your service reads |
| `GitHub does not accept GITHUB_TOKEN` or `GitHub refused the push` | Fix the token and run again. A finished result is published without using the model again |
| `NOT DOCUMENTED: ...` | The extractor could not read this code. It is listed in the pull request and in `docs/api.md` |
| `still fails after 2 retries` | `./docagent status` shows the failed checks. Try a stronger model or raise `MAX_RETRIES` |
| `changed the same lines; merge them by hand` | Merge the original repo into your fork, then run again |

## More

- [DESIGN.md](DESIGN.md): the choices, verification, limits and next steps
- [Architecture](docs/architecture.md): diagrams, what each step sees, code map
- [State machine and tracing](docs/state-and-tracing.md)
- [Example run](examples/README.md): the full trace of one run on catalog-poc
- [The web page](docs/web-page.md), with screenshots
- Tests: `./docagent test`. They use a scripted model, so they need no model server.

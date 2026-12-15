# Darkroom

A small, local-first harness for agentic and compute workflows. Darkroom runs multi-step workflows
across your own machines with the parts that real work needs and toy runners skip: leases and
retries that survive disconnects, resource matching, explicit tool grants, budgets, human approval
gates, stored outputs and a full event trace, all inspectable from a CLI and a dashboard.

- **Pure Python 3.11+, standard library only.** SQLite for state, no broker, no build step for the UI.
- **Local first.** `darkroom quickstart` gives you a controller, a worker and a finished sample run in
  a few seconds. Add machines later with a single-use join token.
- **Domain-neutral core.** ML training behaviour and LLM agents are plugins on top of the same
  workflow, task, attempt and lease model.

> Status: alpha (0.1.0). The core is tested end to end; see [what is and isn't done](docs/STATUS.md)
> before relying on it for anything important.

## Quickstart

```bash
git clone https://github.com/cheesejaguar/darkroom.git && cd darkroom
python3 -m darkroom quickstart        # or: pip install . && darkroom quickstart
```

That creates a private state folder (`~/.local/share/darkroom`), starts a controller and a local
worker in the background, runs the `hello` template, and prints the run, its outputs, the full
trace and what to do next. Then open the dashboard at http://127.0.0.1:8790/ and try:

```bash
darkroom submit agent-review --wait   # an agent with granted tools, a tool approval and a publish gate
darkroom approvals                    # what waits for you
darkroom approve 1 -m "fine"          # or deny, with a reason that lands in the trace
darkroom submit ml-sweep --wait       # train arms on one class of machine, evaluate, approve a promotion
darkroom show 3                       # tasks, why anything waits, outputs, next actions
darkroom trace 3                      # every decision the controller made, in order
darkroom down                         # stop the background controller (running work carries on)
```

## Concepts

| | |
|---|---|
| **Workflow** | A TOML file of `[[step]]`s with `needs`, `matrix`, `vars`, inputs and outputs ([reference](docs/WORKFLOWS.md)). |
| **Run** | One submission of a workflow. Has a budget, usage, status and an event trace. |
| **Task** | One step (or one matrix cell) of a run. Waits for its needs and approvals, then queues. |
| **Attempt** | One try at a task on one node, held under a **lease** the worker renews by heartbeat. |
| **Node / worker** | A machine that advertises **capabilities** (os, arch, accel, memory, GPU, labels) and **capacity** (slots, cpu, gpu, ...), claims tasks that match and fit, and runs each attempt in its own folder through a detached runner. |
| **Grant** | Explicit permission for a step: `fs.read`, `fs.write`, `shell:git,ls`, `net:api.example.com`, `secret:NAME`. A controller-wide ceiling refuses anything beyond it; sensitive grants wait for a person. |
| **Budget** | Limits per step (`wall_minutes`, `cpu_seconds`, `memory_mb`, `output_mb`, `tokens`, `usd`, `tool_calls`, `steps`) and per run (`usd`, `tokens`, `tool_calls`, `attempts`, `wall_minutes`). |
| **Approval** | A gate step (`kind = "approval"`), `approve = true` on any step, a sensitive grant, or an agent tool listed in `approve_tools`. Approve or deny from the CLI or the dashboard; the decision and comment go into the trace. |
| **Artifact** | An output file, stored content-addressed (SHA-256) by the controller and handed to downstream steps as inputs, even on other machines. |
| **Event** | Every state change (leases, retries, losses, approvals, tool calls, budget stops) is recorded; `darkroom trace` and the dashboard show them. |

## What a run looks like

```toml
[workflow]
name = "report"
budget = { usd = 0.50 }

[[step]]
name = "fetch"
run = "curl -s https://example.com/data.csv -o data.csv"
outputs = ["data.csv"]
retries = 2

[[step]]
name = "analyze"
kind = "agent"
inputs = [{ from = "fetch", path = "data.csv", to = "." }]
secrets = ["ANTHROPIC_API_KEY"]         # from the worker's environment; never stored by the controller
grants = ["fs.read", "fs.write", "shell:wc", "secret:ANTHROPIC_API_KEY"]
outputs = ["report.md"]
budget = { steps = 12, tool_calls = 20 }
[step.agent]
model = "anthropic:claude-opus-5-5"     # or "scripted" for offline, deterministic runs
prompt = "Summarize data.csv in report.md."
tools = ["read_file", "write_file", "run_command"]
approve_tools = ["run_command"]

[[step]]
name = "ship"
kind = "approval"
needs = ["analyze"]
prompt = "Publish report.md?"
```

## More machines

```bash
darkroom up --host 0.0.0.0             # on the controller (read docs/SECURITY.md first)
darkroom token                          # prints a single-use join token
darkroom worker --controller http://CONTROLLER:8790 --join <token>   # on the new machine
```

Workers pull work (no inbound ports on nodes), keep running through controller restarts and
network drops, and resend logs from where the controller left off. See [multi-node](docs/MULTI-NODE.md).

## Documentation

- [Workflows](docs/WORKFLOWS.md): every step field, matrices, inputs and outputs, placements
- [Architecture](docs/ARCHITECTURE.md): the core, leases and recovery, what the worker does
- [Agents](docs/AGENTS.md): the agent step, tools and grants, approvals, budgets, the Claude adapter
- [Plugins](docs/PLUGINS.md): kinds, submit policies, record handlers, storage and compute adapters
- [Multi-node](docs/MULTI-NODE.md) and [Security](docs/SECURITY.md)
- [Status](docs/STATUS.md): implemented, experimental, and not done yet

## Development

```bash
python3 -m unittest discover -s tests      # ~70 tests, ~30 s, no network beyond 127.0.0.1
python3 scripts/publish_check.py           # secrets / private-data scan of what git would publish
```

## License

MIT. See [LICENSE](LICENSE).

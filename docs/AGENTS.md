# Agent steps

`kind = "agent"` runs a model-driven tool loop inside an ordinary task, so it gets everything other
tasks get (leases, retries, isolation, outputs, budgets, the trace) plus per-tool grants and
per-call approvals.

```toml
[[step]]
name = "analyze"
kind = "agent"
grants = ["fs.read", "fs.write", "shell:wc,grep", "net:api.example.com"]
outputs = ["report.md"]
budget = { steps = 15, tool_calls = 30, tokens = 200000, usd = 0.50, wall_minutes = 20 }

[step.agent]
model = "scripted"                 # or "anthropic:claude-opus-5-5"
prompt = "What the agent should do."
system = "optional system prompt"  # a sensible default is provided
tools = ["list_dir", "read_file", "write_file", "run_command", "http_get"]
approve_tools = ["run_command"]    # each call waits for a person
approval_timeout_minutes = 60      # then it counts as denied
effort = "medium"                  # Anthropic adapter only
script = [ ... ]                   # scripted model only
```

## Tools and grants

| Tool | Grant | Notes |
|---|---|---|
| `list_dir`, `read_file` | `fs.read` | inside the work folder only; symlinks out of it are refused |
| `write_file` | `fs.write` | inside the work folder only; 10 MB per write |
| `run_command` | `shell:<program>` | one program, no shell, 60 s, run with every granted secret removed from its environment |
| `http_get` | `net:<host>` | http/https, 256 KB, redirects must also land on a granted host |
| `finish` | – | ends the step with a summary |

A call outside the grants is not run: the model gets `refused: not granted: shell:curl` and the
trace records it. Grants themselves are checked at submit against the controller's ceiling
(`[policy] allow`); grants matching `[policy] approve` (by default secrets and network) need a
person's approval for that run before the step starts.

## Approvals inside a step

When the agent calls a tool in `approve_tools`, the step records an approval request; the run's
next action becomes "Approval #N waits for you", and `darkroom approve N` / `deny N -m why` (or the
dashboard) answers it. The decision travels back with the worker's next heartbeat. A denial is
returned to the model with the comment, so it can adapt.

## Budgets

The loop checks its own budget before every model call and every tool call, and reports usage as it
goes, so the controller also stops the run when the **run's** budget (`usd`, `tokens`,
`tool_calls`) is reached, even across several agent steps. Exit code 3 means the step's budget ran
out.

## Models

- `scripted` plays back `script` (a list of turns: `{ tool = ..., input = {...} }`,
  `{ tools = [...] }` or `{ text = "..." }`). It costs nothing, needs no network, and makes agent
  workflows testable. Each turn counts 200 tokens (100 in, 100 out) toward budgets.
- `anthropic:<model>` uses the official `anthropic` SDK (`pip install "darkroom[anthropic]"` on
  the worker) with a manual tool loop so calls can be held for approval. Defaults: model
  `claude-opus-5-5`, adaptive thinking (the model default), `effort = "high"` unless set, and the
  server-side refusal fallback (`fallbacks = "default"`; set `agent.fallbacks = false` to turn it
  off). The worker needs `ANTHROPIC_API_KEY` in its environment or `secrets.env`, and the step must
  declare it in `secrets` and grant `secret:ANTHROPIC_API_KEY`. Spend is estimated from a built-in
  price table (`agent/models.py`) for budgets; check current prices.
- Plugins can add adapters with `darkroom.agent.models.register("prefix", factory)`.

Every model call and tool call appears in the trace (`task.model_call`, `task.tool_call`), and the
full transcript is kept in the attempt folder as `transcript.jsonl` on the worker.

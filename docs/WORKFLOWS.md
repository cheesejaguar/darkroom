# Workflow reference

A workflow is a TOML file. `darkroom new hello` copies a template to start from;
`darkroom submit FILE --dry-run` validates it and lists the tasks without running anything.

```toml
[workflow]
name = "example"                 # letters, digits and _.:+=- only
description = "what it is for"   # shown in template lists
budget = { usd = 2, tokens = 500000, tool_calls = 200, attempts = 20, wall_minutes = 120 }

[vars]                           # {{name}} anywhere below; override with `darkroom submit --set name=value`
size = "small"

[defaults]                       # any step field, applied to every step unless the step sets it
retries = 1

[[step]]
name = "build"
run = "make {{size}}"
```

## Step fields

| Field | Meaning |
|---|---|
| `name` | Unique task name. With a `matrix`, use `{{var}}` in it or the values are appended. |
| `kind` | `shell` (default), `python`, `agent`, `approval`, `container`, or a plugin's kind (`ml.train`, `ml.eval`). A step with only a `prompt` is an approval. |
| `run` | The command (bash on POSIX). For `python`: a script and its arguments. |
| `needs` | Step names (all of their tasks) or task names this one waits for. |
| `matrix` | `{ lr = ["0.1", "0.2"], seed = [1, 2] }`: one task per combination. |
| `inputs` | Files from upstream tasks: `"step:glob"` (into `inputs/<task>/`) or `{ from = "step", path = "*.json", to = "dir" }`. Inputs imply `needs`. |
| `outputs` | Relative paths or globs in the task's work folder to store when it succeeds. |
| `requires` | What the node must offer: `{ os = "linux", accel = ["cuda", "metal"], memory_gb = ">=16", labels = ["fast-disk"], container = "*" }`. |
| `resources` | What the task holds while it runs: `{ gpu = 1, cpu = 4 }`. Every task also takes one `slots` unit. |
| `on` | Alternatives, tried in order: `[{ match = { accel = "cuda" }, run = "...", resources = { gpu = 1 } }, { match = {} }]`. Each may override `run`, `env`, `resources`, `params`, `timeout_minutes`. |
| `affinity` | A label: tasks of one run with the same label run on the same machine class (the first one placed decides). Keeps compared arms on comparable hardware. |
| `env` | Extra environment variables. |
| `secrets` | Names of environment variables the worker passes in from its own environment or `secrets.env`. Each needs the grant `secret:NAME`. The controller never sees the values. |
| `grants` | Explicit permissions (see below). |
| `approve` | `true`: a person approves before the step starts. |
| `prompt` | For approval steps: the question. |
| `retries`, `retry_on`, `backoff_seconds` | Automatic retries (default 0), on which exit codes (default `["lost", 75]`; `"*"` for any failure), with exponential backoff (default 5 s). A lost attempt (the worker vanished) is re-queued at once and up to three of them do not use up retries. |
| `timeout_minutes` | Stop the attempt after this much running time (paused time excluded). |
| `budget` | Per-step limits: `wall_minutes`, `cpu_seconds`, `memory_mb` (POSIX rlimits; see SECURITY.md), `output_mb` (log size), and for agents `steps`, `tool_calls`, `tokens`, `usd`. |
| `priority` | Higher goes first among queued tasks. |
| `agent` | For `kind = "agent"`: see [AGENTS.md](AGENTS.md). |
| `params` | Kind-specific settings, e.g. `{ image = "python:3.12-slim" }` for `container`, `{ code = "..." }` for `python`, `{ data = [...], read_once = "q1" }` for the ML plugin. |
| `labels` | Free-form labels for your own filtering. |

## Inside a task

The task runs in `<worker state>/attempts/<id>/work` with a private `HOME` and `TMPDIR`, and an
environment that holds only `PATH`, locale settings, the step's `env`, its granted secrets and:

| Variable | |
|---|---|
| `DARKROOM_WORK`, `DARKROOM_TASK_DIR` | the work folder and its parent |
| `DARKROOM_METRICS` | a JSON-lines file for records (below) |
| `DARKROOM_ATTEMPT`, `DARKROOM_TASK`, `DARKROOM_RUN` | ids |
| `DARKROOM_GRANTS`, `DARKROOM_BUDGET` | the step's grants and budget, as JSON |
| `DARKROOM_LIB`, `DARKROOM_PYTHON` | where the `darkroom` package lives, and the worker's Python |

Report from Python with `darkroom.track` (stdlib only):

```python
import os, sys; sys.path.insert(0, os.environ["DARKROOM_LIB"])
from darkroom import track
track.log(step=10, loss=0.42)          # curves on the dashboard
track.progress(10, 200, "steps")
track.summary(accuracy=0.93)
track.artifact("plots/curve.png")      # store this file too
track.usage(tokens=1200, usd=0.01)     # counts against budgets
track.note("switched data sets")       # lands in the trace
```

or from a shell: `echo '{"step": 1, "loss": 0.5}' >> "$DARKROOM_METRICS"`.

## Exit codes Darkroom sets

124 timed out · 125 output over `output_mb` · 126 the runner stopped without an exit code ·
127 could not start (missing secret, bad input, unknown kind). An agent step exits 3 when its
budget runs out and 4 when the model refuses.

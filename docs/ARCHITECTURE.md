# Architecture

```
            CLI ─┐                       ┌─ worker (node A) ── runner ── task process
   dashboard ────┼── HTTP API ── controller ─┼─ worker (node B) ── runner ── task process
   plugins  ─────┘        │              └─ worker (local, in-process with `darkroom up`)
                    SQLite + blobs
```

## Pieces

| Module | Role |
|---|---|
| `spec.py` | TOML workflow → validated, matrix-expanded tasks with resolved `needs`. |
| `controller.py` | The state machine: submit (policy checks, approvals), claim (matching under a lease), heartbeat (lease renewal, cancel/pause/resume, approval decisions), records (metrics, usage, tool calls, approval requests), complete (outputs, retry policy), tick (lease expiry, dependency propagation, gates, run roll-up, run budgets). |
| `matching.py` | `requires` constraints, capacity fit, `on` placements, affinity. |
| `policy.py` | Grant patterns and the controller's ceiling, approval rules, budget arithmetic. |
| `explain.py` | Why a task waits (per node) and a run's next actions. |
| `store.py` | SQLite in WAL mode; one connection per process behind a lock; re-entrant `BEGIN IMMEDIATE` transactions. |
| `storage.py` | Artifact storage adapters; `local` is content-addressed blobs verified on upload. |
| `server.py` | The HTTP API, the dashboard, and the tick loop. |
| `worker.py` | Node agent: capability probe, claim loop, isolated execution, streaming, adoption after restart. |
| `runner.py` | Standalone detached runner per attempt: process group, rlimits, timeout, output cap, pause/resume. |
| `plugins.py` | The plugin registry and the built-in kinds (shell, python, approval, agent, container). |
| `agent/` | The agent runtime: model adapters, granted tools, approvals by file, budgets. |
| `compute.py` | Compute adapters: a local worker process, a worker over SSH (experimental). |
| `ext/ml.py` | The ML plugin: training/eval kinds, data guard, read-once protocols, model registry. |

The core never imports `ext/` or `agent/` code paths that a deployment does not use; the agent kind
is built in because it is generic, and its provider SDK is an optional dependency.

## Lifecycle and leases

```
run:     queued → running → succeeded | failed | cancelled
task:    waiting → approval → queued → running → succeeded | failed | cancelled | skipped
attempt: leased → running → succeeded | failed | cancelled | lost | revoked
```

1. A worker asks for work (`POST /api/nodes/claim`). The controller picks the highest-priority
   queued task whose `requires` the node meets and whose `resources` fit in the node's free capacity
   (its advertised capacity minus everything it holds), honouring affinity and the run's budget.
   It creates an attempt with a lease of `lease_seconds` (default 30).
2. Every heartbeat renews the lease of each attempt the worker reports, and carries back cancel,
   pause and resume requests, revocations and decisions on approvals its attempts asked for.
3. If heartbeats stop, the lease lapses on the next tick: the attempt is **lost**, and the task is
   re-queued at once (up to three lost attempts do not count against `retries`).
4. If the worker comes back before anyone else claimed the task, its heartbeat or its next log
   upload **recovers** the attempt: no work is repeated. If another node took it, the old attempt
   is **revoked** and the worker kills it; its late result is refused with HTTP 409.

## The worker's guarantees

- **Detached execution.** Each attempt runs under `runner.py` in its own session. Stopping or
  restarting the worker (or the controller) never kills running work. On start the worker
  **adopts** every attempt in its state folder that it has not reported finished.
- **Exactly-once log delivery.** Logs and records are sent by byte offset; the controller appends
  only bytes it does not have and tells the worker where it stands, so resends after a dropped
  connection neither duplicate nor lose output.
- **Outputs before completion.** Output files are hashed and uploaded (skipped when the controller
  already has the blob) before the attempt is reported complete; a missing blob fails the attempt.
- **Isolation (process level).** A fresh work folder, private `HOME` and `TMPDIR`, a scrubbed
  environment, granted secrets only, POSIX rlimits for CPU and memory, a timeout and an output cap.
  This is not a sandbox: use the `container` kind for untrusted code (see SECURITY.md).

## Where Darkroom came from

Darkroom generalizes a single-user ML lab scheduler: a job queue with resource slots, TOML
pipelines with matrices and `needs`, a detached per-job runner that survives daemon restarts,
pause/resume of whole process trees, placement across machines with affinity, a data guard and
read-once evaluation protocols. The general parts (queue, resources, runner, placements,
pipelines, reporting) became the core; the experiment-specific parts (training/eval kinds, the
data guard, read-once protocols, the model registry) became `ext/ml.py`.

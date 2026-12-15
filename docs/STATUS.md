# Status: what is done, what is experimental, what is missing

Darkroom 0.1.0 is alpha. Everything under "Done" has automated tests (`python3 -m unittest
discover -s tests`); "Experimental" exists but is not proven against real infrastructure.

## Done

- **Core model:** workflows (TOML, vars, matrices, `needs`, inputs/outputs), runs, tasks, attempts,
  dependency propagation, skip-on-upstream-failure, run roll-up, manual retry of a task and what it blocked.
- **Queueing and matching:** priority order, `requires` constraints (equality, any-of, numeric
  comparisons, labels), capacity accounting per node, ordered `on` placements, affinity groups, draining.
- **Leases and recovery:** lease per attempt renewed by heartbeat; lost attempts re-queued without
  using up retries; reconnecting workers recover their attempt if nobody took it; stale workers are
  revoked and their late results refused; idempotent offset-based log streaming.
- **Retries:** per-step count, exit codes, exponential backoff; run-level attempt budget.
- **Approvals:** gate steps, `approve = true`, approval of sensitive grants, agent tool calls held
  for a person; CLI and dashboard; decisions and comments in the trace.
- **Grants and policy:** controller ceiling, approval rules, secrets only when granted (never sent
  to the controller), agent tools checked per call, path confinement, secret-free subprocesses.
- **Budgets:** per step (wall time, CPU seconds, memory, output size, tokens, USD, tool calls,
  model steps) and per run (USD, tokens, tool calls, attempts, wall time), enforced by the worker,
  the agent loop and the controller.
- **Workers:** capability probe (OS, arch, CPU, memory, NVIDIA GPUs, Apple silicon, container
  engine, labels, plugin probes), detached runner per attempt, adoption after restart, isolated
  folder/HOME/TMPDIR/env, timeouts, output caps, pause and resume (POSIX), cancel.
- **Artifacts:** content-addressed local blob store, hash-verified uploads and downloads, handed
  to downstream steps across machines.
- **Events and trace:** every state change, tool call, model call, approval and budget stop.
- **Agent runtime:** scripted model (offline, deterministic), granted tools, approvals by file,
  budgets, transcript. **Claude adapter** via the official SDK (optional dependency).
- **Plugins:** kinds, submit checks and hooks, record handlers, schema, probes, templates, read-only
  API views, storage backends; loaded from settings or entry points. Example plugin with a test.
- **Darkroom-like ML plugin:** train/eval kinds, placement rule for training, data guard,
  read-once protocols, model registry.
- **Onboarding:** `darkroom quickstart`; `up`/`down`/`worker`/`token`; templates; `submit --wait`;
  `show`, `trace`, `logs -f`, `outputs`, `get`; `approvals`/`approve`/`deny`; `doctor`.
- **Dashboard:** overview with a getting-started checklist, approvals inbox, runs, run detail
  (next actions, tasks with reasons, attempts, metrics charts, logs, outputs, trace), nodes, new run
  from a template. No build step, strict CSP.
- **Packaging:** stdlib-only PEP 517 backend (`pip install .` works offline), wheel and sdist,
  `darkroom` console script, runnable single-file `darkroom.pyz`.

## Experimental

- **Claude adapter** (`agent.model = "anthropic:..."`): written against the official SDK's
  documented Messages API shapes; not exercised in the test suite (it needs an API key and spends
  credit). Run `darkroom submit agent-claude` on a worker with the SDK and key to try it.
- **SSH compute adapter** (`darkroom node-ssh`): command construction and the zipapp are tested;
  copying to and starting on a real remote host is not.
- **Container kind:** command construction only; no container engine was available to test it.
- **Windows workers:** the runner has Windows code paths (process groups, `taskkill`), untested;
  pause/resume and rlimits are POSIX only.

## Not done yet

- TLS and per-user identities/roles (one admin token today); audit export.
- Remote artifact stores (S3/GCS) and artifact retention/garbage collection.
- Live log streaming to the dashboard (it polls every 2.5 s) and server-sent events.
- Scheduled/cron runs, quiet windows and resource reservations (the original scheduler had them).
- Queue forecasting / time-left estimates, log-line metric parsers, per-process resource pulse.
- Checkpoint-aware moves of long jobs between machines (save on pause, resume elsewhere).
- Run-level DAG visualization, run comparison views, search.
- Concurrency limits per workflow or per user, preemption, fair sharing.
- Database migrations between versions (the schema is created fresh; no upgrade path yet).
- More model adapters (OpenAI-compatible, local models) and MCP tool servers for agents.

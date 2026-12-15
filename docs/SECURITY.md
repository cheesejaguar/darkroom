# Security model

Darkroom runs commands on your machines on behalf of whoever can submit workflows. Treat the admin
token like an SSH key.

## Who can do what

| Credential | Where it lives | Allows |
|---|---|---|
| Admin token | `<state>/admin.token` (0600) | everything: submit, approve, cancel, make join tokens, read |
| Join token | printed by `darkroom token` | one registration of one node, until it expires |
| Node token | `<worker state>/node.json` (0600) | only the node endpoints: claim, heartbeat, report on its own attempts, upload outputs, download blobs |

- The state folder is created 0700. Only SHA-256 hashes of node and join tokens are stored.
- With `trust_loopback = true` (the default, meant for a single-user machine), requests from
  loopback may read without a token and the dashboard served to a loopback browser carries the
  admin token, like a local desktop app. **On a machine other people can log in to, set
  `trust_loopback = false`** in `[controller]`: then every request, local ones included, needs the
  token, and the dashboard asks for it.
- Secrets a step is granted are written to the attempt's `job.json` (mode 0600) only until the
  runner has read it, then removed; they never reach the controller, the logs or the state file.
- **DNS rebinding:** requests whose `Host` is not an IP literal, `localhost`, this machine's name or
  a `.local` name are refused (add more under `[controller] allowed_hosts`).
- **CSRF:** a POST or PUT with an `Origin` header from another site is refused, and every action
  needs a bearer token, which browsers do not attach on their own.
- The dashboard is served with a strict Content-Security-Policy (no inline scripts) and inserts all
  data as text, since task output and agent text are untrusted.

## Network

There is **no TLS**. The default bind is 127.0.0.1. Before `--host 0.0.0.0`, put the controller on
a trusted network: a VPN (WireGuard, Tailscale), an SSH tunnel, or a TLS-terminating reverse proxy.
Tokens and logs cross the network in the clear otherwise.

## What grants do and do not enforce

- **Enforced:** the controller refuses workflows whose grants exceed `[policy] allow`; grants
  matching `[policy] approve` wait for a person; workers pass a secret only when the step declares
  and is granted it, and never send secrets to the controller; agent tools check every call
  against the grants, keep file access inside the work folder, and strip secrets from commands.
- **Not enforced:** a `shell` or `python` step is arbitrary code running with the worker's user
  permissions. Its grants document intent but do not sandbox it. It can read the worker's files and
  reach the network. For untrusted code use `kind = "container"` (network off unless a `net:` grant
  is present, work folder mounted), a dedicated low-privilege user for the worker, or a VM.
- **Limits:** `memory_mb` uses `RLIMIT_AS`, which Linux enforces and macOS does not; `cpu_seconds`
  uses `RLIMIT_CPU` (both POSIX only). Timeouts and output caps work everywhere.

## Approvals

Approvals are recorded with who decided, when and the comment, and appear in the run's trace.
The "who" is the name the client sends (CLI: `$USER`; dashboard: "dashboard"); with a single
admin token, Darkroom cannot tell people apart. Per-user identities are not implemented yet.

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting on this repository rather than a public issue.

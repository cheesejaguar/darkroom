# Running on several machines

1. On the controller machine, listen beyond loopback (read [SECURITY.md](SECURITY.md) first):

   ```bash
   darkroom up --host 0.0.0.0            # or set host in <state>/darkroom.toml
   ```

2. Make a join token (single use, 24 h by default):

   ```bash
   darkroom token --label gpu-box
   ```

3. On the new machine, with Darkroom installed (or just the repository and Python 3.11+):

   ```bash
   darkroom worker --controller http://CONTROLLER:8790 --join join-... --label gpu --slots 2
   ```

   The worker registers, stores its node token in its state folder (mode 0600), and from then on
   reconnects by itself. `--capacity gpu=1` or `--capacity memory_gb=24` overrides what it
   advertises; `--label` adds labels that steps can `require`.

4. `darkroom nodes` shows each node's capabilities, free capacity and last contact. Steps reach the
   right machine through `requires`, `on` placements and `affinity`; `darkroom show RUN` explains,
   per node, why a queued task does not fit anywhere.

## Experimental: start a worker over SSH

```bash
darkroom node-ssh user@host --controller http://CONTROLLER:8790 --join "$(darkroom token -q)"            # prints the plan
darkroom node-ssh user@host --controller http://CONTROLLER:8790 --join "$(darkroom token -q)" --execute  # runs it
```

It packs Darkroom into one zip (`darkroom.pyz`), copies it with `scp`, and starts a worker with
`nohup`. It needs Python 3.11+ on the remote machine and has not yet been tested against real
remote hosts in CI.

## Operating notes

- Workers only make outbound requests; nodes need no open ports.
- Draining: `darkroom drain NODE` stops new work there; running attempts finish.
- Taking a node away abruptly is safe: its attempts are lost after `lease_seconds` and re-queued.
- Inputs move between machines through the controller's blob store, so keep large datasets on the
  nodes (or a shared mount) and pass paths, not files.

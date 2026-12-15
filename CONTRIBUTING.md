# Contributing

- Darkroom's core is standard-library Python 3.11+. Please keep it that way; optional integrations
  (model SDKs, storage clients) belong behind an extra and a lazy import, or in a plugin.
- Run the tests before sending a change: `python3 -m unittest discover -s tests`. They use
  throwaway folders and 127.0.0.1 only. New behaviour needs a test.
- Domain-specific behaviour (a kind of job, a policy, a registry) goes in a plugin, not the core.
  `darkroom/ext/ml.py` and `examples/hello_plugin` show the shape.
- Dashboard code inserts data as text only (no `innerHTML`): task output is untrusted.
- Run `python3 scripts/publish_check.py` before pushing: it flags secrets and private data.

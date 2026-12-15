# Plugins

A plugin is a Python module with a `plugin` object (or a `register(registry)` function). Load it
from the controller's settings:

```toml
# <state>/darkroom.toml
[plugins]
load = ["darkroom.ext.ml", "my_company.darkroom_plugin"]
```

or ship it as a package with an entry point in the `darkroom.plugins` group:

```toml
[project.entry-points."darkroom.plugins"]
mine = "my_company.darkroom_plugin:plugin"
```

Workers load plugins too (they need the kinds to build commands); keep the same plugins installed
on every node that should run those kinds.

## What a plugin can provide

| Attribute | Shape | Used for |
|---|---|---|
| `kinds` | `{name: Kind}` | New step kinds. Subclass `darkroom.plugins.Kind` (or `Shell`) and implement `validate(task)`, `defaults(task)`, `build(payload, task_dir, python)`. Set `executes = False` for kinds the controller completes itself. |
| `check_submit` | `fn(parsed, cfg) -> [problems]` | Refuse a workflow at submit: policies, data guards, naming rules. |
| `on_submit` | `fn(ctl, parsed, run_id)` | Adjust tasks with access to state, e.g. add an approval gate. |
| `on_record` | `fn(ctl, attempt, record) -> bool` | Handle custom records a task emits (`{"_type": "model", ...}`); return True when handled. |
| `schema` | SQL string | The plugin's own tables, created at controller start. |
| `probes` | `[fn() -> dict]` | Extra worker capabilities (e.g. a licensed tool, an attached device). |
| `templates` | `{name: path}` | Workflow templates for `darkroom new` and the dashboard. |
| `api` | `{name: fn(ctl, query) -> json}` | Read-only views at `GET /api/x/<plugin>/<name>`. |
| `storage` | `{name: factory(home, cfg)}` | Artifact storage backends (`[storage] backend = "name"`). |

## The ML plugin as an example

`darkroom/ext/ml.py` holds everything that was specific to ML experiments in the system Darkroom
grew out of: `ml.train` and `ml.eval` kinds (training must say where it may run), a data guard
(`[plugins.ml] blind` and `eval_only` patterns checked against `params.data`), read-once
evaluation protocols (a second read needs an approval), and a model registry fed by
`{"_type": "model"}` records. It touches the core only through the interface above.

A minimal third-party plugin is in [examples/hello_plugin](../examples/hello_plugin/).

## Compute and model adapters

- Compute adapters bring up workers: `darkroom.compute.LocalProcess`, `SSHNode` (experimental).
  The shape is `plan(join_token) -> [argv, ...]` and `launch(join_token)`.
- Agent model adapters: `darkroom.agent.models.register("prefix", factory)`, where
  `factory(rest_of_model_string, agent_cfg)` returns an object with `start(system, prompt, tools)`
  and `next(tool_results) -> Response`.

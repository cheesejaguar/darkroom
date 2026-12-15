"""Model adapters for the agent loop. Each keeps its own provider-shaped transcript and returns a
normalized Response, so the loop, grants, approvals and budgets never depend on a provider.

    scripted                     deterministic turns from the workflow file (tests, demos, offline)
    anthropic:<model id>         Claude through the official `anthropic` SDK (optional dependency:
                                 pip install "darkroom[anthropic]"); needs ANTHROPIC_API_KEY granted

Plugins can add adapters with register("prefix", factory).
"""
from dataclasses import dataclass, field

# USD per million tokens (input, output). Used only to estimate spend against budgets; check
# current prices before relying on these numbers.
PRICES = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8.0, 40.0),
}
DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass
class Response:
    text: str = ""
    tool_calls: list = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    stop: str = "end_turn"         # end_turn | tool_use | refusal | max_tokens
    usd: float = 0.0


class Model:
    name = "?"

    def start(self, system, prompt, tools):
        raise NotImplementedError

    def next(self, results):
        """results: [{"id", "content", "is_error"}] for the previous turn's tool calls."""
        raise NotImplementedError


class Scripted(Model):
    """Plays back `script`, a list of turns. A turn is {"text": "..."}, {"tool": name, "input": {..}}
    or {"tools": [{"tool": name, "input": {..}}, ..]}. Each turn reports fixed token counts so
    budgets can be exercised without a provider."""
    name = "scripted"

    def __init__(self, script, tokens_per_turn=100):
        self.script = list(script)
        self.i = 0
        self.per = tokens_per_turn
        self.seen = []

    def start(self, system, prompt, tools):
        self.tools = {t["name"] for t in tools}

    def next(self, results):
        self.seen.append(results)
        if self.i >= len(self.script):
            return Response(text="(script finished)", stop="end_turn", input_tokens=self.per, output_tokens=self.per)
        turn = self.script[self.i]
        self.i += 1
        calls = turn.get("tools") or ([{"tool": turn["tool"], "input": turn.get("input", {})}] if turn.get("tool") else [])
        tc = [ToolCall(id=f"s{self.i}_{j}", name=c["tool"], input=dict(c.get("input") or {})) for j, c in enumerate(calls)]
        return Response(text=turn.get("text", ""), tool_calls=tc, stop="tool_use" if tc else "end_turn",
                        input_tokens=self.per, output_tokens=self.per)


class Anthropic(Model):
    """Claude via the official SDK, with a manual loop so Darkroom can hold a tool call for a person's
    approval. Thinking is adaptive (the model's default); effort is set explicitly. The server-side
    refusal fallback is on by default; set agent.fallbacks = false to turn it off."""

    def __init__(self, model=DEFAULT_ANTHROPIC_MODEL, effort="high", max_tokens=16000, fallbacks=True):
        try:
            import anthropic
        except ImportError:
            raise RuntimeError("the anthropic package is not installed on this worker; "
                               "install it with: pip install \"darkroom[anthropic]\"") from None
        self.sdk = anthropic
        self.client = anthropic.Anthropic()
        self.model = model
        self.name = f"anthropic:{model}"
        self.effort = effort
        self.max_tokens = max_tokens
        self.fallbacks = fallbacks
        self.messages = []
        self.pending = None

    def start(self, system, prompt, tools):
        self.system = system
        self.tools = tools
        self.messages = [{"role": "user", "content": prompt}]

    def next(self, results):
        if results:
            self.messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"], "is_error": bool(r["is_error"])}
                for r in results]})
        kw = dict(model=self.model, max_tokens=self.max_tokens, system=self.system, tools=self.tools,
                  messages=self.messages, output_config={"effort": self.effort})
        if self.fallbacks:
            resp = self.client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw)
        else:
            resp = self.client.messages.create(**kw)
        # keep the whole content (thinking and tool_use blocks included) so the next turn replays it unchanged
        self.messages.append({"role": "assistant", "content": resp.content})
        text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")
        calls = [ToolCall(id=b.id, name=b.name, input=dict(b.input)) for b in resp.content
                 if getattr(b, "type", "") == "tool_use"]
        u = resp.usage
        inp = (getattr(u, "input_tokens", 0) or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0) \
            + (getattr(u, "cache_creation_input_tokens", 0) or 0)
        out = getattr(u, "output_tokens", 0) or 0
        pin, pout = PRICES.get(getattr(resp, "model", self.model), PRICES.get(self.model, (0.0, 0.0)))
        stop = resp.stop_reason
        if stop == "pause_turn":
            stop = "tool_use"
        return Response(text=text, tool_calls=calls, stop=stop or "end_turn", input_tokens=inp, output_tokens=out,
                        usd=(inp * pin + out * pout) / 1e6)


_FACTORIES = {}


def register(prefix, factory):
    _FACTORIES[prefix] = factory


def make(cfg):
    spec = str(cfg.get("model", "scripted"))
    if spec == "scripted":
        return Scripted(cfg.get("script") or [], int(cfg.get("tokens_per_turn", 100)))
    prefix, _, rest = spec.partition(":")
    if prefix == "anthropic":
        return Anthropic(model=rest or DEFAULT_ANTHROPIC_MODEL, effort=cfg.get("effort", "high"),
                         max_tokens=int(cfg.get("max_tokens", 16000)), fallbacks=cfg.get("fallbacks", True))
    if prefix in _FACTORIES:
        return _FACTORIES[prefix](rest, cfg)
    raise RuntimeError(f"unknown model {spec!r}: use \"scripted\", \"anthropic:<model>\" or a plugin's prefix")

"""#843 follow-up: a run's stable prompt head (context package, style guide, brief) is cached.

  1. Claude: with `cache_prefix`, the user turn is two text blocks, the head (cache-marked) and
     the per-segment rest, whose joined text is the prompt unchanged. The system block keeps
     its own marker.
  2. Claude: no cache_prefix, an out-of-range one, a whitespace-only part, or
     config.PROMPT_CACHING off -> the flat-string user turn, byte-identical to before.
  3. run_completion passes `cache_prefix` only to a provider with SUPPORTS_CACHE_PREFIX, only
     when it is inside the prompt, and never with `history`; every other provider gets the
     call it got before (no new kwarg).
  4. The OpenAI provider (no SUPPORTS_CACHE_PREFIX) sends the same body with or without a
     cache prefix through run_completion.
  5. PII redaction on (here a step's redact_pii scope): no cache prefix, since redaction
     changes the prompt text and the offset would split the wrong place.
  6. prompts.step_prompt_head: a workflow template's stable head (P0).

Hermetic: the real Anthropic and OpenAI SDKs over mock transports, no network. ASCII-only prints.
"""

import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)

from tests._bootstrap import init_env

init_env("loctms_sgcache_")

import anthropic
import httpx
import httpx2
import openai

from app import config
from app.services.providers import (
    ClaudeProvider,
    OpenAIProvider,
    Provider,
    ProviderSpec,
    register_provider,
    run_completion,
)

SYSTEM = "You are a translator."
HEAD = "<style_guide>\nRule 1: be brief.\nRule 2: no exclamation marks.\n</style_guide>\n\n"
REST = "Use these term translations exactly:\n  - cart -> carrito\n\nSource:\nHello"
PROMPT = HEAD + REST


def _fail(msg):
    print("FAIL:", msg)
    sys.exit(1)


def _sse_anthropic(text):
    def ev(name, data):
        return f"event: {name}\ndata: {json.dumps(data)}\n\n"

    msg = {
        "id": "m1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 1},
    }
    return (
        ev("message_start", {"type": "message_start", "message": msg})
        + ev(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        )
        + ev(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        )
        + ev("content_block_stop", {"type": "content_block_stop", "index": 0})
        + ev(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 7},
            },
        )
        + ev("message_stop", {"type": "message_stop"})
    )


def _sse_openai(text):
    chunks = [
        {"choices": [{"delta": {"content": text}, "index": 0, "finish_reason": None}]},
        {"choices": [{"delta": {}, "index": 0, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
    ]
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


class _Patched:
    """Route the real anthropic / openai SDK clients at a recording mock transport."""

    def __init__(self, cap):
        self.cap = cap

    def __enter__(self):
        cap = self.cap
        self._a, self._o = anthropic.Anthropic, openai.OpenAI
        self._ka, self._ko = config.ANTHROPIC_API_KEY, config.OPENAI_API_KEY
        a_orig, o_orig = self._a, self._o

        def a_handler(req):
            cap["anthropic"] = json.loads(req.content)
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_anthropic("ok").encode(),
            )

        def o_handler(req):
            cap["openai"] = json.loads(req.content)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_openai("ok").encode(),
            )

        def a_factory(*a, **kw):
            kw["http_client"] = httpx2.Client(transport=httpx2.MockTransport(a_handler))
            kw["max_retries"] = 0
            return a_orig(*a, **kw)

        def o_factory(*a, **kw):
            kw["http_client"] = httpx.Client(transport=httpx.MockTransport(o_handler))
            kw["max_retries"] = 0
            return o_orig(*a, **kw)

        anthropic.Anthropic, openai.OpenAI = a_factory, o_factory
        config.ANTHROPIC_API_KEY, config.OPENAI_API_KEY = "sk-test", "sk-test"
        return self

    def __exit__(self, *a):
        anthropic.Anthropic, openai.OpenAI = self._a, self._o
        config.ANTHROPIC_API_KEY, config.OPENAI_API_KEY = self._ka, self._ko


def _claude_body(prompt=PROMPT, **kw):
    cap: dict = {}
    with _Patched(cap):
        ClaudeProvider().complete(prompt, system=SYSTEM, model="claude-sonnet-5-5", **kw)
    return cap["anthropic"]


def test_claude_split():
    body = _claude_body(cache_prefix=len(HEAD))
    (turn,) = body["messages"]
    assert turn["role"] == "user", turn
    blocks = turn["content"]
    assert blocks == [
        {"type": "text", "text": HEAD, "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": REST},
    ], blocks
    assert "".join(b["text"] for b in blocks) == PROMPT, "same text, split in two"
    assert body["system"] == [
        {"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}
    ], body["system"]
    print("  1. claude: head is its own cached block, rest follows, text unchanged OK")


def test_claude_unchanged_cases():
    flat = _claude_body()
    assert flat["messages"] == [{"role": "user", "content": PROMPT}], flat["messages"]
    for bad in (0, -3, len(PROMPT), len(PROMPT) + 10, None):
        b = _claude_body(cache_prefix=bad)
        assert b == flat, (bad, b["messages"])
    # A whitespace-only part is never sent as its own block.
    ws = "   \n\n" + REST
    assert _claude_body(ws, cache_prefix=5)["messages"][0]["content"] == ws
    config.PROMPT_CACHING = False
    try:
        off = _claude_body(cache_prefix=len(HEAD))
    finally:
        config.PROMPT_CACHING = True
    assert off["messages"] == [{"role": "user", "content": PROMPT}], off["messages"]
    assert "cache_control" not in json.dumps(off), off
    print("  2. claude: no / bad prefix, whitespace part or caching off -> flat turn OK")


class _Rec(Provider):
    """Records the kwargs each complete() got."""

    calls: list = []  # noqa: RUF012
    SUPPORTS_CACHE_PREFIX = True

    def complete(self, prompt, system=None, task=None, payload=None, **kw):
        type(self).calls.append(dict(kw))
        self.last_usage = {"input_tokens": 1, "output_tokens": 1}
        return "ok"


class _RecPlain(_Rec):
    calls: list = []  # noqa: RUF012
    SUPPORTS_CACHE_PREFIX = False


def test_run_completion_threading():
    register_provider("sgcache_rec", _Rec())
    register_provider("sgcache_plain", _RecPlain())

    def run(name, **kw):
        cls = _Rec if name == "sgcache_rec" else _RecPlain
        cls.calls.clear()
        res = run_completion(
            ProviderSpec(provider=name, model="m", retry_max=0, backoff_base=0.0),
            PROMPT,
            system=SYSTEM,
            task="translate",
            **kw,
        )
        assert res.get("error") is None, res
        return cls.calls[-1]

    assert run("sgcache_rec", cache_prefix=len(HEAD)).get("cache_prefix") == len(HEAD)
    assert "cache_prefix" not in run("sgcache_rec")
    for bad in (0, len(PROMPT), len(PROMPT) + 1):
        assert "cache_prefix" not in run("sgcache_rec", cache_prefix=bad), bad
    assert "cache_prefix" not in run("sgcache_rec", cache_prefix=len(HEAD), history=[])
    plain_with = run("sgcache_plain", cache_prefix=len(HEAD))
    plain_without = run("sgcache_plain")
    assert "cache_prefix" not in plain_with and plain_with == plain_without, plain_with
    print("  3. run_completion: cache_prefix only to a capable provider, in range, no history OK")


def test_redaction_skips_prefix():
    from app.services import pii_boundary

    register_provider("sgcache_rec", _Rec())
    _Rec.calls.clear()
    res = pii_boundary.call_with_redaction(
        True,
        run_completion,
        ProviderSpec(provider="sgcache_rec", model="m", retry_max=0, backoff_base=0.0),
        PROMPT,
        system=SYSTEM,
        task="translate",
        cache_prefix=len(HEAD),
    )
    assert res.get("error") is None, res
    assert "cache_prefix" not in _Rec.calls[-1], _Rec.calls[-1]
    print("  5. PII redaction on: no cache prefix (redaction changes the text lengths) OK")


def test_step_prompt_head():
    from app.services import prompts

    ctx = {
        "context": "CTX\n\n",
        "style_guide": "<style_guide>G</style_guide>\n\n",
        "source_locale": "en-US",
        "target_locale": "es-ES",
        "glossary": "cart -> carrito",
        "text": "Hello",
    }
    tpl = (
        "{context}{style_guide}Translate from {source_locale} to {target_locale}.\n"
        "{glossary}\n{text}"
    )
    head = prompts.step_prompt_head(tpl, ctx)
    want = "CTX\n\n<style_guide>G</style_guide>\n\nTranslate from en-US to es-ES.\n"
    assert head == want, head
    full, _ = prompts.render_step_prompt(tpl, ctx)
    assert full.startswith(head) and len(full) > len(head)
    assert prompts.step_prompt_head("{text} then {style_guide}", ctx) == ""
    # A placeholder the context does not know stays literal, so it is part of the head.
    assert prompts.step_prompt_head("{unknown} {text}", ctx) == "{unknown} "
    print("  6. step_prompt_head: rendered template up to the first per-segment placeholder OK")


def test_other_provider_byte_identical():
    bodies = []
    for kw in ({}, {"cache_prefix": len(HEAD)}):
        cap: dict = {}
        with _Patched(cap):
            res = run_completion(
                ProviderSpec(provider="openai", model="gpt-5-mini", retry_max=0, backoff_base=0.0),
                PROMPT,
                system=SYSTEM,
                task="translate",
                **kw,
            )
        assert res.get("error") is None, res
        bodies.append(cap["openai"])
    assert bodies[0] == bodies[1], "openai body unchanged by a cache prefix"
    assert not getattr(OpenAIProvider, "SUPPORTS_CACHE_PREFIX", False)
    print("  4. openai: same request body with or without a cache prefix OK")


def main() -> None:
    from app.db import init_db

    init_db()
    test_claude_split()
    test_claude_unchanged_cases()
    test_run_completion_threading()
    test_other_provider_byte_identical()
    test_redaction_skips_prefix()
    test_step_prompt_head()
    print("STYLE GUIDE CACHE OK")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        _fail(f"assertion: {exc}")

"""Check that the configured OpenAI-compatible model server can run agent_core.

Uses agent_core's own provider, NLU and mounted config, so it tests the requests
the agent really sends. It calls only the model server: no Signals, no caller data.

Run on the VM, from automation/deploy/shared-vm:

    docker compose exec -T agent_core python - < bin/check_model.py

Exits 0 when every check passes, 1 otherwise.
"""

import asyncio
import logging
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.getcwd())

import yaml

from src.chat_provider import build_chat_provider
from src.chat_provider.base import ToolUseRequested
from src.chat_provider.types import (
    ChatRequest, Message, SystemPrompt, TextBlock, ToolDefinition, ToolResultBlock,
)
from src.identity import render_identity
from src.manager_agent import HOW_TO_READ_CONTEXT
from src.orchestrator import AgentCore
from src.output.contract import render_output_contract
from src.understanding.config import DialogueActConfig
from src.understanding.dialogue_act_nlu import DialogueActNLU

# Room for what the static prompt does not include: caller state, recent turns,
# known facts and a page of job results.
DYNAMIC_HEADROOM = 4000
ASK_JOBS = "ನನಗೆ ಹುಬ್ಬಳ್ಳಿಯಲ್ಲಿ ಎಲೆಕ್ಟ್ರಿಷಿಯನ್ ಕೆಲಸ ಬೇಕು"  # I want an electrician job in Hubballi
TOOL_SYSTEM = "You help callers find jobs. When the trade and city are known, call fetch_jobs. Reply in Kannada."

logging.getLogger().setLevel(logging.ERROR)
failures = 0


def report(name: str, ok: bool, detail: str) -> None:
    """Print one result line and count failures."""
    global failures
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}", flush=True)


def load_config() -> dict:
    """Merge framework and domain config as main.py does (importing main starts the app)."""
    def merge(base: dict, override: dict) -> dict:
        both = {k: merge(base[k], v) for k, v in override.items()
                if isinstance(v, dict) and isinstance(base.get(k), dict)}
        return {**base, **override, **both}

    domain = os.path.join(os.environ["CONFIG_FOLDER"], "agent_core.yaml")
    with open("config/dpg.yaml", encoding="utf-8") as dpg, open(domain, encoding="utf-8") as dom:
        return merge(yaml.safe_load(dpg), yaml.safe_load(dom))


def user(text: str) -> Message:
    return Message(role="user", content=[TextBlock(text=text)])


def system(text: str) -> SystemPrompt:
    return SystemPrompt(blocks=[TextBlock(text=text)])


async def stream(provider, request: ChatRequest) -> tuple[str, list, float | None, float]:
    """Return (text, tool_calls, seconds to first text, total seconds)."""
    start, first, parts, calls = time.time(), None, [], []
    try:
        async for piece in provider.stream(request):
            first = first or time.time() - start
            parts.append(piece)
    except ToolUseRequested as exc:
        calls = exc.tool_calls
    return "".join(parts), calls, first, time.time() - start


def check_server(provider, model: str) -> int | None:
    """Check the model is served; return its context length when reported."""
    served = {m.id: m for m in provider._client.models.list().data}
    limit = getattr(served.get(model), "max_model_len", None)
    report("model served", model in served, f"{model}; server has {sorted(served)}; max_model_len={limit}")
    return limit


def check_context(provider, config: dict, tools: dict, reply: int, limit: int | None) -> None:
    """Send the largest static prompt in the workflow with the real reply cap."""
    workflow, channel = config["agent_workflow"], config["channels"]["bridge"]
    step = max(workflow["subagents"], key=lambda s: len(s.get("system_prompt") or ""))
    prompt = "\n\n".join([
        workflow["agent_system_prompt"], render_identity(config.get("identity")),
        channel.get("system_prompt_suffix", ""), render_output_contract(channel.get("output_contract")),
        HOW_TO_READ_CONTEXT, step["system_prompt"],
    ])
    response = provider.call(ChatRequest(
        messages=[user(ASK_JOBS)], system=system(prompt), max_tokens=reply,
        tools=[tools[t] for t in step.get("tools") or [] if t in tools]))
    if response.stop_reason == "error":
        report("context size", False, f"largest step '{step['id']}' rejected: {response.error_message}")
        return
    used = response.usage.input_tokens or 0
    need = used + reply + DYNAMIC_HEADROOM
    report("context size", bool(limit) and need <= limit,
           f"step '{step['id']}' prompt={used} + reply={reply} + headroom={DYNAMIC_HEADROOM} = {need}, "
           f"server limit={limit or 'not reported, confirm with VoicERA'}")


def check_thinking(provider, model: str) -> None:
    """Thinking must be off: it delays speech and can leak into it."""
    message = provider._client.chat.completions.create(
        model=model, max_completion_tokens=200,
        messages=[{"role": "user", "content": "What is 17 times 3? Answer with the number."}],
    ).choices[0].message
    thought = getattr(message, "reasoning", None) or getattr(message, "reasoning_content", None)
    text = message.content or ""
    report("thinking off", not thought and bool(text) and "<|" not in text and "thought" not in text.lower(),
           f"content={text[:80]!r} reasoning={'present' if thought else 'none'}")


async def check_tools(provider, tool: ToolDefinition, reply: int) -> None:
    """Streamed auto call, streamed named call, then a spoken answer from the result."""
    calls = []
    for choice in ("auto", tool.name):
        text, calls, _, total = await stream(provider, ChatRequest(
            messages=[user(ASK_JOBS)], system=system(TOOL_SYSTEM), tools=[tool],
            tool_choice=choice, max_tokens=reply))
        ok = len(calls) == 1 and calls[0].tool_name == tool.name and bool(calls[0].input)
        report(f"streamed tool call ({'auto' if choice == 'auto' else 'named'})", ok,
               f"calls={[(c.tool_name, c.input) for c in calls]} text={text[:80]!r} {total:.2f}s")
    if not calls:
        report("answer after tool result", False, "skipped: no tool call to answer")
        return
    result = '{"jobs":[{"title":"Electrician","company":"Test Works","city":"Hubballi","salary_min":15000}]}'
    text, more, first, total = await stream(provider, ChatRequest(
        messages=[user(ASK_JOBS), Message(role="assistant", content=[calls[0]]),
                  Message(role="user", content=[ToolResultBlock(tool_use_id=calls[0].tool_use_id, content=result)])],
        system=system(TOOL_SYSTEM), tools=[tool], max_tokens=reply))
    report("answer after tool result", bool(text.strip()) and not more,
           f"first text {first or 0:.2f}s, total {total:.2f}s, {text[:160]!r}")


def check_nlu(config: dict) -> None:
    """Classify with the real NLU prompt, strict JSON schema and timeout."""
    cfg = DialogueActConfig.from_config(config)
    provider = AgentCore._build_dialogue_act_provider(SimpleNamespace(_config=config, _dialogue_cfg=cfg))
    nlu = DialogueActNLU(cfg, provider)
    for text in (ASK_JOBS, "ಹೌದು", "ಮನುಷ್ಯರ ಜೊತೆ ಮಾತಾಡಿಸಿ"):  # job request, yes, wants a human
        result, reason, ms = nlu.classify(f"pending: none\ncaller: {text}")
        report("NLU JSON schema", reason is None, f"{ms}ms {reason or result} for {text!r}")


def guarded(name: str, func, *args):
    """Run one check; an exception fails that check and the rest still run."""
    try:
        result = func(*args)
        return asyncio.run(result) if asyncio.iscoroutine(result) else result
    except Exception as exc:  # noqa: BLE001
        report(name, False, f"{type(exc).__name__}: {str(exc)[:300]}")
        return None


def main() -> int:
    """Run every check against the configured server."""
    if not os.environ.get("OPENAI_BASE_URL"):
        print("OPENAI_BASE_URL is not set, so this would call OpenAI. Is docker-compose.gemma.yml in COMPOSE_FILE?")
        return 1
    config = load_config()
    agent = config["agent"]
    model, reply = agent["primary_model"], config["channels"]["bridge"].get("max_tokens") or 4096
    provider = build_chat_provider(agent)
    tools = {c["name"]: ToolDefinition(**{k: c[k] for k in ("name", "description", "input_schema")})
             for group in config["connectors"].values() for c in group or [] if "input_schema" in c}
    print(f"server={provider._client.base_url} model={model}")

    limit = guarded("model served", check_server, provider, model)
    guarded("context size", check_context, provider, config, tools, reply, limit)
    guarded("thinking off", check_thinking, provider, model)
    guarded("tool calls", check_tools, provider, tools["fetch_jobs"], reply)
    guarded("NLU JSON schema", check_nlu, config)
    print(f"\n{failures} check(s) failed" if failures else "\nAll checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

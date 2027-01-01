"""Run Claude in a clone of a repository, through the Claude Agent SDK.

The SDK runs Claude Code, which brings the tools for reading, searching and
editing files. They are confined to the clone. The only way to run anything is
the `run_command` tool defined here, and that goes through the sandbox.
"""

from __future__ import annotations

import asyncio
import importlib.util
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cost import Spend, reported_spend, session_spend
from .sandbox import Sandbox
from .trace import session_files

READ_TOOLS = ["Read", "Glob", "Grep"]
EDIT_TOOLS = ["Edit", "Write"]
COMMAND_TOOL = "mcp__workspace__run_command"
COMMAND_TIMEOUT = 300  # seconds for one command the agent runs
MAX_TURNS = 200

# Claude Code would inherit these from the service. It has no use for them.
_WITHHELD = ("JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_WEBHOOK_SECRET", "GITHUB_TOKEN", "GH_TOKEN")


class AgentError(Exception):
    pass


@dataclass(frozen=True)
class AgentResult:
    ok: bool
    text: str  # the agent's closing message, or why it stopped
    session_id: str | None
    cost_usd: float  # of this run alone, as an estimate at list prices
    data: Any = None  # the answer, when a schema was given
    temporary: bool = False  # whether it stopped for a reason that may pass, such as a lost connection
    spend: Spend | None = None  # the cost with its tokens
    approximate: bool = False  # whether the spend was worked out from the saved session


def require_sdk() -> None:
    if importlib.util.find_spec("claude_agent_sdk") is None:
        raise AgentError("the Claude Agent SDK is not installed. Run: pip install -e '.[work]'")


def run_agent(prompt: str, sandbox: Sandbox, **options) -> AgentResult:
    """Run Claude once in the sandbox's folder. See `_run_agent` for the options."""
    require_sdk()
    return asyncio.run(_run_agent(prompt, sandbox, **options))


async def _run_agent(
    prompt: str,
    sandbox: Sandbox,
    *,
    system_prompt: str,
    state: Path,  # where Claude Code keeps its sessions
    model: str,
    budget_usd: float,
    timeout: float,
    edits: bool,  # whether it may change files
    session_id: str | None = None,  # continues an earlier run
    schema: dict[str, Any] | None = None,  # asks for the answer as data of this shape
) -> AgentResult:
    from claude_agent_sdk import (
        AssistantMessage, ClaudeAgentOptions, ClaudeSDKError, ResultMessage, create_sdk_mcp_server, query, tool,
    )

    deadline = time.monotonic() + timeout
    writable = "the repository's folder and $TMPDIR" if edits else "$TMPDIR"

    @tool(
        "run_command",
        "Run a bash command in the repository's folder and get its exit code and output. "
        f"There is no internet access, and only {writable} can be written to.",
        {"command": str},
    )
    async def run_command(arguments):
        limit = min(COMMAND_TIMEOUT, deadline - time.monotonic())
        result = await asyncio.to_thread(sandbox.run, arguments["command"], limit)
        status = "stopped: it took too long" if result.exit_code is None else f"exit code {result.exit_code}"
        return {"content": [{"type": "text", "text": f"{status}\n{result.output}"}]}

    options = ClaudeAgentOptions(
        cwd=sandbox.folder,
        model=model,
        system_prompt=system_prompt,
        tools=READ_TOOLS + (EDIT_TOOLS if edits else []),
        mcp_servers={"workspace": create_sdk_mcp_server("workspace", tools=[run_command])},
        strict_mcp_config=True,
        # Whatever is not allowed here is refused, because nobody is there to ask.
        allowed_tools=[COMMAND_TOOL] + (["Edit(./**)"] if edits else []),
        permission_mode="dontAsk",
        # The repository's own Claude settings may contain hooks, which run outside the sandbox.
        setting_sources=[],
        extra_args={"restricted": None},
        max_turns=MAX_TURNS,
        max_budget_usd=budget_usd,
        resume=session_id,
        output_format={"type": "json_schema", "schema": schema} if schema else None,
        env={**dict.fromkeys(_WITHHELD, ""), "CLAUDE_CONFIG_DIR": str(state)},
    )
    # Claude Code reports a session as a whole, so what it used earlier is taken off.
    before = {file: session_spend(file) for file in session_files(state)}
    earlier = sum((spend for file, spend in before.items() if file.stem == session_id), Spend())
    result, calls, stopped, temporary = None, set(), None, False
    try:
        async with asyncio.timeout(timeout):
            async for message in query(prompt=prompt, options=options):
                if isinstance(message, AssistantMessage):
                    calls.add(message.message_id)
                elif isinstance(message, ResultMessage):
                    result = message
    except TimeoutError:
        stopped = "the time limit was reached"
    except ClaudeSDKError as error:
        # The SDK may raise after it has delivered a result that says what went wrong.
        stopped, temporary = f"Claude Code failed: {error}", True
    if result is None:
        spend = sum((session_spend(file) - before.get(file, Spend()) for file in session_files(state)), Spend())
        return AgentResult(
            False, stopped or "Claude Code ended without a result", session_id, spend.cost_usd or 0.0,
            temporary=temporary or stopped is None, spend=spend, approximate=True,
        )
    spend = reported_spend(len(calls) + earlier.calls, result.model_usage or {}, result.total_cost_usd) - earlier
    timed_out = stopped is not None and not temporary
    return AgentResult(
        ok=result.subtype == "success" and not result.is_error and not timed_out,
        text=stopped if timed_out else result.result or "; ".join(result.errors or []) or result.subtype,
        session_id=result.session_id,
        cost_usd=spend.cost_usd or 0.0,
        data=result.structured_output,
        # Reaching a limit has a subtype of its own. This is a failed call to the API.
        temporary=result.subtype == "success" and result.is_error,
        spend=spend,
    )

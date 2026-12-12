"""Malformed tool-call arguments repaired before validation, and counted (#2105).

A model sometimes sends a call whose JSON is broken - a trailing comma, single
quotes, an object cut short. Pydantic AI rejects it and the model retries, and
each retry is a paid request. Open-weight models served by Ollama or vLLM do it
far more often than frontier ones, and they are much of why a deployment is
self-hosted at all.

So every agent repairs a call's arguments with `json-repair` before they are
validated. Only the syntax: a missing field or a wrong type still fails
validation, and a repaired call goes on through the same approval gate and
guardrails as any other, which see the repaired arguments.

A call that sends no argument object at all - `null`, or an empty string - is
read as `{}`. Qwen served by vLLM calls a tool that takes no arguments that way:
its tool parser `json.dumps` whatever stood in the arguments' place, so a missing
object arrives as `"null"`. A tool that takes arguments still fails validation
for the fields it is missing; any other non-object value is still refused.

The count is kept per run, so run history - and the per-model breakdown beside
it - shows which models needed it. The repair's span carries no arguments.
"""

from dataclasses import dataclass, field

from pydantic_ai import RunContext
from pydantic_ai.capabilities import RawToolArgs, ValidatedToolArgs, WrapToolValidateHandler
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai_harness.repair_tool_arguments import RepairToolArguments

from app.agents.deps import AgentDeps

_NO_ARGUMENTS = "{}"


def _no_arguments(args: RawToolArgs) -> bool:
    """Whether a call sent nothing in place of its argument object.

    Blank text, JSON `null`, or a JSON string holding only spaces.
    """
    if not isinstance(args, str):
        return False
    text = args.strip()
    if text in ("", "null"):
        return True
    return len(text) >= 2 and text[0] == text[-1] == '"' and not text[1:-1].strip()


@dataclass
class RepairTally:
    """How many of one run's tool calls arrived malformed and were repaired."""

    count: int = 0


@dataclass
class CountedRepair(RepairToolArguments[AgentDeps]):
    """`RepairToolArguments`, counting each repaired call that then validated.

    Counted once every validation check passes, not when the syntax is fixed:
    arguments that still fail their schema need a correction, and counting them
    would claim a retry saved that was not.
    """

    tally: RepairTally = field(default_factory=RepairTally)
    _repaired: set[str] = field(default_factory=set, init=False, repr=False)

    async def before_tool_validate(
        self,
        ctx: RunContext[AgentDeps],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: RawToolArgs,
    ) -> RawToolArgs:
        if _no_arguments(args):
            # Written back as `RepairToolArguments` writes its repairs, so later
            # requests replay the arguments that ran; without its provider item ID,
            # which OpenAI Responses would replay instead.
            call.args = _NO_ARGUMENTS
            call.id = None
            self._repaired.add(call.tool_call_id)
            return _NO_ARGUMENTS
        repaired = await super().before_tool_validate(ctx, call=call, tool_def=tool_def, args=args)
        if repaired != args:
            self._repaired.add(call.tool_call_id)
        return repaired

    async def wrap_tool_validate(
        self,
        ctx: RunContext[AgentDeps],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: RawToolArgs,
        handler: WrapToolValidateHandler,
    ) -> ValidatedToolArgs:
        try:
            validated = await handler(args)
            # Wrapper checks, including an MCP server's advertised schema, run
            # after after_tool_validate hooks. Count only once they accept too.
            if call.tool_call_id in self._repaired:
                self.tally.count += 1
            return validated
        finally:
            self._repaired.discard(call.tool_call_id)

"""A queued API run as it is written, for whoever may poll it.

`POST /agents/{id}/run` with `Prefer: respond-async` answers a request to poll,
and a poll answers nothing until the run has finished: a caller that shows the
answer to a person - an app's chat window - showed a spinner for the whole run.
So the worker keeps the run's frames as a chat turn's are kept (`live_turn`),
named after the request's attempt, and `GET /run-requests/{id}/events` sends
them as Server-Sent Events.

Only what a person reading the answer needs leaves: the text as it is written,
each tool call as a step with its name, running and then done or failed, and
the request's status. Never the reasoning, a call's arguments or its result,
nor a call its agent keeps private (`tool_visibility`): a key reads what the
console's chat shows somebody who may not see the agent's configuration, and
less. The stream ends with `done`, which carries what the poll answers then.

The events, each `event: <name>` with a JSON `data:` line:

- `status` `{"status": "queued" | "running"}`
- `text` `{"delta": "..."}`
- `rewind` `{"length": n}`: a model request was tried again, so the text
  written since it began is cut back to its first `n` characters
- `step` `{"id": "...", "name": "...", "state": "running" | "done" | "failed"}`
- `done` `{"status", "error", "result"}`, as `GET /run-requests/{id}` answers

`text`, `rewind` and `step` carry `id:`, the turn's frame number, which a
reader sends back as `Last-Event-ID` to resume after it. Without Redis, or once
the turn's trace has expired, only `status` and `done` are sent.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any
from uuid import UUID

from app.schemas.agent import RunRequestRead
from app.services import live_turn
from app.services.run_stream import RunFrames
from app.services.tool_visibility import shown_as
from app.worker.jobs import RunAgent

HEARTBEAT_SECONDS = 15.0
"""How often a quiet stream says it is still open, so no proxy closes it."""

POLL_SECONDS = 1.0
"""How often a request nobody is writing yet - queued, or just finishing - is read again."""

LIMIT_SECONDS = float(live_turn.TTL_SECONDS)
"""How long one stream lasts at most; a reader still waiting reconnects."""

OPEN = frozenset({"queued", "running"})
"""A request's statuses before it has an answer."""

FAILED_OUTCOMES = frozenset({"failed", "retried"})
"""A tool result's outcomes that make its step a failed one."""

type Poll = Callable[[], Awaitable[tuple[RunRequestRead, UUID | None]]]
"""Reads the request again: its state, and its running attempt's token, if any."""


def _label(token: UUID) -> str:
    return f"run-request:{token}"


@contextlib.asynccontextmanager
async def traced(job: RunAgent) -> AsyncGenerator[RunFrames | None]:
    """Keep the frames of a queued run, findable by its attempt; `None` when they cannot be.

    A request that was never claimed by the queue (`execution_token` unset) and
    a deployment without Redis run as before, unwatched.
    """
    if job.execution_token is None:
        yield None
        return
    turn = await live_turn.begin(str(job.conversation_id))
    if turn is None:
        yield None
        return
    await live_turn.label(turn, _label(job.execution_token))

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        await live_turn.publish(turn, kind, payload)

    try:
        yield RunFrames(emit=emit, prompt=job.prompt)
    finally:
        await live_turn.end(turn)


class _Reading:
    """Turns a chat turn's frames into the events a run request's reader is sent."""

    def __init__(self) -> None:
        self.length = 0
        self.mark = 0
        self.steps: set[str] = set()

    def read(self, frame: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        kind, data = frame.get("type"), frame.get("data")
        if not isinstance(data, dict):
            return []
        if kind == "model_request_start":
            self.mark = self.length
        elif kind == "text_delta" and isinstance(content := data.get("content"), str):
            self.length += len(content)
            return [("text", {"delta": content})] if content else []
        elif kind == "response_replaced":
            self.length = self.mark
            return [("rewind", {"length": self.mark})]
        elif kind == "tool_call":
            return self._started(data)
        elif kind == "tool_result":
            call_id = data.get("tool_call_id")
            if isinstance(call_id, str) and call_id in self.steps:
                failed = data.get("outcome") in FAILED_OUTCOMES
                return [("step", {"id": call_id, "state": "failed" if failed else "done"})]
        return []

    def _started(self, data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        call_id, name = data.get("tool_call_id"), data.get("tool_name")
        if (
            not isinstance(call_id, str)
            or not isinstance(name, str)
            or call_id in self.steps
            or shown_as(data.get("ui_visibility")) == "private"
        ):
            return []
        self.steps.add(call_id)
        return [("step", {"id": call_id, "name": name, "state": "running"})]


def _event(name: str, data: dict[str, Any], seq: int | None = None) -> str:
    head = f"id: {seq}\n" if seq is not None else ""
    return f"{head}event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _done(request: RunRequestRead) -> str:
    return _event(
        "done",
        {
            "status": request.status,
            "error": request.error,
            "result": None
            if request.result is None
            else request.result.model_dump(mode="json", by_alias=True),
        },
    )


HEARTBEAT = ": still here\n\n"


async def _next(frames: AsyncGenerator[dict[str, Any]]) -> dict[str, Any]:
    return await anext(frames)


async def _beating(frames: AsyncGenerator[dict[str, Any]]) -> AsyncGenerator[dict[str, Any] | None]:
    """The frames, with a `None` after each quiet `HEARTBEAT_SECONDS`; closes them when done."""
    pending: asyncio.Task[dict[str, Any]] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.create_task(_next(frames))
            done, _ = await asyncio.wait({pending}, timeout=HEARTBEAT_SECONDS)
            if not done:
                yield None
                continue
            task, pending = pending, None
            try:
                frame = task.result()
            except StopAsyncIteration:
                return
            yield frame
    finally:
        if pending is not None:
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pending
        await frames.aclose()


async def stream(poll: Poll, *, after: int = 0) -> AsyncGenerator[str]:
    """The request's events until it has finished, or `LIMIT_SECONDS` have passed.

    `after` is the reader's `Last-Event-ID`: frames up to it are read, so the
    steps they started are known, but not sent again.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LIMIT_SECONDS
    request, token = await poll()
    if request.status not in OPEN:
        yield _done(request)
        return
    status = request.status
    yield _event("status", {"status": status})
    reading = _Reading()
    followed: set[UUID] = set()
    beat = loop.time() + HEARTBEAT_SECONDS
    while loop.time() < deadline:
        if token is not None and token not in followed:
            turn = await live_turn.labelled(_label(token))
            if turn is not None:
                followed.add(token)
                frames = live_turn.follow(str(request.conversation_id), turn)
                async with contextlib.aclosing(_beating(frames)) as beating:
                    async for frame in beating:
                        if frame is None:
                            yield HEARTBEAT
                            continue
                        seq = frame["seq"]
                        for name, data in reading.read(frame):
                            if seq > after:
                                yield _event(name, data, seq)
                        if loop.time() >= deadline:
                            return
                beat = loop.time() + HEARTBEAT_SECONDS
        request, token = await poll()
        if request.status not in OPEN:
            yield _done(request)
            return
        if request.status != status:
            status = request.status
            yield _event("status", {"status": status})
        if loop.time() >= beat:
            beat = loop.time() + HEARTBEAT_SECONDS
            yield HEARTBEAT
        await asyncio.sleep(POLL_SECONDS)


def last_event_id(header: str | None) -> int:
    """A reader's `Last-Event-ID` as the frame number to resume after; 0 for anything else."""
    if header is None or not header.strip().isdigit():
        return 0
    return int(header.strip())

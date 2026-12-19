"""A queued API run followed as it is written: its frames kept by the worker, sent as events.

Redis is the in-memory stand-in of `tests/test_live_turn.py`, so the worker's
trace and the reader's follow meet as they do between two processes.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import NotFoundError
from app.core.permissions import AuthContext
from app.repositories.background_job import api_attempt_token
from app.schemas.agent import AgentRunResult, RunRequestRead, RunRequestStatus
from app.services import live_turn, run_request_events
from app.services.api_runs import ApiRunService
from app.worker.jobs import RUN_AGENT, RunAgent
from tests.test_live_turn import _Store
from tests.test_live_turn import store as store  # the fixture, by name

pytestmark = pytest.mark.anyio

_CONVERSATION = uuid.uuid4()
_TOKEN = uuid.uuid4()


def _job(token: uuid.UUID | None = _TOKEN) -> RunAgent:
    return RunAgent(
        agent_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        api_key_id=uuid.uuid4(),
        prompt="What changed this week?",
        conversation_id=_CONVERSATION,
        environment_id=None,
        file_ids=[],
        digest="d",
        execution_token=token,
    )


def _request(status: RunRequestStatus = "running", *, output: str | None = None) -> RunRequestRead:
    return RunRequestRead(
        id=uuid.uuid4(),
        status=status,
        conversation_id=_CONVERSATION,
        created_at=datetime(2026, 12, 19, tzinfo=UTC),
        finished_at=None,
        error="it broke" if status == "failed" else None,
        result=None
        if output is None
        else AgentRunResult(
            run_id=uuid.uuid4(),
            output=output,
            status="completed",
            input_tokens=1,
            output_tokens=1,
        ),
    )


def _polls(*answers: tuple[RunRequestRead, uuid.UUID | None]) -> run_request_events.Poll:
    """Each read answers the next state, and the last one from then on."""
    queue = list(answers)

    async def poll() -> tuple[RunRequestRead, uuid.UUID | None]:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return poll


def _parsed(chunks: list[str]) -> list[tuple[str, Any]]:
    """Each event as `(name, data)`, a heartbeat as `("beat", None)`."""
    events: list[tuple[str, Any]] = []
    for chunk in chunks:
        if chunk.startswith(":"):
            events.append(("beat", None))
            continue
        fields = dict(line.split(": ", 1) for line in chunk.strip().splitlines())
        events.append((fields["event"], json.loads(fields["data"])))
    return events


async def _read(poll: run_request_events.Poll, *, after: int = 0) -> list[tuple[str, Any]]:
    return _parsed([chunk async for chunk in run_request_events.stream(poll, after=after)])


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_request_events, "POLL_SECONDS", 0)


async def _write_turn(frames: list[tuple[str, dict[str, Any]]]) -> None:
    """A worker's whole turn, kept before anybody follows it."""
    async with run_request_events.traced(_job()) as run:
        assert run is not None
        for kind, payload in frames:
            await run.emit(kind, payload)


_TURN = [
    ("user_prompt_processed", {"prompt": "What changed this week?"}),
    ("model_request_start", {}),
    ("thinking_delta", {"index": 0, "content": "secret reasoning"}),
    ("text_delta", {"index": 1, "content": "Let me "}),
    ("response_replaced", {"attempt": 2}),
    ("text_delta", {"index": 1, "content": "Checking."}),
    ("tool_call", {"tool_call_id": "c1", "tool_name": "search", "args": {"q": "week"}}),
    ("tool_call", {"tool_call_id": "c1", "tool_name": "search", "args": {"q": "week"}}),
    (
        "tool_call",
        {"tool_call_id": "c2", "tool_name": "vault", "args": {}, "ui_visibility": "private"},
    ),
    ("tool_result", {"tool_call_id": "c2", "content": "hidden"}),
    ("tool_result", {"tool_call_id": "c1", "content": "three results"}),
    ("tool_call", {"tool_call_id": "c3", "tool_name": "fetch", "args": {}}),
    ("tool_result", {"tool_call_id": "c3", "content": "failed", "outcome": "retried"}),
    ("model_request_start", {}),
    ("text_delta", {"index": 0, "content": " Done."}),
    ("text_delta", {"index": 0, "content": ""}),
]


class TestTheWorkerKeepsTheRun:
    async def test_a_request_never_claimed_runs_unwatched(self, store: _Store) -> None:
        async with run_request_events.traced(_job(token=None)) as frames:
            assert frames is None
        assert store.lists == {}

    async def test_without_redis_it_runs_unwatched(self) -> None:
        async with run_request_events.traced(_job()) as frames:
            assert frames is None

    async def test_its_frames_are_kept_under_the_attempt_and_closed(self, store: _Store) -> None:
        await _write_turn([("text_delta", {"index": 0, "content": "Hi"})])

        token = await live_turn.labelled(f"run-request:{_TOKEN}")
        assert token is not None
        trace = [json.loads(raw) for raw in store.lists[f"turn:{_CONVERSATION}:{token}:trace"]]
        assert [frame["type"] for frame in trace] == ["text_delta", live_turn.END]

    async def test_the_worker_streams_a_claimed_run_into_its_trace(self, store: _Store) -> None:
        job = _job()
        ctx = AuthContext(user_id=job.user_id, organization_id=job.organization_id, role="member")
        run = SimpleNamespace(
            id=uuid.uuid4(),
            status="completed",
            cost_usd=0,
            cost_is_partial=False,
            partial_reason=None,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
        )
        with (
            patch.object(ApiRunService, "_context", new=AsyncMock(return_value=ctx)),
            patch(
                "app.services.api_runs.ConversationService.for_api_run",
                new=AsyncMock(return_value=(job.conversation_id, None)),
            ),
            patch("app.services.api_runs.load_attached_files", new=AsyncMock(return_value=[])),
            patch(
                "app.services.api_runs.AgentRunnerService.execute",
                new=AsyncMock(return_value=("Done", run)),
            ) as execute,
            patch(
                "app.services.api_runs.AgentRunnerService.parked_calls",
                new=AsyncMock(return_value=[]),
            ),
        ):
            result = await ApiRunService(MagicMock()).run(job)

        assert result.output == "Done"
        assert execute.await_args is not None
        assert execute.await_args.kwargs["stream"] is not None
        assert await live_turn.labelled(f"run-request:{_TOKEN}") is not None


class TestFindingATurnByName:
    async def test_without_redis_nothing_is_named(self) -> None:
        turn = live_turn.Turn(str(_CONVERSATION), "t")
        await live_turn.label(turn, "a")
        assert await live_turn.labelled("a") is None

    async def test_a_name_finds_its_turn(self, store: _Store) -> None:
        await live_turn.label(live_turn.Turn(str(_CONVERSATION), "t1"), "a")
        assert await live_turn.labelled("a") == "t1"
        assert await live_turn.labelled("b") is None

    async def test_redis_failing_reads_as_no_turn(
        self, store: _Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store.fail = True
        await live_turn.label(live_turn.Turn(str(_CONVERSATION), "t1"), "a")
        assert "turn:label:a" not in store.values

        async def broken(_key: str) -> str | None:
            raise ConnectionError("redis went away")

        monkeypatch.setattr(store, "get", broken)
        assert await live_turn.labelled("a") is None


class TestFollowingTheRun:
    async def test_a_finished_request_is_answered_with_done_alone(self) -> None:
        events = await _read(_polls((_request("completed", output="Ready."), None)))

        assert [name for name, _ in events] == ["done"]
        assert events[0][1]["status"] == "completed"
        assert events[0][1]["result"]["output"] == "Ready."

    async def test_the_answer_its_steps_and_the_end_arrive_in_order(
        self, store: _Store, quick: None
    ) -> None:
        await _write_turn(_TURN)

        events = await _read(
            _polls(
                (_request("queued"), None),
                (_request("running"), _TOKEN),
                (_request("running"), _TOKEN),
                (_request("failed"), None),
            )
        )

        assert events == [
            ("status", {"status": "queued"}),
            ("status", {"status": "running"}),
            ("text", {"delta": "Let me "}),
            ("rewind", {"length": 0}),
            ("text", {"delta": "Checking."}),
            ("step", {"id": "c1", "name": "search", "state": "running"}),
            ("step", {"id": "c1", "state": "done"}),
            ("step", {"id": "c3", "name": "fetch", "state": "running"}),
            ("step", {"id": "c3", "state": "failed"}),
            ("text", {"delta": " Done."}),
            ("done", {"status": "failed", "error": "it broke", "result": None}),
        ]

    async def test_a_reader_resumes_after_the_last_event_it_read(
        self, store: _Store, quick: None
    ) -> None:
        await _write_turn(_TURN)
        poll = _polls((_request("running"), _TOKEN), (_request("completed"), None))
        chunks = [chunk async for chunk in run_request_events.stream(poll)]
        step = next(chunk for chunk in chunks if '"name":"search"' in chunk)
        seq = int(step.split("\n", 1)[0].removeprefix("id: "))

        events = await _read(
            _polls((_request("running"), _TOKEN), (_request("completed"), None)), after=seq
        )

        # The step started before the cut is still known: its end is sent.
        assert events[1] == ("step", {"id": "c1", "state": "done"})
        assert ("text", {"delta": "Checking."}) not in events

    async def test_a_run_nobody_keeps_is_answered_when_it_ends(
        self, store: _Store, quick: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(run_request_events, "HEARTBEAT_SECONDS", 0)

        events = await _read(
            _polls(
                (_request("running"), _TOKEN),
                (_request("running"), _TOKEN),
                (_request("completed", output="Ok"), None),
            )
        )

        assert [name for name, _ in events] == ["status", "beat", "done"]

    async def test_a_quiet_turn_is_kept_open_with_heartbeats(
        self, monkeypatch: pytest.MonkeyPatch, quick: None
    ) -> None:
        monkeypatch.setattr(run_request_events, "HEARTBEAT_SECONDS", 0.01)

        async def slow(_conversation: str, _token: str) -> AsyncGenerator[dict[str, Any]]:
            await asyncio.sleep(0.05)
            yield {"seq": 1, "type": "text_delta", "data": {"index": 0, "content": "Hi"}}

        monkeypatch.setattr(live_turn, "follow", slow)
        monkeypatch.setattr(live_turn, "labelled", AsyncMock(return_value="t"))

        events = await _read(_polls((_request("running"), _TOKEN), (_request("completed"), None)))

        assert events[1] == ("beat", None)
        assert ("text", {"delta": "Hi"}) in events
        assert events[-1][0] == "done"

    async def test_a_stream_ends_at_its_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def slow(_conversation: str, _token: str) -> AsyncGenerator[dict[str, Any]]:
            await asyncio.sleep(0.05)
            yield {"seq": 1, "type": "model_request_start", "data": {}}
            yield {"seq": 2, "type": "text_delta", "data": {"index": 0, "content": "late"}}

        monkeypatch.setattr(live_turn, "follow", slow)
        monkeypatch.setattr(live_turn, "labelled", AsyncMock(return_value="t"))
        monkeypatch.setattr(run_request_events, "LIMIT_SECONDS", 0.01)

        events = await _read(_polls((_request("running"), _TOKEN)))

        assert events == [("status", {"status": "running"})]

    async def test_a_stream_that_never_starts_following_ends_at_its_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(run_request_events, "LIMIT_SECONDS", 0)

        events = await _read(_polls((_request("queued"), None)))

        assert events == [("status", {"status": "queued"})]

    async def test_a_reader_that_leaves_closes_the_follow(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        closed = asyncio.Event()

        async def endless() -> AsyncGenerator[dict[str, Any]]:
            try:
                await asyncio.sleep(10)
                yield {}
            finally:
                closed.set()

        monkeypatch.setattr(run_request_events, "HEARTBEAT_SECONDS", 0.01)

        beating = run_request_events._beating(endless())
        assert await anext(beating) is None
        await beating.aclose()

        assert closed.is_set()


class TestReadingFrames:
    @pytest.mark.parametrize(
        "frame",
        [
            {"type": "text_delta", "data": "not an object"},
            {"type": "text_delta", "data": {"content": 3}},
            {"type": "tool_call", "data": {"tool_call_id": 1, "tool_name": "x"}},
            {"type": "tool_call", "data": {"tool_call_id": "c", "tool_name": None}},
            {"type": "tool_result", "data": {"tool_call_id": "unknown"}},
            {"type": "subagent_text_delta", "data": {"content": "delegate"}},
        ],
    )
    def test_what_a_reader_is_not_sent(self, frame: dict[str, Any]) -> None:
        assert run_request_events._Reading().read(frame) == []


@pytest.mark.parametrize(
    ("header", "after"), [(None, 0), ("", 0), ("abc", 0), (" 12 ", 12), ("-1", 0)]
)
def test_last_event_id_is_a_frame_number_or_nothing(header: str | None, after: int) -> None:
    assert run_request_events.last_event_id(header) == after


class TestPollingInASessionOfItsOwn:
    @pytest.fixture
    def session(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
        db = MagicMock()

        @asynccontextmanager
        async def context() -> AsyncGenerator[MagicMock]:
            yield db

        monkeypatch.setattr("app.services.api_runs.get_db_context", context)
        yield db

    @pytest.mark.parametrize(
        ("status", "started"), [("running", True), ("queued", False), ("running", False)]
    )
    async def test_only_the_running_attempt_is_named(
        self, session: MagicMock, status: str, started: bool
    ) -> None:
        job_payload = _job(token=None)
        ctx = AuthContext(
            user_id=job_payload.user_id, organization_id=job_payload.organization_id, role="member"
        )
        started_at = datetime(2026, 12, 19, 10, tzinfo=UTC) if started else None
        job = SimpleNamespace(
            id=uuid.uuid4(),
            kind=RUN_AGENT.kind,
            organization_id=job_payload.organization_id,
            payload=job_payload.model_dump(mode="json"),
            status=status,
            started_at=started_at,
            created_at=datetime(2026, 12, 19, tzinfo=UTC),
            finished_at=None,
            result=None,
            last_error=None,
        )
        with patch(
            "app.services.api_runs.background_job_repo.get", new=AsyncMock(return_value=job)
        ):
            request, token = await ApiRunService.poll(ctx, job.id)

        assert request.status == status
        assert token == (None if started_at is None else api_attempt_token(job.id, started_at))

    @pytest.mark.parametrize("whose", ["nobody", "someone_else"])
    async def test_someone_else_s_request_is_not_found(
        self, session: MagicMock, whose: str
    ) -> None:
        payload = _job(token=None)
        ctx = AuthContext(
            user_id=uuid.uuid4(), organization_id=payload.organization_id, role="member"
        )
        job = SimpleNamespace(
            id=uuid.uuid4(),
            kind=RUN_AGENT.kind,
            organization_id=payload.organization_id,
            payload=payload.model_dump(mode="json"),
        )
        with (
            patch(
                "app.services.api_runs.background_job_repo.get",
                new=AsyncMock(return_value=None if whose == "nobody" else job),
            ),
            pytest.raises(NotFoundError),
        ):
            await ApiRunService.poll(ctx, job.id)

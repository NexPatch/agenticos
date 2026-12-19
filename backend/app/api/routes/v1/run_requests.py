"""Polling an asynchronous agent run (#2219), or following it as it is written.

`POST /agents/{id}/run` with `Prefer: respond-async` answers `202` and a
`Location` naming one of these. Gated like the run itself, for a key, on what
it was issued for; whose request it is, is the service's to decide.
"""

from functools import partial
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from fastapi.responses import StreamingResponse

from app.api.deps import ApiRunSvc, Auth, key_needs
from app.api.public_api import PUBLIC
from app.core.permissions import Perm
from app.schemas.agent import RunRequestRead
from app.services import run_request_events
from app.services.api_runs import ApiRunService

router = APIRouter(dependencies=[PUBLIC])


@router.get(
    "/run-requests/{request_id}",
    response_model=RunRequestRead,
    dependencies=[Depends(key_needs(Perm.AGENTS_RUN))],
)
async def get_run_request(request_id: UUID, service: ApiRunSvc, ctx: Auth) -> Any:
    """Where a queued run is, and what it answered once it has finished.

    Only the person - or a key of the person - who asked can read it; anyone
    else's answers `404`. A correction consumed by an active run has terminal
    status `steered`: `steered_into_run_id` identifies that run and `result`
    is null.
    """
    return await service.get(ctx, request_id)


@router.get(
    "/run-requests/{request_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
    dependencies=[Depends(key_needs(Perm.AGENTS_RUN))],
)
async def follow_run_request(
    request_id: UUID,
    service: ApiRunSvc,
    ctx: Auth,
    last_event_id: Annotated[
        str | None, Header(description="The last `id:` read, to resume after it.")
    ] = None,
) -> Any:
    """The queued run as it is written, as Server-Sent Events.

    Who may read it is who may poll it: anyone else's answers `404` before the
    stream opens. Events: `status` (`queued`, `running`), `text` (`delta`, the
    answer as it is written), `rewind` (`length`: a model request was tried
    again, cut the text back), `step` (`id`, `name`, `state`: `running`, `done`
    or `failed`; never a call's arguments or result, nor a call the agent keeps
    private) and, last, `done` with the `status`, `error` and `result` the poll
    answers then. A comment line every 15 seconds keeps a quiet stream open; a
    stream lasts at most an hour, and `Last-Event-ID` resumes one.
    """
    await service.get(ctx, request_id)
    return StreamingResponse(
        run_request_events.stream(
            partial(ApiRunService.poll, ctx, request_id),
            after=run_request_events.last_event_id(last_event_id),
        ),
        media_type="text/event-stream",
        # Sent as each event is written: no proxy may hold it to compress or buffer.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

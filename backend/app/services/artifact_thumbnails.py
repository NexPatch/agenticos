"""Bounded, data-free preview images, stored once per version; callers authorize first.

A version is immutable and its preview is drawn without bindings or actions, so
one image is right for every reader who may open that version, for as long as
the version is kept. It is stored in `artifact_version_thumbnails` rather than
in a worker's memory: a deployment runs several API processes, and a copy per
process - short-lived and bounded - meant a render on almost every listing.

Two requests for the same undrawn version must not both render it. The first
takes a transaction-scoped advisory lock on the version and draws; the others
wait for it, bounded, and read the stored image once the lock is released by
the first one's commit. A render that failed is not stored - the next request
may succeed - but it is remembered in Redis for a minute, so a page whose render
keeps failing is not drawn again by every card and every retry meanwhile.
"""

import base64
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.redis import RedisClient
from app.core.exceptions import ConfigurationError, ExternalServiceError
from app.db.locks import LockScope, hold_name_within
from app.repositories import artifact as artifact_repo
from app.schemas.artifact import ArtifactThumbnailRead
from app.services import artifact_render

logger = logging.getLogger(__name__)

_MAX_BYTES = 16 * 1024 * 1024
"""An image larger than this is served but not stored."""

_LOCK_WAIT_MS = 20_000
"""How long a request waits for another one drawing the same version."""

_FAILED_TTL_SECONDS = 60
"""How long a failed render answers for the version without drawing it again."""


def _failed_key(version_id: UUID) -> str:
    return f"artifact-thumbnail:failed:{version_id}"


def _ready(version_id: UUID, image: bytes) -> ArtifactThumbnailRead:
    return ArtifactThumbnailRead(
        version_id=version_id,
        state="ready",
        image="data:image/jpeg;base64," + base64.b64encode(image).decode("ascii"),
    )


def _retry_later(version_id: UUID) -> ArtifactThumbnailRead:
    return ArtifactThumbnailRead(
        version_id=version_id, state="unavailable", image=None, retryable=True
    )


async def stored_thumbnail(
    db: AsyncSession,
    redis: RedisClient,
    version_id: UUID,
    draw: Callable[[], Awaitable[artifact_render.RenderRequest]],
) -> ArtifactThumbnailRead:
    """The version's stored preview, drawn and stored first when there is none.

    `draw` builds the render request, and is called only when the image has to
    be drawn. No record bindings or workflow actions may enter it: the image is
    shared by every reader of the version. A fresh access decision belongs to the
    calling ArtifactService, even for a stored image.

    Raises:
        ValueError: `draw` returned a request with bindings or for a PDF.
    """
    image = await artifact_repo.get_thumbnail(db, version_id)
    if image is not None:
        return _ready(version_id, image)
    if await redis.exists(_failed_key(version_id)):
        return _retry_later(version_id)
    if not await hold_name_within(
        db, LockScope.ARTIFACT_THUMBNAIL, str(version_id), wait_ms=_LOCK_WAIT_MS
    ):
        return _retry_later(version_id)
    # Drawn and committed by whoever held the lock while this request waited.
    image = await artifact_repo.get_thumbnail(db, version_id)
    if image is not None:
        return _ready(version_id, image)
    request = await draw()
    if request.bindings or request.output != "image":
        raise ValueError("Thumbnail renders must contain no live data and request an image")
    try:
        drawn = await artifact_render.render(request)
    except ConfigurationError:
        return ArtifactThumbnailRead(version_id=version_id, state="unavailable", image=None)
    except ExternalServiceError:
        reason = "renderer_error"
    else:
        if drawn.image is not None:
            if len(drawn.image) <= _MAX_BYTES:
                await artifact_repo.store_thumbnail(db, version_id=version_id, image=drawn.image)
            return _ready(version_id, drawn.image)
        reason = "deadline" if drawn.timed_out else "empty_image"
    logger.warning(
        "artifact_thumbnail_unavailable", extra={"version_id": str(version_id), "reason": reason}
    )
    await redis.set(_failed_key(version_id), reason, ttl=_FAILED_TTL_SECONDS)
    return _retry_later(version_id)

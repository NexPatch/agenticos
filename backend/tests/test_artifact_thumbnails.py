"""Static previews are stored once per version, shared across processes, and authorized first."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from app.core.exceptions import (
    AuthorizationError,
    ConfigurationError,
    ExternalServiceError,
    NotFoundError,
)
from app.services import artifact_thumbnails as thumbnails
from app.services.artifact import ArtifactService
from app.services.artifact_render import Rendered, RenderRequest

pytestmark = pytest.mark.anyio


class Store:
    """The `artifact_version_thumbnails` table and the failed-render keys, in memory."""

    def __init__(self) -> None:
        self.images: dict[UUID, bytes] = {}
        self.failed: dict[str, str] = {}
        self.locked = True

    async def get_thumbnail(self, _db: object, version_id: UUID) -> bytes | None:
        return self.images.get(version_id)

    async def store_thumbnail(self, _db: object, *, version_id: UUID, image: bytes) -> None:
        self.images.setdefault(version_id, image)

    async def hold(self, *_args: object, **_kwargs: object) -> bool:
        return self.locked


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    held = Store()
    monkeypatch.setattr(thumbnails.artifact_repo, "get_thumbnail", held.get_thumbnail)
    monkeypatch.setattr(thumbnails.artifact_repo, "store_thumbnail", held.store_thumbnail)
    monkeypatch.setattr(thumbnails, "hold_name_within", held.hold)
    return held


@pytest.fixture
def redis(store: Store) -> MagicMock:
    client = MagicMock()

    async def exists(key: str) -> bool:
        return key in store.failed

    async def set_(key: str, value: str, ttl: int | None = None) -> bool:
        assert ttl == thumbnails._FAILED_TTL_SECONDS
        store.failed[key] = value
        return True

    client.exists = AsyncMock(side_effect=exists)
    client.set = AsyncMock(side_effect=set_)
    return client


def request() -> RenderRequest:
    return RenderRequest(document=b"<p>Report</p>", nonce="test", bindings={})


async def draw() -> RenderRequest:
    return request()


async def test_a_version_is_drawn_once_and_its_stored_image_serves_every_later_request(
    store: Store, redis: MagicMock
) -> None:
    version = uuid4()
    drawer = AsyncMock(side_effect=draw)
    with patch.object(
        thumbnails.artifact_render, "render", AsyncMock(return_value=Rendered(image=b"jpeg"))
    ) as render:
        first = await thumbnails.stored_thumbnail(MagicMock(), redis, version, drawer)
        repeated = await thumbnails.stored_thumbnail(MagicMock(), redis, version, drawer)
        other = await thumbnails.stored_thumbnail(MagicMock(), redis, uuid4(), drawer)
    assert first.state == repeated.state == other.state == "ready"
    assert first.image == repeated.image
    assert first.image == "data:image/jpeg;base64," + base64.b64encode(b"jpeg").decode()
    assert store.images[version] == b"jpeg"
    assert render.await_count == 2
    # The page's source is read only for a version that has to be drawn.
    assert drawer.await_count == 2


async def test_an_image_another_process_stored_while_this_one_waited_is_not_drawn_again(
    store: Store, redis: MagicMock
) -> None:
    version = uuid4()
    reads = iter([None, b"drawn-elsewhere"])

    async def get_thumbnail(_db: object, _version_id: UUID) -> bytes | None:
        return next(reads)

    with (
        patch.object(thumbnails.artifact_repo, "get_thumbnail", get_thumbnail),
        patch.object(thumbnails.artifact_render, "render", AsyncMock()) as render,
    ):
        result = await thumbnails.stored_thumbnail(MagicMock(), redis, version, draw)
    assert result.state == "ready"
    assert result.image == "data:image/jpeg;base64," + base64.b64encode(b"drawn-elsewhere").decode()
    render.assert_not_awaited()


async def test_a_request_that_cannot_get_the_lock_in_time_asks_to_be_retried(
    store: Store, redis: MagicMock
) -> None:
    store.locked = False
    with patch.object(thumbnails.artifact_render, "render", AsyncMock()) as render:
        result = await thumbnails.stored_thumbnail(MagicMock(), redis, uuid4(), draw)
    assert result.state == "unavailable" and result.retryable
    render.assert_not_awaited()


async def test_an_oversized_image_is_served_but_not_stored(
    store: Store, redis: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(thumbnails, "_MAX_BYTES", 2)
    with patch.object(
        thumbnails.artifact_render, "render", AsyncMock(return_value=Rendered(image=b"large"))
    ):
        result = await thumbnails.stored_thumbnail(MagicMock(), redis, uuid4(), draw)
    assert result.state == "ready"
    assert not store.images


async def test_an_absent_renderer_is_unavailable_and_not_retryable(
    store: Store, redis: MagicMock
) -> None:
    with patch.object(
        thumbnails.artifact_render,
        "render",
        AsyncMock(side_effect=ConfigurationError(message="not configured")),
    ):
        result = await thumbnails.stored_thumbnail(MagicMock(), redis, uuid4(), draw)
    assert result.state == "unavailable" and result.image is None
    assert not result.retryable
    assert not store.images and not store.failed


@pytest.mark.parametrize(
    ("rendered", "reason"),
    [
        (ExternalServiceError(message="unavailable"), "renderer_error"),
        (Rendered(timed_out=True), "deadline"),
        (Rendered(timed_out=False), "empty_image"),
    ],
)
async def test_a_failed_render_is_not_stored_but_remembered_for_a_minute(
    store: Store,
    redis: MagicMock,
    rendered: ExternalServiceError | Rendered,
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    version = uuid4()
    effect = {"side_effect": rendered} if isinstance(rendered, Exception) else {}
    value = {} if isinstance(rendered, Exception) else {"return_value": rendered}
    with patch.object(thumbnails.artifact_render, "render", AsyncMock(**effect, **value)) as render:
        failed = await thumbnails.stored_thumbnail(MagicMock(), redis, version, draw)
        again = await thumbnails.stored_thumbnail(MagicMock(), redis, version, draw)
    assert failed.state == again.state == "unavailable"
    assert failed.retryable and again.retryable
    assert not store.images
    # The second request found the failure remembered and drew nothing.
    assert render.await_count == 1
    assert store.failed == {f"artifact-thumbnail:failed:{version}": reason}
    entry = next(
        record for record in caplog.records if record.message == "artifact_thumbnail_unavailable"
    )
    assert entry.reason == reason


async def test_a_render_that_recovers_after_the_failure_expired_is_stored(
    store: Store, redis: MagicMock
) -> None:
    version = uuid4()
    with patch.object(
        thumbnails.artifact_render,
        "render",
        AsyncMock(side_effect=[ExternalServiceError(message="busy"), Rendered(image=b"jpeg")]),
    ):
        unavailable = await thumbnails.stored_thumbnail(MagicMock(), redis, version, draw)
        store.failed.clear()  # the minute passed
        recovered = await thumbnails.stored_thumbnail(MagicMock(), redis, version, draw)
    assert unavailable.retryable and unavailable.image is None
    assert recovered.state == "ready" and not recovered.retryable
    assert store.images[version] == b"jpeg"


@pytest.mark.parametrize(
    "refused",
    [
        RenderRequest(document=b"", nonce="n", bindings={}, output="pdf"),
        RenderRequest(document=b"", nonce="n", bindings={"rows": [{"secret": 1}]}),
    ],
)
async def test_live_data_and_pdf_requests_cannot_enter_the_shared_store(
    store: Store, redis: MagicMock, refused: RenderRequest
) -> None:
    async def draw_refused() -> RenderRequest:
        return refused

    with pytest.raises(ValueError, match="no live data"):
        await thumbnails.stored_thumbnail(MagicMock(), redis, uuid4(), draw_refused)
    assert not store.images


@pytest.mark.security
async def test_service_checks_access_before_reading_any_stored_image() -> None:
    service = ArtifactService(MagicMock())
    service.view = AsyncMock(side_effect=AuthorizationError(message="No access"))
    with (
        patch.object(thumbnails, "stored_thumbnail", AsyncMock()) as stored,
        pytest.raises(AuthorizationError),
    ):
        await service.thumbnail(MagicMock(), uuid4(), version_id=uuid4(), redis=MagicMock())
    stored.assert_not_awaited()


async def test_service_only_draws_the_authorized_version_without_live_data() -> None:
    version_id, artifact_id = uuid4(), uuid4()
    service = ArtifactService(MagicMock())
    service.view = AsyncMock(
        return_value=SimpleNamespace(version=SimpleNamespace(id=version_id), nonce="n")
    )
    version = MagicMock(id=version_id, bindings=[{"name": "private_records"}])
    actor, redis = MagicMock(), MagicMock()
    with (
        patch("app.services.artifact.artifact_repo.get_version", AsyncMock(return_value=version)),
        patch("app.services.artifact._load_version", AsyncMock(return_value=b"source")),
        patch("app.services.artifact.render", return_value=b"page") as document,
        patch.object(thumbnails, "stored_thumbnail", AsyncMock()) as stored,
    ):
        await service.thumbnail(actor, artifact_id, version_id=version_id, redis=redis)
        _db, passed_redis, passed_version, drawer = stored.await_args.args
        drawn = await drawer()
    service.view.assert_awaited_once_with(actor, artifact_id, version_id=version_id)
    assert passed_redis is redis and passed_version == version_id
    document.assert_called_once_with(version, b"source", title="", nonce="n", live=True)
    assert drawn.bindings == {} and drawn.document == b"page"


async def test_version_deleted_between_authorization_and_read_is_reported_missing() -> None:
    service = ArtifactService(MagicMock())
    service.view = AsyncMock(return_value=SimpleNamespace(version=SimpleNamespace(id=uuid4())))
    with (
        patch("app.services.artifact.artifact_repo.get_version", AsyncMock(return_value=None)),
        pytest.raises(NotFoundError),
    ):
        await service.thumbnail(MagicMock(), uuid4(), redis=MagicMock())

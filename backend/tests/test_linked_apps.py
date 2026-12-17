"""Linked apps: who sees one, what a put changes, and how its screenshot is fetched and kept.

The repository is replaced by an in-memory one here; the queries, constraints and
the lock run against Postgres in `tests/integration/test_linked_apps.py`.
"""

import base64
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx2
import pytest
from pydantic import ValidationError

from app.core.exceptions import NotFoundError
from app.core.permissions import AuthContext, OrgRoleName
from app.core.vault import VaultScope, seal, unseal
from app.db.models.linked_app import LinkedApp
from app.schemas.linked_app import LinkedAppPut
from app.services import linked_app as module
from app.services.linked_app import Fetched, LinkedAppService, fetch_thumbnail, to_read

pytestmark = pytest.mark.anyio

ORG = uuid4()
JPEG = b"\xff\xd8\xff\xe0" + b"j" * 20
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 20
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"w" * 20
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def _ctx(role: str = OrgRoleName.MEMBER, user_id: UUID | None = None) -> AuthContext:
    return AuthContext(user_id=user_id or uuid4(), organization_id=ORG, role=role)


def _put(**overrides: Any) -> LinkedAppPut:
    body: dict[str, Any] = {
        "title": "Prozessaufnahme",
        "url": "https://prozessaufnahme.apps.example.com/",
        "audience": {"kind": "organization"},
        "thumbnail_url": "https://apps.example.com/thumbnails/prozessaufnahme.jpg",
        "thumbnail_token": "apphost-token",
    }
    body.update(overrides)
    return LinkedAppPut.model_validate(body)


def _app(name: str = "prozessaufnahme", **fields: Any) -> LinkedApp:
    values: dict[str, Any] = {
        "id": uuid4(),
        "organization_id": ORG,
        "name": name,
        "title": name.title(),
        "description": None,
        "icon": None,
        "url": f"https://{name}.apps.example.com/",
        "audience_kind": "organization",
        "audience_group": None,
        "thumbnail_url": f"https://apps.example.com/thumbnails/{name}.jpg",
        "thumbnail_token_encrypted": None,
        "secret_key_version": 1,
        "thumbnail_image": None,
        "thumbnail_media_type": None,
        "thumbnail_etag": None,
        "thumbnail_fetched_at": None,
        "created_at": NOW,
        "updated_at": None,
    }
    values.update(fields)
    return LinkedApp(**values)


class Repo:
    """`linked_app_repo`, in memory, plus the group names each person is in."""

    def __init__(self, *apps: LinkedApp) -> None:
        self.apps = {app.name: app for app in apps}
        self.groups: dict[UUID, list[str]] = {}
        self.updates: list[dict[str, Any]] = []
        self.locked = True
        self.refreshed: list[str] = []

    async def list_for_org(self, _db: object, organization_id: UUID) -> list[LinkedApp]:
        return [app for app in self.apps.values() if app.organization_id == organization_id]

    async def get_by_name(
        self, _db: object, *, organization_id: UUID, name: str, with_image: bool = False
    ) -> LinkedApp | None:
        found = self.apps.get(name)
        return found if found is not None and found.organization_id == organization_id else None

    async def create(self, _db: object, *, organization_id: UUID, name: str, **fields: Any):
        created = _app(name, organization_id=organization_id, **fields)
        self.apps[name] = created
        return created

    async def update(self, _db: object, *, db_linked_app: LinkedApp, update_data: dict[str, Any]):
        self.updates.append(update_data)
        for key, value in update_data.items():
            setattr(db_linked_app, key, value)
        return db_linked_app

    async def delete(self, _db: object, linked_app: LinkedApp) -> None:
        del self.apps[linked_app.name]

    async def names_for_member(self, _db: object, *, organization_id: UUID, user_id: UUID):
        return self.groups.get(user_id, [])

    async def hold(self, *_args: object, **_kwargs: object) -> bool:
        return self.locked


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> Repo:
    held = Repo()
    for name in ("list_for_org", "get_by_name", "create", "update", "delete"):
        monkeypatch.setattr(module.linked_app_repo, name, getattr(held, name))
    monkeypatch.setattr(module.group_repo, "names_for_member", held.names_for_member)
    monkeypatch.setattr(module, "hold_name_within", held.hold)
    return held


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []

    async def record(_db: object, **entry: Any) -> None:
        entries.append(entry)

    monkeypatch.setattr(module, "record_audit", record)
    return entries


def _service() -> LinkedAppService:
    db = SimpleNamespace(refresh=AsyncMock())
    return LinkedAppService(db)  # type: ignore[arg-type]


class TestPutBody:
    @pytest.mark.parametrize(
        "url",
        [
            "http://app.example.com/",
            "https://user:pw@app.example.com/",
            "https:///no-host",
            "javascript:alert(1)",
        ],
    )
    def test_only_a_plain_https_address_is_accepted(self, url: str) -> None:
        with pytest.raises(ValidationError):
            _put(url=url)
        with pytest.raises(ValidationError):
            _put(thumbnail_url=url)

    def test_a_group_audience_names_its_group_and_the_others_name_none(self) -> None:
        assert _put(audience={"kind": "group", "group": "dev"}).audience.kind == "group"
        assert _put(audience={"kind": "admins"}).audience.kind == "admins"
        with pytest.raises(ValidationError):
            _put(audience={"kind": "group"})
        with pytest.raises(ValidationError):
            _put(audience={"kind": "everyone"})

    @pytest.mark.security
    def test_the_token_is_held_as_a_secret_and_a_screenshot_source_is_optional(self) -> None:
        body = _put(thumbnail_url=None, thumbnail_token=None)
        assert body.thumbnail_url is None and body.thumbnail_token is None
        assert "apphost-token" not in repr(_put())


class TestReading:
    def test_the_read_says_whether_a_token_is_held_and_never_holds_it(self) -> None:
        sealed = seal("apphost-token", scope=VaultScope.organization(ORG))
        read = to_read(_app(thumbnail_token_encrypted=sealed.ciphertext))
        dumped = read.model_dump_json()
        assert read.has_thumbnail_token is True
        assert "apphost-token" not in dumped and sealed.ciphertext not in dumped
        assert to_read(_app()).has_thumbnail_token is False
        assert repr(_app()) == f"<LinkedApp(org={ORG}, name=prozessaufnahme)>"

    @pytest.mark.parametrize(
        ("kind", "group", "expected"),
        [
            ("organization", None, {"kind": "organization"}),
            ("group", "dev", {"kind": "group", "group": "dev"}),
            ("admins", None, {"kind": "admins"}),
        ],
    )
    def test_each_audience_reads_back_as_it_was_put(
        self, kind: str, group: str | None, expected: dict[str, str]
    ) -> None:
        read = to_read(_app(audience_kind=kind, audience_group=group))
        assert read.audience.model_dump() == expected


class TestWhoSeesWhat:
    async def test_a_member_sees_the_organization_s_apps_and_their_own_group_s(
        self, repo: Repo
    ) -> None:
        member = _ctx()
        assert member.user_id is not None
        repo.groups[member.user_id] = ["dev"]
        repo.apps = {
            app.name: app
            for app in (
                _app("everyone"),
                _app("dev-briefing", audience_kind="group", audience_group="dev"),
                _app("sales-board", audience_kind="group", audience_group="sales"),
                _app("admin-tool", audience_kind="admins"),
                _app("elsewhere", organization_id=uuid4()),
            )
        }
        seen = await _service().list_visible(member)
        assert sorted(app.name for app in seen) == ["dev-briefing", "everyone"]

    async def test_an_administrator_sees_every_app_of_the_organization(self, repo: Repo) -> None:
        repo.apps = {
            "a": _app("a", audience_kind="admins"),
            "b": _app("b", audience_kind="group", audience_group="nobody-yet"),
        }
        seen = await _service().list_visible(_ctx(OrgRoleName.ADMIN))
        assert sorted(app.name for app in seen) == ["a", "b"]

    async def test_a_context_without_a_person_sees_only_the_organization_s_apps(
        self, repo: Repo
    ) -> None:
        repo.apps = {
            "a": _app("a"),
            "b": _app("b", audience_kind="group", audience_group="dev"),
        }
        nobody = AuthContext(user_id=None, organization_id=ORG, role=OrgRoleName.MEMBER)
        service = _service()
        admin, groups = await service._sees(nobody)
        assert (admin, groups) == (False, set())


class TestPut:
    async def test_a_new_app_is_created_with_its_token_sealed_for_the_organization(
        self, repo: Repo, audited: list[dict[str, Any]]
    ) -> None:
        created, new = await _service().put(_ctx(OrgRoleName.ADMIN), "prozessaufnahme", _put())
        assert new is True
        assert created.thumbnail_token_encrypted not in (None, "apphost-token")
        assert (
            unseal(
                created.thumbnail_token_encrypted or "",
                scope=VaultScope.organization(ORG),
                key_version=created.secret_key_version,
            )
            == "apphost-token"
        )
        assert audited[0]["action"] == "linked_app.created"
        assert audited[0]["target_id"] == "prozessaufnahme"
        assert "apphost-token" not in repr(audited)

    @pytest.mark.usefixtures("audited")
    async def test_a_new_app_without_a_token_holds_none(self, repo: Repo) -> None:
        created, _ = await _service().put(
            _ctx(OrgRoleName.ADMIN),
            "briefing-dev",
            _put(audience={"kind": "group", "group": "dev"}, thumbnail_token=None),
        )
        assert created.thumbnail_token_encrypted is None
        assert (created.audience_kind, created.audience_group) == ("group", "dev")

    async def test_putting_what_the_app_already_holds_writes_and_audits_nothing(
        self, repo: Repo, audited: list[dict[str, Any]]
    ) -> None:
        service, admin = _service(), _ctx(OrgRoleName.ADMIN)
        await service.put(admin, "prozessaufnahme", _put())
        audited.clear()
        again, new = await service.put(admin, "prozessaufnahme", _put())
        assert new is False and again is repo.apps["prozessaufnahme"]
        assert repo.updates == [] and audited == []

    async def test_a_new_screenshot_address_drops_the_stored_screenshot(
        self, repo: Repo, audited: list[dict[str, Any]]
    ) -> None:
        service, admin = _service(), _ctx(OrgRoleName.ADMIN)
        stored, _ = await service.put(admin, "prozessaufnahme", _put())
        stored.thumbnail_image, stored.thumbnail_etag = JPEG, '"abc"'
        stored.thumbnail_media_type, stored.thumbnail_fetched_at = "image/jpeg", NOW
        audited.clear()
        moved = "https://apps.example.com/thumbnails/other.jpg"
        updated, _ = await service.put(admin, "prozessaufnahme", _put(thumbnail_url=moved))
        assert updated.thumbnail_url == moved
        assert updated.thumbnail_image is None and updated.thumbnail_etag is None
        assert updated.thumbnail_fetched_at is None
        assert audited[0]["action"] == "linked_app.updated"
        assert audited[0]["details"]["fields"] == ["thumbnail_url"]

    async def test_a_changed_or_removed_token_is_audited_by_name_only(
        self, repo: Repo, audited: list[dict[str, Any]]
    ) -> None:
        service, admin = _service(), _ctx(OrgRoleName.ADMIN)
        await service.put(admin, "prozessaufnahme", _put())
        audited.clear()
        changed, _ = await service.put(
            admin, "prozessaufnahme", _put(thumbnail_token="rotated-token", title="Renamed")
        )
        assert service._token(changed) == "rotated-token"
        assert audited[-1]["details"]["fields"] == ["thumbnail_token", "title"]
        removed, _ = await service.put(
            admin, "prozessaufnahme", _put(thumbnail_token=None, title="Renamed")
        )
        assert removed.thumbnail_token_encrypted is None
        assert audited[-1]["details"]["fields"] == ["thumbnail_token"]
        assert "rotated-token" not in repr(audited)

    async def test_a_body_without_the_token_keeps_the_stored_one(
        self, repo: Repo, audited: list[dict[str, Any]]
    ) -> None:
        service, admin = _service(), _ctx(OrgRoleName.ADMIN)
        await service.put(admin, "prozessaufnahme", _put())
        audited.clear()
        body = _put().model_dump(exclude={"thumbnail_token"})
        kept, new = await service.put(admin, "prozessaufnahme", LinkedAppPut.model_validate(body))
        assert new is False and service._token(kept) == "apphost-token"
        assert repo.updates == [] and audited == []

    async def test_a_token_sealed_under_a_key_no_longer_held_is_replaced(
        self, repo: Repo, audited: list[dict[str, Any]]
    ) -> None:
        foreign = seal("apphost-token", scope=VaultScope.organization(uuid4()))
        repo.apps["prozessaufnahme"] = _app(
            title="Prozessaufnahme",
            url="https://prozessaufnahme.apps.example.com/",
            thumbnail_url="https://apps.example.com/thumbnails/prozessaufnahme.jpg",
            thumbnail_token_encrypted=foreign.ciphertext,
        )
        replaced, _ = await _service().put(_ctx(OrgRoleName.ADMIN), "prozessaufnahme", _put())
        assert _service()._token(replaced) == "apphost-token"
        assert audited[-1]["details"]["fields"] == ["thumbnail_token"]


class TestDelete:
    async def test_a_listed_app_is_removed_and_audited(
        self, repo: Repo, audited: list[dict[str, Any]]
    ) -> None:
        repo.apps["gone"] = _app("gone")
        await _service().delete(_ctx(OrgRoleName.ADMIN), "gone")
        assert "gone" not in repo.apps
        assert audited == [
            {
                "actor_user_id": audited[0]["actor_user_id"],
                "organization_id": ORG,
                "action": "linked_app.deleted",
                "target_type": "linked_app",
                "target_id": "gone",
                "details": {"name": "gone"},
            }
        ]

    async def test_an_unknown_name_is_not_found(self, repo: Repo) -> None:
        with pytest.raises(NotFoundError):
            await _service().delete(_ctx(OrgRoleName.ADMIN), "never-was")


def _fetching(monkeypatch: pytest.MonkeyPatch, *answers: Fetched) -> AsyncMock:
    fetch = AsyncMock(side_effect=list(answers))
    monkeypatch.setattr(module, "fetch_thumbnail", fetch)
    return fetch


def _sealed(token: str = "apphost-token") -> str:
    return seal(token, scope=VaultScope.organization(ORG)).ciphertext


def _data_uri(media_type: str, image: bytes) -> str:
    return f"data:{media_type};base64," + base64.b64encode(image).decode()


class TestThumbnail:
    @pytest.mark.security
    async def test_an_app_the_caller_may_not_see_answers_as_missing_screenshot_included(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["secret"] = _app(
            "secret",
            audience_kind="admins",
            thumbnail_image=JPEG,
            thumbnail_media_type="image/jpeg",
        )
        fetch = _fetching(monkeypatch)
        with pytest.raises(NotFoundError):
            await _service().thumbnail(_ctx(), "secret")
        with pytest.raises(NotFoundError):
            await _service().thumbnail(_ctx(), "no-such-app")
        fetch.assert_not_awaited()

    async def test_an_app_without_a_screenshot_source_is_unavailable_for_good(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["plain"] = _app("plain", thumbnail_url=None)
        fetch = _fetching(monkeypatch)
        result = await _service().thumbnail(_ctx(), "plain")
        assert (result.state, result.retryable, result.version_id) == ("unavailable", False, None)
        fetch.assert_not_awaited()

    async def test_a_fresh_stored_screenshot_is_served_without_asking_the_host(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["app"] = _app(
            "app",
            thumbnail_image=PNG,
            thumbnail_media_type="image/png",
            thumbnail_etag='"e1"',
            thumbnail_fetched_at=datetime.now(UTC) - timedelta(minutes=9),
        )
        fetch = _fetching(monkeypatch)
        result = await _service().thumbnail(_ctx(), "app")
        assert result.state == "ready" and result.version_id == '"e1"'
        assert result.image == _data_uri("image/png", PNG)
        fetch.assert_not_awaited()

    async def test_without_an_image_the_host_is_asked_again_after_a_minute(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["app"] = _app(
            "app", thumbnail_fetched_at=datetime.now(UTC) - timedelta(seconds=30)
        )
        fetch = _fetching(monkeypatch, Fetched("missing"))
        assert (await _service().thumbnail(_ctx(), "app")).state == "unavailable"
        fetch.assert_not_awaited()
        repo.apps["app"].thumbnail_fetched_at = datetime.now(UTC) - timedelta(seconds=61)
        assert (await _service().thumbnail(_ctx(), "app")).state == "unavailable"
        fetch.assert_awaited_once()

    async def test_a_stale_screenshot_is_revalidated_with_its_etag_and_the_token(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["app"] = _app(
            "app",
            thumbnail_token_encrypted=_sealed(),
            thumbnail_image=JPEG,
            thumbnail_media_type="image/jpeg",
            thumbnail_etag='"old"',
            thumbnail_fetched_at=datetime.now(UTC) - timedelta(minutes=11),
        )
        fetch = _fetching(monkeypatch, Fetched("not_modified"))
        result = await _service().thumbnail(_ctx(), "app")
        assert result.state == "ready" and result.version_id == '"old"'
        assert fetch.await_args.args == ("https://apps.example.com/thumbnails/app.jpg",)
        assert fetch.await_args.kwargs == {"token": "apphost-token", "etag": '"old"'}
        assert repo.apps["app"].thumbnail_fetched_at is not None
        assert datetime.now(UTC) - repo.apps["app"].thumbnail_fetched_at < timedelta(seconds=5)

    async def test_a_new_screenshot_replaces_the_stored_one(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["app"] = _app("app")
        _fetching(monkeypatch, Fetched("image", image=WEBP, media_type="image/webp", etag='"new"'))
        result = await _service().thumbnail(_ctx(), "app")
        assert (result.state, result.version_id) == ("ready", '"new"')
        assert result.image == _data_uri("image/webp", WEBP)
        stored = repo.apps["app"]
        assert (stored.thumbnail_image, stored.thumbnail_etag) == (WEBP, '"new"')

    async def test_a_screenshot_the_host_no_longer_has_is_dropped(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["app"] = _app(
            "app",
            thumbnail_image=JPEG,
            thumbnail_media_type="image/jpeg",
            thumbnail_etag='"old"',
            thumbnail_fetched_at=NOW,
        )
        _fetching(monkeypatch, Fetched("missing"))
        result = await _service().thumbnail(_ctx(), "app")
        assert (result.state, result.retryable) == ("unavailable", False)
        assert repo.apps["app"].thumbnail_image is None

    async def test_on_an_error_the_stored_copy_is_served_and_the_attempt_recorded(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        repo.apps["app"] = _app(
            "app",
            thumbnail_image=JPEG,
            thumbnail_media_type="image/jpeg",
            thumbnail_etag='"old"',
            thumbnail_fetched_at=NOW,
        )
        _fetching(monkeypatch, Fetched("failed", reason="status_502"))
        result = await _service().thumbnail(_ctx(), "app")
        assert (result.state, result.version_id) == ("ready", '"old"')
        assert repo.apps["app"].thumbnail_fetched_at != NOW
        entry = next(r for r in caplog.records if r.message == "linked_app_thumbnail_unavailable")
        assert entry.reason == "status_502"

    async def test_an_error_with_nothing_stored_asks_to_be_retried(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["app"] = _app("app")
        _fetching(monkeypatch, Fetched("failed", reason="ConnectError"))
        result = await _service().thumbnail(_ctx(), "app")
        assert (result.state, result.retryable) == ("unavailable", True)

    async def test_an_unreadable_token_is_never_sent_and_counts_as_a_failure(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["app"] = _app(
            "app",
            thumbnail_token_encrypted=seal("x", scope=VaultScope.organization(uuid4())).ciphertext,
        )
        fetch = _fetching(monkeypatch)
        result = await _service().thumbnail(_ctx(), "app")
        assert result.retryable
        fetch.assert_not_awaited()

    async def test_a_request_that_cannot_get_the_lock_serves_what_is_stored(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.locked = False
        repo.apps["app"] = _app("app")
        fetch = _fetching(monkeypatch)
        result = await _service().thumbnail(_ctx(), "app")
        assert (result.state, result.retryable) == ("unavailable", True)
        fetch.assert_not_awaited()

    async def test_a_screenshot_fetched_while_this_request_waited_is_not_fetched_again(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo.apps["app"] = _app("app")

        async def refresh(linked_app: LinkedApp, attribute_names: list[str]) -> None:
            linked_app.thumbnail_image = JPEG
            linked_app.thumbnail_media_type = "image/jpeg"
            linked_app.thumbnail_etag = '"theirs"'
            linked_app.thumbnail_fetched_at = datetime.now(UTC)

        service = _service()
        service.db.refresh = refresh  # type: ignore[method-assign]
        fetch = _fetching(monkeypatch)
        result = await service.thumbnail(_ctx(), "app")
        assert result.version_id == '"theirs"'
        fetch.assert_not_awaited()


class Wire(httpx2.AsyncBaseTransport):
    """The network, replaced: answers with `respond` and records what was sent."""

    def __init__(self, respond: Callable[[httpx2.Request], httpx2.Response]) -> None:
        self.respond = respond
        self.sent: list[httpx2.Request] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sent.append(request)
        return self.respond(request)


@pytest.fixture
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def getaddrinfo(_host: str, port: int, **_kwargs: object) -> list[tuple[object, ...]]:
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr("app.core.sanitize.socket.getaddrinfo", getaddrinfo)


URL = "https://apps.example.com/thumbnails/app.jpg"


def _image(body: bytes, media_type: str, **headers: str) -> Callable[..., httpx2.Response]:
    return lambda _request: httpx2.Response(
        200, content=body, headers={"content-type": media_type, **headers}
    )


@pytest.mark.usefixtures("public_dns")
class TestFetch:
    async def test_an_image_is_fetched_with_the_token_and_the_etag_to_revalidate(self) -> None:
        wire = Wire(_image(JPEG, "image/jpeg; charset=binary", etag='"abc123"'))
        fetched = await fetch_thumbnail(URL, token="apphost-token", etag='"old"', transport=wire)
        assert fetched == Fetched("image", image=JPEG, media_type="image/jpeg", etag='"abc123"')
        (sent,) = wire.sent
        assert sent.headers["authorization"] == "Bearer apphost-token"
        assert sent.headers["if-none-match"] == '"old"'
        assert sent.headers["host"] == "apps.example.com"

    async def test_without_a_token_or_an_etag_neither_header_is_sent(self) -> None:
        wire = Wire(_image(PNG, "image/png"))
        fetched = await fetch_thumbnail(URL, token=None, etag=None, transport=wire)
        assert fetched.outcome == "image" and fetched.media_type == "image/png"
        assert "authorization" not in wire.sent[0].headers
        assert "if-none-match" not in wire.sent[0].headers

    @pytest.mark.parametrize("etag", [None, '"' + "x" * 200 + '"'])
    async def test_an_image_without_a_usable_etag_is_named_by_its_digest(
        self, etag: str | None
    ) -> None:
        headers = {} if etag is None else {"etag": etag}
        wire = Wire(_image(WEBP, "image/webp", **headers))
        fetched = await fetch_thumbnail(URL, token=None, etag=None, transport=wire)
        assert fetched.etag is not None and len(fetched.etag) == 18
        assert fetched.etag.startswith('"') and fetched.etag.endswith('"')

    @pytest.mark.parametrize(
        ("status", "outcome", "reason"),
        [
            (304, "not_modified", None),
            (404, "missing", None),
            (401, "failed", "status_401"),
            (302, "failed", "status_302"),
            (503, "failed", "status_503"),
        ],
    )
    async def test_each_status_has_its_outcome_and_a_redirect_is_never_followed(
        self, status: int, outcome: str, reason: str | None
    ) -> None:
        wire = Wire(
            lambda _request: httpx2.Response(status, headers={"location": "https://other.example/"})
        )
        fetched = await fetch_thumbnail(URL, token="t", etag=None, transport=wire)
        assert (fetched.outcome, fetched.reason) == (outcome, reason)
        assert len(wire.sent) == 1

    @pytest.mark.parametrize(
        ("body", "media_type", "reason"),
        [
            (b"<html>", "text/html", "content_type"),
            (b"<svg/>", "image/svg+xml", "content_type"),
            (PNG, "image/jpeg", "not_an_image"),
            (b"RIFF\x00\x00\x00\x00WAVE", "image/webp", "not_an_image"),
        ],
    )
    async def test_anything_but_a_jpeg_png_or_webp_that_is_one_is_refused(
        self, body: bytes, media_type: str, reason: str
    ) -> None:
        wire = Wire(_image(body, media_type))
        fetched = await fetch_thumbnail(URL, token=None, etag=None, transport=wire)
        assert (fetched.outcome, fetched.reason) == ("failed", reason)

    async def test_an_image_over_the_cap_is_refused_not_truncated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "MAX_IMAGE_BYTES", 10)
        wire = Wire(_image(JPEG, "image/jpeg"))
        fetched = await fetch_thumbnail(URL, token=None, etag=None, transport=wire)
        assert (fetched.outcome, fetched.reason) == ("failed", "too_large")

    async def test_a_host_that_cannot_be_reached_is_a_failure_not_an_exception(self) -> None:
        def refuse(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("refused", request=request)

        fetched = await fetch_thumbnail(URL, token=None, etag=None, transport=Wire(refuse))
        assert (fetched.outcome, fetched.reason) == ("failed", "ConnectError")

    @pytest.mark.security
    async def test_a_private_address_is_refused_before_the_token_is_sent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def private(_host: str, port: int, **_kwargs: object) -> list[tuple[object, ...]]:
            return [(2, 1, 6, "", ("169.254.169.254", port))]

        monkeypatch.setattr("app.core.sanitize.socket.getaddrinfo", private)
        wire = Wire(_image(JPEG, "image/jpeg"))
        fetched = await fetch_thumbnail(URL, token="apphost-token", etag=None, transport=wire)
        assert (fetched.outcome, fetched.reason) == ("failed", "address_refused")
        assert wire.sent == []

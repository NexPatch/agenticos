"""The linked app routes under `/orgs/{org_id}/linked-apps`.

The service decides who sees which app and is tested in `tests/test_linked_apps.py`
and over a real database in `tests/integration/test_linked_apps.py`. Here the
routes are driven through the app with the service replaced: each is gated on the
right permission in the path's organization, validates the name and the body, and
answers without the token.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.api import deps
from app.core.config import settings
from app.core.permissions import AuthContext, OrgRoleName
from app.db.models.linked_app import LinkedApp
from app.main import app
from app.schemas.linked_app import LinkedAppThumbnailRead

pytestmark = pytest.mark.anyio

ORG = uuid4()
CALLER = SimpleNamespace(id=uuid4(), is_active=True, is_app_admin=False)
BASE = f"{settings.API_V1_STR}/orgs/{ORG}/linked-apps"
BODY = {
    "title": "Prozessaufnahme",
    "description": "Process capture by interview",
    "icon": "app",
    "url": "https://prozessaufnahme.apps.example.com/",
    "audience": {"kind": "group", "group": "dev"},
    "thumbnail_url": "https://apps.example.com/thumbnails/prozessaufnahme.jpg",
    "thumbnail_token": "apphost-token",
}


def _row(**fields: object) -> LinkedApp:
    values: dict[str, object] = {
        "organization_id": ORG,
        "name": "prozessaufnahme",
        "title": "Prozessaufnahme",
        "description": None,
        "icon": "app",
        "url": "https://prozessaufnahme.apps.example.com/",
        "audience_kind": "group",
        "audience_group": "dev",
        "thumbnail_url": "https://apps.example.com/thumbnails/prozessaufnahme.jpg",
        "thumbnail_token_encrypted": "sealed-ciphertext",
        "created_at": datetime(2026, 12, 15, tzinfo=UTC),
        "updated_at": None,
    }
    values.update(fields)
    return LinkedApp(**values)


def _as(role: str) -> None:
    app.dependency_overrides[deps.get_current_user] = lambda: CALLER
    app.dependency_overrides[deps.get_path_org_context] = lambda: AuthContext(
        user_id=CALLER.id, organization_id=ORG, role=role
    )


@pytest.fixture
def service() -> MagicMock:
    replaced = MagicMock()
    app.dependency_overrides[deps.get_linked_app_service] = lambda: replaced
    return replaced


async def test_a_member_lists_what_the_service_lets_them_see(
    client: AsyncClient, service: MagicMock
) -> None:
    _as(OrgRoleName.MEMBER)
    service.list_visible = AsyncMock(return_value=[_row()])
    response = await client.get(BASE)
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["name"] == "prozessaufnahme"
    assert item["audience"] == {"kind": "group", "group": "dev"}
    assert item["has_thumbnail_token"] is True
    assert "sealed-ciphertext" not in response.text and "thumbnail_token" not in item
    assert service.list_visible.await_args.args[0].organization_id == ORG


@pytest.mark.parametrize(("created", "status"), [(True, 201), (False, 200)])
async def test_an_administrator_puts_an_app_by_name(
    client: AsyncClient, service: MagicMock, created: bool, status: int
) -> None:
    _as(OrgRoleName.ADMIN)
    service.put = AsyncMock(return_value=(_row(), created))
    response = await client.put(f"{BASE}/prozessaufnahme", json=BODY)
    assert response.status_code == status
    assert "apphost-token" not in response.text
    ctx, name, data = service.put.await_args.args
    assert (ctx.organization_id, name) == (ORG, "prozessaufnahme")
    assert data.thumbnail_token.get_secret_value() == "apphost-token"


@pytest.mark.security
async def test_a_member_cannot_put_or_delete_an_app(
    client: AsyncClient, service: MagicMock
) -> None:
    _as(OrgRoleName.MEMBER)
    service.put = AsyncMock()
    service.delete = AsyncMock()
    assert (await client.put(f"{BASE}/prozessaufnahme", json=BODY)).status_code == 403
    assert (await client.delete(f"{BASE}/prozessaufnahme")).status_code == 403
    service.put.assert_not_awaited()
    service.delete.assert_not_awaited()


@pytest.mark.parametrize("name", ["A-app", "1app", "a", "has_underscore", "x" * 31])
async def test_a_name_that_is_not_a_host_label_is_refused(
    client: AsyncClient, service: MagicMock, name: str
) -> None:
    _as(OrgRoleName.ADMIN)
    service.put = AsyncMock()
    response = await client.put(f"{BASE}/{name}", json=BODY)
    assert response.status_code == 422
    service.put.assert_not_awaited()


async def test_a_plain_http_address_is_refused(client: AsyncClient, service: MagicMock) -> None:
    _as(OrgRoleName.ADMIN)
    service.put = AsyncMock()
    response = await client.put(
        f"{BASE}/prozessaufnahme", json={**BODY, "thumbnail_url": "http://apps.example.com/x.jpg"}
    )
    assert response.status_code == 422
    service.put.assert_not_awaited()


async def test_an_administrator_deletes_an_app(client: AsyncClient, service: MagicMock) -> None:
    _as(OrgRoleName.OWNER)
    service.delete = AsyncMock()
    response = await client.delete(f"{BASE}/prozessaufnahme")
    assert response.status_code == 204
    assert service.delete.await_args.args[1] == "prozessaufnahme"


async def test_the_thumbnail_answers_in_the_artifact_thumbnail_shape(
    client: AsyncClient, service: MagicMock
) -> None:
    _as(OrgRoleName.VIEWER)
    service.thumbnail = AsyncMock(
        return_value=LinkedAppThumbnailRead(
            version_id='"abc"', state="ready", image="data:image/jpeg;base64,eA=="
        )
    )
    response = await client.get(f"{BASE}/prozessaufnahme/thumbnail")
    assert response.status_code == 200
    assert response.json() == {
        "version_id": '"abc"',
        "state": "ready",
        "image": "data:image/jpeg;base64,eA==",
        "retryable": False,
    }
    assert service.thumbnail.await_args.args[1] == "prozessaufnahme"

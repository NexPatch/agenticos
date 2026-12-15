"""Linked apps and stored page previews over Postgres.

What a mock cannot show: the audience constraints, one name per organization, a
deferred image that a listing does not load, the advisory lock a screenshot
fetch and a preview render take, and a stored preview going with its version.
"""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import AuthContext, OrgRoleName
from app.core.vault import VaultScope, unseal
from app.db.models.artifact import Artifact, ArtifactVersion, ArtifactVersionThumbnail
from app.db.models.audit_log import AppAdminAuditLog
from app.db.models.group import Group, GroupMember
from app.db.models.linked_app import LinkedApp
from app.db.models.organization import Organization, OrganizationMember
from app.db.models.user import User
from app.repositories import artifact as artifact_repo
from app.repositories import linked_app as linked_app_repo
from app.schemas.linked_app import LinkedAppPut
from app.services import linked_app as linked_app_service
from app.services.linked_app import Fetched, LinkedAppService

pytestmark = pytest.mark.anyio

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 20


async def _person(db: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4()}@example.com", hashed_password="x", is_active=True)
    db.add(user)
    await db.flush()
    return user


async def _organization(db: AsyncSession) -> tuple[Organization, AuthContext]:
    owner = await _person(db)
    organization = Organization(
        name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}", created_by_user_id=owner.id
    )
    db.add(organization)
    await db.flush()
    db.add(OrganizationMember(organization_id=organization.id, user_id=owner.id, role="owner"))
    await db.flush()
    return organization, AuthContext(
        user_id=owner.id, organization_id=organization.id, role=OrgRoleName.OWNER
    )


async def _member(db: AsyncSession, organization: Organization, *groups: str) -> AuthContext:
    person = await _person(db)
    db.add(OrganizationMember(organization_id=organization.id, user_id=person.id, role="member"))
    for name in groups:
        group = Group(organization_id=organization.id, name=name)
        db.add(group)
        await db.flush()
        db.add(GroupMember(group_id=group.id, user_id=person.id))
    await db.flush()
    return AuthContext(user_id=person.id, organization_id=organization.id, role=OrgRoleName.MEMBER)


def _put(audience: dict[str, str], **fields: object) -> LinkedAppPut:
    return LinkedAppPut.model_validate(
        {
            "title": "An app",
            "url": "https://app.apps.example.com/",
            "audience": audience,
            "thumbnail_url": "https://apps.example.com/thumbnails/app.jpg",
            "thumbnail_token": "apphost-token",
            **fields,
        }
    )


async def test_each_audience_reaches_whom_it_names(db: AsyncSession) -> None:
    organization, owner = await _organization(db)
    developer = await _member(db, organization, "dev")
    seller = await _member(db, organization, "sales")
    service = LinkedAppService(db)
    await service.put(owner, "everyone", _put({"kind": "organization"}, title="B everyone"))
    await service.put(owner, "dev-board", _put({"kind": "group", "group": "dev"}, title="A dev"))
    await service.put(owner, "admin-tool", _put({"kind": "admins"}, title="C admin"))

    async def names(ctx: AuthContext) -> list[str]:
        return [app.name for app in await service.list_visible(ctx)]

    assert await names(owner) == ["dev-board", "everyone", "admin-tool"]
    assert await names(developer) == ["dev-board", "everyone"]
    assert await names(seller) == ["everyone"]
    # Another organization's list is its own, whoever asks.
    _, stranger = await _organization(db)
    assert await names(stranger) == []


async def test_a_put_seals_the_token_for_the_organization_and_audits_without_it(
    db: AsyncSession,
) -> None:
    organization, owner = await _organization(db)
    service = LinkedAppService(db)
    created, new = await service.put(owner, "app", _put({"kind": "organization"}))
    again, new_again = await service.put(owner, "app", _put({"kind": "organization"}))
    assert (new, new_again) == (True, False) and again.id == created.id
    stored = await db.scalar(
        select(LinkedApp.thumbnail_token_encrypted).where(LinkedApp.id == created.id)
    )
    assert stored is not None and "apphost-token" not in stored
    assert (
        unseal(stored, scope=VaultScope.organization(organization.id), key_version=1)
        == "apphost-token"
    )
    actions = (
        await db.scalars(
            select(AppAdminAuditLog.action).where(
                AppAdminAuditLog.organization_id == organization.id
            )
        )
    ).all()
    assert list(actions) == ["linked_app.created"]
    await service.delete(owner, "app")
    assert (
        await linked_app_repo.get_by_name(db, organization_id=organization.id, name="app") is None
    )


async def test_the_schema_holds_one_name_per_organization_and_a_group_only_for_group(
    db: AsyncSession,
) -> None:
    organization, _ = await _organization(db)
    fields = {"title": "x", "url": "https://x.example.com/"}
    await linked_app_repo.create(
        db, organization_id=organization.id, name="app", audience_kind="organization", **fields
    )
    for audience in (
        {"audience_kind": "organization"},  # the same name again
        {"audience_kind": "group"},  # a group audience naming no group
    ):
        name = "app" if audience["audience_kind"] == "organization" else "other"
        async with db.begin_nested():
            with pytest.raises(IntegrityError):
                await linked_app_repo.create(
                    db, organization_id=organization.id, name=name, **audience, **fields
                )
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await linked_app_repo.create(
                db,
                organization_id=organization.id,
                name="third",
                audience_kind="admins",
                audience_group="dev",
                **fields,
            )


async def test_a_screenshot_is_fetched_once_kept_and_served_from_the_row(db: AsyncSession) -> None:
    organization, owner = await _organization(db)
    service = LinkedAppService(db)
    await service.put(owner, "app", _put({"kind": "organization"}))
    fetch = AsyncMock(
        return_value=Fetched("image", image=JPEG, media_type="image/jpeg", etag='"v1"')
    )
    with patch.object(linked_app_service, "fetch_thumbnail", fetch):
        first = await service.thumbnail(owner, "app")
        second = await service.thumbnail(owner, "app")
    assert first == second and first.version_id == '"v1"' and first.state == "ready"
    fetch.assert_awaited_once()
    assert fetch.await_args.kwargs == {"token": "apphost-token", "etag": None}
    # A listing reads the row without its image.
    db.expunge_all()
    (listed,) = await linked_app_repo.list_for_org(db, organization.id)
    assert "thumbnail_image" in inspect(listed).unloaded
    # Ten minutes on, the stored copy is revalidated with its ETag.
    await db.execute(
        text("UPDATE linked_apps SET thumbnail_fetched_at = :at"),
        {"at": datetime.now(UTC) - timedelta(minutes=11)},
    )
    db.expunge_all()
    fetch = AsyncMock(return_value=Fetched("not_modified"))
    with patch.object(linked_app_service, "fetch_thumbnail", fetch):
        third = await service.thumbnail(owner, "app")
    assert third.image == first.image
    assert fetch.await_args.kwargs == {"token": "apphost-token", "etag": '"v1"'}


async def test_a_stored_preview_is_kept_once_and_goes_with_its_version(db: AsyncSession) -> None:
    organization, owner = await _organization(db)
    assert owner.user_id is not None
    page = Artifact(
        organization_id=organization.id,
        owner_user_id=owner.user_id,
        name="report",
        title="Report",
        visibility="private",
    )
    db.add(page)
    await db.flush()
    version = ArtifactVersion(
        artifact_id=page.id,
        number=1,
        media_type="text/html",
        size_bytes=1,
        sha256="0" * 64,
        storage_path="artifacts/report/1.html",
    )
    db.add(version)
    await db.flush()
    assert await artifact_repo.get_thumbnail(db, version.id) is None
    await artifact_repo.store_thumbnail(db, version_id=version.id, image=b"first")
    await artifact_repo.store_thumbnail(db, version_id=version.id, image=b"second")
    assert await artifact_repo.get_thumbnail(db, version.id) == b"first"
    assert repr(ArtifactVersionThumbnail(version_id=version.id)) == (
        f"<ArtifactVersionThumbnail(version={version.id})>"
    )
    await artifact_repo.delete_versions(db, [version.id])
    left = await db.scalar(
        select(ArtifactVersionThumbnail.version_id).where(
            ArtifactVersionThumbnail.version_id == version.id
        )
    )
    assert left is None

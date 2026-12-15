"""Linked apps: an organization's own web apps, as cards in its Apps gallery.

Who sees a linked app is decided here, from its audience: every member for
`organization`, the members of the named group for `group`, and administrators
(`org:settings`) for `admins` - and administrators see every app, so they can
manage the list. An app the caller may not see answers as missing, its
screenshot included: a screenshot shows what anybody who opens the app sees.

The screenshot is the app's host's, fetched from `thumbnail_url` with the
sealed `thumbnail_token` and kept on the row with its `ETag`. A request asks
the host again only when the stored copy is older than :data:`FRESH_FOR` (or,
with no image yet, :data:`RECHECK_EMPTY_AFTER`), revalidating with
`If-None-Match`, and only one request per app does so at a time, under an
advisory lock. Whatever the host answered, the time is recorded, so a host
that is down is asked once per interval rather than once per page load; and on
an error the stored copy is served as it is.
"""

import asyncio
import base64
import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx2
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit
from app.core.exceptions import BadRequestError, NotFoundError
from app.core.permissions import AuthContext, Perm
from app.core.pinned_http import PinnedAsyncClient
from app.core.sanitize import UrlRefusedError, allowlist_for, mcp_allowlist
from app.core.vault import VaultScope, current_key_version, seal, unseal
from app.db.locks import LockScope, hold_name_within
from app.db.models.linked_app import LinkedApp
from app.repositories import group_repo, linked_app_repo
from app.schemas.linked_app import (
    LinkedAppAdminsAudience,
    LinkedAppAudience,
    LinkedAppGroupAudience,
    LinkedAppOrganizationAudience,
    LinkedAppPut,
    LinkedAppRead,
    LinkedAppThumbnailRead,
)

logger = logging.getLogger(__name__)

FRESH_FOR = timedelta(minutes=10)
"""How long a stored screenshot is served before the app's host is asked again."""

RECHECK_EMPTY_AFTER = timedelta(seconds=60)
"""How soon the host is asked again while there is no screenshot at all."""

MAX_IMAGE_BYTES = 2 * 1024 * 1024
"""The largest screenshot taken; a bigger answer is refused, not truncated."""

FETCH_TIMEOUT_SECONDS = 10.0

_LOCK_WAIT_MS = 15_000

_MAGIC: dict[str, tuple[bytes, ...]] = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/webp": (b"RIFF",),
}


@dataclass(frozen=True)
class Fetched:
    """What the app's host answered for a screenshot.

    `outcome` is `image` (with `image`, `media_type` and `etag`), `not_modified`,
    `missing` (no screenshot there yet) or `failed` (with `reason`, for the log).
    """

    outcome: Literal["image", "not_modified", "missing", "failed"]
    image: bytes | None = None
    media_type: str | None = None
    etag: str | None = None
    reason: str | None = None


def _is_image(data: bytes, media_type: str) -> bool:
    if not any(data.startswith(magic) for magic in _MAGIC[media_type]):
        return False
    return media_type != "image/webp" or data[8:12] == b"WEBP"


async def _read_capped(response: httpx2.Response) -> bytes | None:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_IMAGE_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def fetch_thumbnail(
    url: str,
    *,
    token: str | None,
    etag: str | None,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> Fetched:
    """Ask the app's host for its screenshot, through the pinned outbound client.

    Never follows a redirect, so the token goes to `url`'s host alone. The
    host's address is checked like an MCP connection's (`MCP_ALLOWED_HOSTS`
    admits a relay), because the token is the one AgenticOS holds for that
    host's MCP server. Never raises for anything the host did; `transport`
    replaces the network for a test.
    """
    headers = {"Accept": ", ".join(_MAGIC)}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if etag is not None:
        headers["If-None-Match"] = etag
    allowlist = await asyncio.to_thread(allowlist_for, url, mcp_allowlist())
    try:
        async with PinnedAsyncClient(
            timeout=httpx2.Timeout(FETCH_TIMEOUT_SECONDS),
            transport=transport,
            private_allowlist=allowlist,
        ) as client:
            response = await client.send(
                client.build_request("GET", url, headers=headers), stream=True
            )
            try:
                if response.status_code == 304:
                    return Fetched("not_modified")
                if response.status_code == 404:
                    return Fetched("missing")
                if response.status_code != 200:
                    return Fetched("failed", reason=f"status_{response.status_code}")
                media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if media_type not in _MAGIC:
                    return Fetched("failed", reason="content_type")
                data = await _read_capped(response)
            finally:
                await response.aclose()
    except UrlRefusedError:
        return Fetched("failed", reason="address_refused")
    except (httpx2.HTTPError, httpx2.InvalidURL) as exc:
        return Fetched("failed", reason=type(exc).__name__)
    if data is None:
        return Fetched("failed", reason="too_large")
    if not _is_image(data, media_type):
        return Fetched("failed", reason="not_an_image")
    sent = response.headers.get("etag")
    if sent is None or len(sent) > 128:
        sent = '"' + hashlib.sha256(data).hexdigest()[:16] + '"'
    return Fetched("image", image=data, media_type=media_type, etag=sent)


def audience_of(linked_app: LinkedApp) -> LinkedAppAudience:
    """The stored audience columns as the API's audience object."""
    if linked_app.audience_kind == "group":
        return LinkedAppGroupAudience(kind="group", group=linked_app.audience_group or "")
    if linked_app.audience_kind == "admins":
        return LinkedAppAdminsAudience(kind="admins")
    return LinkedAppOrganizationAudience(kind="organization")


def to_read(linked_app: LinkedApp) -> LinkedAppRead:
    """A linked app as the API answers it - never its token, only whether it has one."""
    return LinkedAppRead(
        name=linked_app.name,
        title=linked_app.title,
        description=linked_app.description,
        icon=linked_app.icon,
        url=linked_app.url,
        audience=audience_of(linked_app),
        thumbnail_url=linked_app.thumbnail_url,
        has_thumbnail_token=linked_app.thumbnail_token_encrypted is not None,
        created_at=linked_app.created_at,
        updated_at=linked_app.updated_at,
    )


def _thumbnail(
    image: bytes | None, media_type: str | None, etag: str | None, *, retryable: bool = False
) -> LinkedAppThumbnailRead:
    if image is None or media_type is None:
        return LinkedAppThumbnailRead(
            version_id=None, state="unavailable", image=None, retryable=retryable
        )
    return LinkedAppThumbnailRead(
        version_id=etag,
        state="ready",
        image=f"data:{media_type};base64," + base64.b64encode(image).decode("ascii"),
    )


def _stored(linked_app: LinkedApp, *, retryable: bool = False) -> LinkedAppThumbnailRead:
    return _thumbnail(
        linked_app.thumbnail_image,
        linked_app.thumbnail_media_type,
        linked_app.thumbnail_etag,
        retryable=retryable,
    )


def _fresh(linked_app: LinkedApp, now: datetime) -> bool:
    checked = linked_app.thumbnail_fetched_at
    if checked is None:
        return False
    return now - checked < (FRESH_FOR if linked_app.thumbnail_image else RECHECK_EMPTY_AFTER)


class LinkedAppService:
    """Lists, puts and removes an organization's linked apps, and serves their screenshots."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def _sees(self, ctx: AuthContext) -> tuple[bool, set[str]]:
        """Whether the caller is an administrator, and the names of their groups."""
        if ctx.has(Perm.ORG_SETTINGS):
            return True, set()
        if ctx.user_id is None:
            return False, set()
        names = await group_repo.names_for_member(
            self.db, organization_id=ctx.organization_id, user_id=ctx.user_id
        )
        return False, set(names)

    @staticmethod
    def _visible(linked_app: LinkedApp, *, admin: bool, groups: set[str]) -> bool:
        if admin or linked_app.audience_kind == "organization":
            return True
        return linked_app.audience_kind == "group" and linked_app.audience_group in groups

    async def list_visible(self, ctx: AuthContext) -> list[LinkedApp]:
        """The organization's linked apps the caller may see, by title."""
        apps = await linked_app_repo.list_for_org(self.db, ctx.organization_id)
        admin, groups = await self._sees(ctx)
        return [app for app in apps if self._visible(app, admin=admin, groups=groups)]

    async def put(self, ctx: AuthContext, name: str, data: LinkedAppPut) -> tuple[LinkedApp, bool]:
        """Create the app called `name`, or replace it with `data`; True when it is new.

        Replacing an app with what it already holds writes nothing and audits
        nothing, so a sync that puts every app on each run stays quiet. A body
        without `thumbnail_token` keeps the stored token; an explicit null clears
        it. A new `thumbnail_url` drops the stored screenshot. Audited
        `linked_app.created` or `linked_app.updated` with the fields that
        changed - never the token.
        """
        scope = VaultScope.organization(ctx.organization_id)
        audience = data.audience
        token = data.thumbnail_token.get_secret_value() if data.thumbnail_token else None
        fields: dict[str, object] = {
            "title": data.title,
            "description": data.description,
            "icon": data.icon,
            "url": data.url,
            "audience_kind": audience.kind,
            "audience_group": audience.group
            if isinstance(audience, LinkedAppGroupAudience)
            else None,
            "thumbnail_url": data.thumbnail_url,
        }
        existing = await linked_app_repo.get_by_name(
            self.db, organization_id=ctx.organization_id, name=name
        )
        if existing is None:
            sealed = seal(token, scope=scope) if token is not None else None
            created = await linked_app_repo.create(
                self.db,
                organization_id=ctx.organization_id,
                name=name,
                **fields,
                thumbnail_token_encrypted=sealed.ciphertext if sealed else None,
                secret_key_version=sealed.key_version if sealed else current_key_version(),
            )
            await self._audit(ctx, "linked_app.created", name, [])
            return created, True
        changed = {key: value for key, value in fields.items() if getattr(existing, key) != value}
        # Left out, the token is kept; only an explicit null clears it.
        if "thumbnail_token" not in data.model_fields_set:
            held, readable = token, True
        else:
            try:
                held, readable = self._token(existing), True
            except BadRequestError:  # sealed under a key no longer configured: replace it
                held, readable = None, False
        if token != held or not readable:
            sealed = seal(token, scope=scope) if token is not None else None
            changed["thumbnail_token_encrypted"] = sealed.ciphertext if sealed else None
            changed["secret_key_version"] = (
                sealed.key_version if sealed else existing.secret_key_version
            )
        if not changed:
            return existing, False
        if "thumbnail_url" in changed:
            changed.update(
                thumbnail_image=None,
                thumbnail_media_type=None,
                thumbnail_etag=None,
                thumbnail_fetched_at=None,
            )
        audited = sorted(
            {"thumbnail_token" if key.startswith("thumbnail_token") else key for key in changed}
            & {*fields, "thumbnail_token"}
        )
        updated = await linked_app_repo.update(self.db, db_linked_app=existing, update_data=changed)
        await self._audit(ctx, "linked_app.updated", name, audited)
        return updated, False

    async def delete(self, ctx: AuthContext, name: str) -> None:
        """Remove the app called `name`. Audited `linked_app.deleted`.

        Raises:
            NotFoundError: The organization has no linked app of that name.
        """
        existing = await linked_app_repo.get_by_name(
            self.db, organization_id=ctx.organization_id, name=name
        )
        if existing is None:
            raise NotFoundError(message="Linked app not found", details={"name": name})
        await linked_app_repo.delete(self.db, existing)
        await self._audit(ctx, "linked_app.deleted", name, [])

    async def thumbnail(self, ctx: AuthContext, name: str) -> LinkedAppThumbnailRead:
        """The app's screenshot, for a caller who may see the app.

        Raises:
            NotFoundError: No linked app of that name, or one the caller may not see.
        """
        linked_app = await linked_app_repo.get_by_name(
            self.db, organization_id=ctx.organization_id, name=name, with_image=True
        )
        admin, groups = await self._sees(ctx)
        if linked_app is None or not self._visible(linked_app, admin=admin, groups=groups):
            raise NotFoundError(message="Linked app not found", details={"name": name})
        url = linked_app.thumbnail_url
        if url is None or _fresh(linked_app, datetime.now(UTC)):
            return _stored(linked_app)
        if not await hold_name_within(
            self.db, LockScope.LINKED_APP_THUMBNAIL, str(linked_app.id), wait_ms=_LOCK_WAIT_MS
        ):
            return _stored(linked_app, retryable=True)
        # Asked and stored by whoever held the lock while this request waited.
        await self.db.refresh(
            linked_app,
            attribute_names=[
                "thumbnail_image",
                "thumbnail_media_type",
                "thumbnail_etag",
                "thumbnail_fetched_at",
            ],
        )
        if _fresh(linked_app, datetime.now(UTC)):
            return _stored(linked_app)
        return await self._refetch(linked_app, url)

    async def _refetch(self, linked_app: LinkedApp, url: str) -> LinkedAppThumbnailRead:
        """Ask the host again, record what it answered, and serve the result."""
        try:
            token = self._token(linked_app)
        except BadRequestError:
            fetched = Fetched("failed", reason="token_unreadable")
        else:
            revalidate = linked_app.thumbnail_etag if linked_app.thumbnail_image else None
            fetched = await fetch_thumbnail(url, token=token, etag=revalidate)
        image = linked_app.thumbnail_image
        media_type = linked_app.thumbnail_media_type
        etag = linked_app.thumbnail_etag
        if fetched.outcome == "image":
            image, media_type, etag = fetched.image, fetched.media_type, fetched.etag
        elif fetched.outcome == "missing":
            image = media_type = etag = None
        elif fetched.outcome == "failed":
            logger.warning(
                "linked_app_thumbnail_unavailable",
                extra={"linked_app": linked_app.name, "reason": fetched.reason},
            )
        await linked_app_repo.update(
            self.db,
            db_linked_app=linked_app,
            update_data={
                "thumbnail_image": image,
                "thumbnail_media_type": media_type,
                "thumbnail_etag": etag,
                "thumbnail_fetched_at": datetime.now(UTC),
            },
        )
        return _thumbnail(image, media_type, etag, retryable=fetched.outcome == "failed")

    @staticmethod
    def _token(linked_app: LinkedApp) -> str | None:
        if linked_app.thumbnail_token_encrypted is None:
            return None
        return unseal(
            linked_app.thumbnail_token_encrypted,
            scope=VaultScope.organization(linked_app.organization_id),
            key_version=linked_app.secret_key_version,
        )

    async def _audit(self, ctx: AuthContext, action: str, name: str, fields: list[str]) -> None:
        await record_audit(
            self.db,
            actor_user_id=ctx.user_id,
            organization_id=ctx.organization_id,
            action=action,
            target_type="linked_app",
            target_id=name,
            details={"name": name, "fields": fields} if fields else {"name": name},
        )

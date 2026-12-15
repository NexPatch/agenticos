"""Linked apps - web apps the organization runs elsewhere, listed beside its pages.

An organization often has a few web applications of its own that are not pages
an agent published: a tool a team built, an internal dashboard on another host.
A linked app puts one of them in the Apps gallery as a card that opens its
address in a new tab, so people find their apps in one place. Nothing of the
app runs here and nothing here signs anybody in to it: the app keeps its own
sign-in, and the card is only a way there.

**The name is the identity within the organization.** An outside tool that
keeps the list in step - a deployment's setup listing the apps it hosts - puts
each app by name and deletes the names it no longer lists, so a re-run converges
instead of adding a second card.

**Who sees one is its audience**: the whole organization, the members of one
group (by the group's name, so a list kept outside can name a department before
anybody has been added to it), or the organization's administrators only.

**Its preview is fetched, not drawn.** The app's host makes the screenshot; the
platform fetches it from `thumbnail_url` with the write-only `thumbnail_token`
sealed in the vault, keeps the last image with its `ETag`, and asks again only
when that copy is older than a few minutes - so a listing never reaches the
app's host on every page load.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, deferred, mapped_column

from app.db.base import Base, TimestampMixin


class LinkedApp(Base, TimestampMixin):
    """One outside web app listed in an organization's Apps gallery."""

    __tablename__ = "linked_apps"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(30), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    icon: Mapped[str | None] = mapped_column(String(64), nullable=True)
    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    # `organization`, `group` (with `audience_group`, a group's name) or `admins`.
    audience_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    audience_group: Mapped[str | None] = mapped_column(String(128), nullable=True)
    thumbnail_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Sealed for the organization; sent as a Bearer token to `thumbnail_url` only.
    thumbnail_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Which vault master key sealed `thumbnail_token_encrypted` (`vault-rotate`).
    secret_key_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    # The last image fetched, its type and the `ETag` it came with. Deferred: a
    # listing never needs the bytes, only the thumbnail route does.
    thumbnail_image: Mapped[bytes | None] = deferred(mapped_column(LargeBinary, nullable=True))
    thumbnail_media_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    thumbnail_etag: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # When `thumbnail_url` was last asked, whatever it answered.
    thumbnail_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="uq_linked_app_org_name"),
        CheckConstraint(
            "audience_kind IN ('organization', 'group', 'admins')",
            name="ck_linked_app_audience_kind",
        ),
        CheckConstraint(
            "(audience_kind = 'group') = (audience_group IS NOT NULL)",
            name="ck_linked_app_audience_group",
        ),
    )

    def __repr__(self) -> str:
        return f"<LinkedApp(org={self.organization_id}, name={self.name})>"

"""Linked apps, and one stored preview per page version.

`linked_apps` lists an organization's own web apps that run elsewhere in its
Apps gallery: a title, an address opened in a new tab, an audience (the whole
organization, one group by name, or its administrators), and where the app's
host serves its screenshot. The token for that address is sealed in the vault
for the organization (`thumbnail_token_encrypted`, with `secret_key_version`
for `vault-rotate`); the last image fetched is kept on the row with its `ETag`,
so a listing does not reach the host every time it is opened.

`artifact_version_thumbnails` replaces each API worker's own short-lived copy
of a page's preview: versions are immutable and their preview is drawn without
live data, so one stored image serves every reader for as long as the version
is kept, and goes with it (ON DELETE CASCADE). Both tables are new and empty;
the downgrade drops them, and the images are drawn or fetched again on demand.

Revision ID: 0414_linked_apps_thumbnails
Revises: 0413_merge_chat_embedding
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0414_linked_apps_thumbnails"
down_revision: str | None = "0413_merge_chat_embedding"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "linked_apps",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=30), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.String(length=2000), nullable=True),
        sa.Column("icon", sa.String(length=64), nullable=True),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column("audience_kind", sa.String(length=16), nullable=False),
        sa.Column("audience_group", sa.String(length=128), nullable=True),
        sa.Column("thumbnail_url", sa.String(length=2048), nullable=True),
        sa.Column("thumbnail_token_encrypted", sa.Text(), nullable=True),
        sa.Column("secret_key_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("thumbnail_image", sa.LargeBinary(), nullable=True),
        sa.Column("thumbnail_media_type", sa.String(length=32), nullable=True),
        sa.Column("thumbnail_etag", sa.String(length=128), nullable=True),
        sa.Column("thumbnail_fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(audience_kind = 'group') = (audience_group IS NOT NULL)",
            name=op.f("linked_apps_ck_linked_app_audience_group_check"),
        ),
        sa.CheckConstraint(
            "audience_kind IN ('organization', 'group', 'admins')",
            name=op.f("linked_apps_ck_linked_app_audience_kind_check"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("linked_apps_organization_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("linked_apps_pkey")),
        sa.UniqueConstraint("organization_id", "name", name="uq_linked_app_org_name"),
    )
    op.create_table(
        "artifact_version_thumbnails",
        sa.Column("version_id", sa.UUID(), nullable=False),
        sa.Column("image", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["artifact_versions.id"],
            name=op.f("artifact_version_thumbnails_version_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("version_id", name=op.f("artifact_version_thumbnails_pkey")),
    )


def downgrade() -> None:
    op.drop_table("artifact_version_thumbnails")
    op.drop_table("linked_apps")

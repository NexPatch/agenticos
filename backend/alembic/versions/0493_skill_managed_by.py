"""Record where a skill is managed when it is not managed here.

A skill written from an outside source, such as a repository a deployment
installs from, names that source, where to read it and where to ask for a
change. Such a skill is read-only to everyone but the deployment's managed
writers (``MANAGED_SKILLS_WRITERS``).

Revision ID: 0493_skill_managed_by
Revises: 0492_merge_linked_apps
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0493_skill_managed_by"
down_revision: str | None = "0492_merge_linked_apps"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("skills", sa.Column("managed_by", sa.String(200), nullable=True))
    op.add_column("skills", sa.Column("managed_source_url", sa.String(500), nullable=True))
    op.add_column("skills", sa.Column("managed_issue_url", sa.String(1000), nullable=True))


def downgrade() -> None:
    op.drop_column("skills", "managed_issue_url")
    op.drop_column("skills", "managed_source_url")
    op.drop_column("skills", "managed_by")

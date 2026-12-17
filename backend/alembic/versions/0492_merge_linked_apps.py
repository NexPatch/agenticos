"""Join the linked apps and stored previews history to the released one.

`0414_linked_apps_thumbnails` was written on top of `0413_merge_chat_embedding`
before the released history went on from the same revision. Its id stays as it
is, so a database already at it upgrades through the released revisions it lacks
and then this one. Neither side touches the other's tables.
"""

revision: str = "0492_merge_linked_apps"
down_revision: tuple[str, str] = ("0491_tool_call_ui_visibility", "0414_linked_apps_thumbnails")
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

"""promote ticket_key, repo, pr_number out of ingested_items.extra

Revision ID: a91f3c7d2e10
Revises: 46d639de5dd0
Create Date: 2026-12-10 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a91f3c7d2e10"
down_revision: str | Sequence[str] | None = "46d639de5dd0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Three fields that correlation/Decision Debt filter on lived inside
    the `extra` JSONB blob, against the schema's own "never query into
    `extra`" rule (ADR 0029). Added as nullable columns, backfilled from
    `extra` for existing rows, and indexed. `extra` itself is left as-is
    for existing rows (harmless leftovers); new rows no longer carry
    these keys there."""
    op.add_column("ingested_items", sa.Column("ticket_key", sa.String(64), nullable=True))
    op.add_column("ingested_items", sa.Column("repo", sa.String(255), nullable=True))
    op.add_column("ingested_items", sa.Column("pr_number", sa.Integer(), nullable=True))

    op.execute(
        """
        UPDATE ingested_items
        SET ticket_key = extra->>'key'
        WHERE source = 'jira' AND extra ? 'key'
        """
    )
    op.execute(
        """
        UPDATE ingested_items
        SET repo = extra->>'repo'
        WHERE source = 'github' AND extra ? 'repo'
        """
    )
    # Guarded cast: only a purely numeric value is ever converted.
    op.execute(
        """
        UPDATE ingested_items
        SET pr_number = (extra->>'pr_number')::integer
        WHERE source = 'github'
          AND source_type = 'review_comment'
          AND extra->>'pr_number' ~ '^[0-9]+$'
        """
    )

    op.create_index(
        "ix_ingested_items_user_ticket_key",
        "ingested_items",
        ["user_id", "ticket_key"],
        postgresql_where=sa.text("ticket_key IS NOT NULL"),
    )
    op.create_index(
        "ix_ingested_items_user_repo_pr",
        "ingested_items",
        ["user_id", "repo", "pr_number"],
        postgresql_where=sa.text("repo IS NOT NULL"),
    )


def downgrade() -> None:
    """Restores the `extra` keys from the columns before dropping them, so
    a downgrade doesn't lose data for rows ingested after the upgrade."""
    op.execute(
        """
        UPDATE ingested_items
        SET extra = extra || jsonb_strip_nulls(jsonb_build_object(
            'key', ticket_key, 'repo', repo, 'pr_number', pr_number
        ))
        WHERE ticket_key IS NOT NULL OR repo IS NOT NULL OR pr_number IS NOT NULL
        """
    )
    op.drop_index("ix_ingested_items_user_repo_pr", table_name="ingested_items")
    op.drop_index("ix_ingested_items_user_ticket_key", table_name="ingested_items")
    op.drop_column("ingested_items", "pr_number")
    op.drop_column("ingested_items", "repo")
    op.drop_column("ingested_items", "ticket_key")

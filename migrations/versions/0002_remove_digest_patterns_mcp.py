"""Remove the old plan's digest, patterns and MCP storage (DECISIONS 2026-12-18, point 5).

The digest and weekly patterns are agent skills over `recap export` now, and there is no
MCP server. This drops `digests`, `pattern_findings`, `mcp_tokens` and the `pattern_facts`
view (the patterns skill reads the export, not the view), and any queued `send_digest` or
`find_patterns` job, which the worker could no longer parse.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-18 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from recap.db import tenant_rls_ddl

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("digests", "pattern_findings", "mcp_tokens")


def upgrade() -> None:
    # queue_jobs is under FORCEd RLS; the system scope lets this one statement see every row.
    op.execute("SET LOCAL app.scope = 'system'")
    op.execute("DELETE FROM queue_jobs WHERE kind IN ('send_digest', 'find_patterns')")
    op.execute("DROP VIEW pattern_facts")
    for table in TABLES:
        op.drop_table(table)


def _tenanted(*columns: sa.Column) -> list[sa.Column]:
    return [
        *columns,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "tenant_id", sa.Uuid(), server_default=sa.text("app_tenant_id()"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def downgrade() -> None:
    op.create_table(
        "digests",
        *_tenanted(
            sa.Column("for_date", sa.Date(), nullable=False),
            sa.Column("body_md", sa.Text(), nullable=False),
            sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("delivery_status", sa.Text(), nullable=False),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "for_date"),
    )
    op.create_table(
        "pattern_findings",
        *_tenanted(
            sa.Column("period_start", sa.Date(), nullable=False),
            sa.Column("period_end", sa.Date(), nullable=False),
            sa.Column("rule", sa.Text(), nullable=False),
            sa.Column("summary", sa.Text(), nullable=False),
            sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "mcp_tokens",
        *_tenanted(
            sa.Column("token_hash", sa.Text(), nullable=False),
            sa.Column("label", sa.Text(), nullable=False),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    for table in TABLES:
        for statement in tenant_rls_ddl(table):
            op.execute(statement)
    op.execute("""
    CREATE VIEW pattern_facts WITH (security_invoker = true) AS
    SELECT ce.id AS event_id, ce.tenant_id, c.report_date, ce.type, ce.subtype,
           ce.needs_action, ee.entity_id, ee.kind AS entity_kind, ee.heard_as, ee.resolved
    FROM capture_events ce
    JOIN captures c ON c.id = ce.capture_id AND c.is_current
    LEFT JOIN event_entities ee ON ee.capture_event_id = ce.id
    """)

"""optimizations table (OmniTune query-optimizer results)

Revision ID: 202606110001
Revises: 202605170001
Create Date: 2026-06-11

Mirrors OptimizationRecord in infrastructure/persistence/models.py.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# Alembic identifiers.
revision: str = "202606110001"
down_revision: str | None = "202605170001"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "optimizations",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("connection_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("db_engine", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("language", sa.String(length=16), nullable=False, server_default="sql"),
        sa.Column("original_sql", sa.Text, nullable=False, server_default=""),
        sa.Column("optimized_sql", sa.Text, nullable=False, server_default=""),
        sa.Column("was_rewritten", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("applied_rule", sa.String(length=64), nullable=False, server_default=""),
        sa.Column(
            "equivalence_checked", sa.Boolean, nullable=False, server_default=sa.false()
        ),
        sa.Column("improvement_ratio", sa.Float, nullable=True),
        sa.Column("findings_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error", sa.Text, nullable=False, server_default=""),
        sa.Column("duration_ms", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_optimizations_connection_fingerprint",
        "optimizations",
        ["connection_fingerprint"],
    )
    op.create_index("ix_optimizations_created_at", "optimizations", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_optimizations_created_at", table_name="optimizations")
    op.drop_index("ix_optimizations_connection_fingerprint", table_name="optimizations")
    op.drop_table("optimizations")

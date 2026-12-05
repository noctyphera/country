"""Durable phased battles and country-war consent; old wars keep their old rules."""

from alembic import op
import sqlalchemy as sa

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("country_wars", "wars"):
        op.add_column(table, sa.Column("battle", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
        op.add_column(table, sa.Column("next_tick_at", sa.DateTime(timezone=True), nullable=True))
        op.create_index("ix_" + table + "_next_tick_at", table, ["next_tick_at"])
    op.add_column("country_wars", sa.Column("status", sa.String(16), nullable=False, server_default="active"))
    op.execute("UPDATE country_wars SET status='resolved' WHERE resolved_at IS NOT NULL")


def downgrade():
    op.drop_column("country_wars", "status")
    for table in ("country_wars", "wars"):
        op.drop_index("ix_" + table + "_next_tick_at", table_name=table)
        op.drop_column(table, "next_tick_at")
        op.drop_column(table, "battle")

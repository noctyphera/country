"""Manual country stages, frozen expedition loot, and single-use case-sale receipts.

Revision ID: 0009
Revises: 0008
"""

from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("countries", sa.Column("stage", sa.Integer(), nullable=False, server_default="0"))
    op.create_check_constraint("country_stage_nonnegative", "countries", "stage >= 0")
    op.alter_column("countries", "stage", server_default=None)
    op.add_column("expeditions", sa.Column("details", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
    op.alter_column("expeditions", "details", server_default=None)
    op.add_column("collections", sa.Column("cost_total", sa.Numeric(38, 0), nullable=False, server_default="0"))
    op.add_column("collections", sa.Column("cost_estimated", sa.Boolean(), nullable=False, server_default=sa.false()))
    # Historical purchase costs were never stored. Do not invent actual expenses.
    op.execute("UPDATE collections SET cost_estimated = true WHERE category = 'case' AND amount > 0")
    op.alter_column("collections", "cost_total", server_default=None)
    op.alter_column("collections", "cost_estimated", server_default=None)
    op.create_check_constraint("collection_cost_nonnegative", "collections", "cost_total >= 0")
    op.create_table(
        "case_openings",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("country_id", sa.Integer(), sa.ForeignKey("countries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("case_kind", sa.String(32), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column("resources", sa.JSON(), nullable=False),
        sa.Column("report", sa.Text(), nullable=False),
        sa.Column("case_cost", sa.Numeric(38, 0), nullable=False),
        sa.Column("cost_estimated", sa.Boolean(), nullable=False),
        sa.Column("sale_income", sa.BigInteger(), nullable=True),
        sa.Column("sold_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "quantity > 0 AND case_cost >= 0 AND (sale_income IS NULL OR sale_income >= 0)",
            name="case_opening_nonnegative",
        ),
        sa.CheckConstraint("(sale_income IS NULL) = (sold_at IS NULL)", name="case_opening_sale_state"),
    )
    op.create_index("ix_case_openings_owner_id", "case_openings", ["country_id", "id"])


def downgrade():
    op.drop_table("case_openings")
    op.drop_constraint("collection_cost_nonnegative", "collections", type_="check")
    op.drop_column("collections", "cost_estimated")
    op.drop_column("collections", "cost_total")
    op.drop_column("expeditions", "details")
    op.drop_constraint("country_stage_nonnegative", "countries", type_="check")
    op.drop_column("countries", "stage")

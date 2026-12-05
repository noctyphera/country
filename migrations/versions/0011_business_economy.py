"""Licensed business, payroll, equipment and durable supply deliveries."""

from alembic import op
import sqlalchemy as sa

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "businesses",
        sa.Column("country_id", sa.Integer(), sa.ForeignKey("countries.id", ondelete="CASCADE"), primary_key=True),
        *[sa.Column(k, sa.Integer(), nullable=False) for k in ("level", "warehouse_level")],
        *[sa.Column(k, sa.BigInteger(), nullable=False) for k in ("revision", "workers", "land_reserved")],
        sa.Column("departments", sa.JSON(), nullable=False),
        *[
            sa.Column(k, sa.Numeric(38, 12), nullable=False)
            for k in (
                "cash",
                "salary_reserve",
                "tax_reserve",
                "total_profit",
                "kits",
                "energy_stock",
                "resignation_carry",
            )
        ],
        *[
            sa.Column(k, sa.DateTime(timezone=True), nullable=True)
            for k in ("salary_exhausted_at", "next_resign_at", "blocked_until")
        ],
        *[
            sa.Column(k, sa.DateTime(timezone=True), nullable=False)
            for k in ("tax_due_at", "last_settled_at", "created_at")
        ],
        sa.Column("status", sa.String(16), nullable=False),
        sa.CheckConstraint(
            "level >= 1 AND revision >= 1 AND workers >= 0 AND land_reserved >= 0 AND warehouse_level >= 1",
            name="business_structure_valid",
        ),
        sa.CheckConstraint(
            "cash >= 0 AND salary_reserve >= 0 AND tax_reserve >= 0 AND kits >= 0 AND energy_stock >= 0 AND resignation_carry >= 0 AND resignation_carry < 1",
            name="business_funds_valid",
        ),
    )
    for column in ("tax_due_at", "last_settled_at"):
        op.create_index("ix_businesses_" + column, "businesses", [column])
    op.create_table(
        "business_equipment",
        sa.Column(
            "country_id", sa.Integer(), sa.ForeignKey("businesses.country_id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("kind", sa.String(24), primary_key=True),
        *[sa.Column(k, sa.Integer(), nullable=False) for k in ("amount", "production_level", "efficiency_level")],
        sa.Column("invested_total", sa.Numeric(38, 0), nullable=False),
        sa.CheckConstraint(
            "amount >= 0 AND invested_total >= 0 AND production_level >= 1 AND efficiency_level >= 1",
            name="business_equipment_valid",
        ),
    )
    op.create_table(
        "business_shipments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "country_id", sa.Integer(), sa.ForeignKey("businesses.country_id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("price", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("arrives_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("amount > 0 AND price > 0", name="business_shipment_valid"),
    )
    for column in ("country_id", "arrives_at"):
        op.create_index("ix_business_shipments_" + column, "business_shipments", [column])
    op.create_index(
        "ix_business_shipments_pending",
        "business_shipments",
        ["country_id", "arrives_at"],
        postgresql_where=sa.text("delivered_at IS NULL"),
    )


def downgrade():
    op.drop_table("business_shipments")
    op.drop_table("business_equipment")
    op.drop_table("businesses")

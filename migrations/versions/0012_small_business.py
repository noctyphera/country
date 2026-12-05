"""A small, capped beginner enterprise independent from the advanced business."""

from alembic import op
import sqlalchemy as sa

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "small_businesses",
        sa.Column("country_id", sa.Integer(), sa.ForeignKey("countries.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("level", sa.Integer(), nullable=False),
        sa.Column("cash", sa.Numeric(38, 12), nullable=False),
        sa.Column("last_settled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("level >= 1 AND cash >= 0", name="small_business_valid"),
    )


def downgrade():
    op.drop_table("small_businesses")

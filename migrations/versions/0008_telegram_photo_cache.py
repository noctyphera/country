"""Cache uploaded Telegram photos without tracking player menus.

Revision ID: 0008
Revises: 0007
"""

from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "telegram_photos",
        sa.Column("bot_id", sa.BigInteger(), nullable=False),
        sa.Column("asset_path", sa.String(512), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("file_id", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("bot_id", "asset_path"),
    )


def downgrade():
    op.drop_table("telegram_photos")

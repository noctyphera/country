"""Trade history, unique collectible items and bank progression.

Revision ID: 0007
Revises: 0006
"""

from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

# Historical resale prices from the seven original items. A migration must not
# change its compensation when the live balance configuration changes later.
LEGACY_RESALE = {
    "sportcar": 112500,
    "villa": 300000,
    "yacht": 675000,
    "jet": 1500000,
    "painting": 450000,
    "watch": 187500,
    "island": 7500000,
}


def refund_cte():
    prices = ",".join(f"('{key}',{price})" for key, price in LEGACY_RESALE.items())
    return f"""WITH old_prices(kind,price) AS (VALUES {prices}), refunds AS (
      SELECT x.country_id, SUM((x.amount::numeric-1)*p.price) AS amount
      FROM collections x JOIN old_prices p ON p.kind=x.kind
      WHERE x.category='property' AND x.amount>1 GROUP BY x.country_id
    ) """


def upgrade():
    op.create_table(
        "crypto_trades",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("country_id", sa.Integer(), nullable=False),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column("price", sa.BigInteger(), nullable=False),
        sa.Column("total", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["country_id"], ["countries.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "side IN ('buy','sell') AND quantity > 0 AND price > 0 AND total > 0", name="crypto_trade_valid"
        ),
    )
    op.create_index("ix_crypto_trades_country_recent", "crypto_trades", ["country_id", "id"])
    op.add_column("bank_deposits", sa.Column("early_loss_share", sa.Float(), nullable=False, server_default="0.05"))
    op.add_column("bank_deposits", sa.Column("paid_amount", sa.BigInteger(), nullable=True))
    op.add_column("bank_deposits", sa.Column("closed_early", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_check_constraint(
        "bank_early_valid",
        "bank_deposits",
        "early_loss_share >= 0 AND early_loss_share < 1 AND (paid_amount IS NULL OR paid_amount >= 0)",
    )
    op.execute("UPDATE bank_deposits SET paid_amount=payout WHERE claimed_at IS NOT NULL")
    connection = op.get_bind()
    overflow = connection.scalar(
        sa.text(
            refund_cte()
            + """SELECT EXISTS(
        SELECT 1 FROM refunds r JOIN countries c ON c.id=r.country_id WHERE c.money::numeric+r.amount>9223372036854775807
    )"""
        )
    )
    if overflow:
        raise RuntimeError("Компенсация имущества превысит диапазон баланса; миграция отменена без потери предметов.")
    op.execute(refund_cte() + "UPDATE countries c SET money=c.money+r.amount FROM refunds r WHERE c.id=r.country_id")
    op.execute(
        refund_cte()
        + """INSERT INTO game_events(country_id,text,created_at)
        SELECT country_id,'Каталог имущества обновлён. Лишние экземпляры обменяны по прежней цене продажи: ¤'||amount::text,now() FROM refunds"""
    )
    legacy_keys = ",".join(f"'{key}'" for key in LEGACY_RESALE)
    op.execute(f"UPDATE collections SET amount=1 WHERE category='property' AND amount>1 AND kind IN ({legacy_keys})")
    op.create_check_constraint("property_unique_item", "collections", "category != 'property' OR amount <= 1")
    op.execute("DELETE FROM pending_inputs")


def downgrade():
    op.drop_constraint("property_unique_item", "collections", type_="check")
    op.drop_constraint("bank_early_valid", "bank_deposits", type_="check")
    op.drop_column("bank_deposits", "closed_early")
    op.drop_column("bank_deposits", "paid_amount")
    op.drop_column("bank_deposits", "early_loss_share")
    op.drop_index("ix_crypto_trades_country_recent", table_name="crypto_trades")
    op.drop_table("crypto_trades")

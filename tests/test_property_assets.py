"""Expensive collections keep their entry prices and a complete residence image ladder."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import hashlib
from io import BytesIO
import pytest
from PIL import Image
from sqlalchemy import select

from game.config import RULES, validate_rules
from game.bot.assets import ROOT
from game.bot.photo_cache import photo_source, prepare_photo
from game.models import Country, Inventory, Business, utcnow
from game.services.business import BusinessService
from game.business_tick import settle_businesses

ENTRY_AND_OLD_TOP = {
    "sportcar": (150000, 13597114),
    "villa": (400000, 36258972),
    "yacht": (900000, 81582687),
    "jet": (2000000, 181294860),
    "painting": (600000, 54388458),
    "watch": (250000, 22661857),
    "island": (10000000, 906474304),
}


@pytest.mark.parametrize("category", ENTRY_AND_OLD_TOP)
def test_property_entry_price_retained_and_smooth_growth_to_billions(category):
    entry, old_top = ENTRY_AND_OLD_TOP[category]
    items = sorted((s for s in RULES["properties"].values() if s["category"] == category), key=lambda s: s["tier"])
    assert len(items) == 10 and items[0]["price"] == entry
    assert old_top * 1000 <= items[-1]["price"] <= old_top * 5000
    assert 10**10 <= items[-1]["price"] < 10**12
    ideal = (items[-1]["price"] / entry) ** (1 / 9)
    for a, b in zip(items, items[1:], strict=False):
        assert a["price"] < b["price"] < 2**63
        assert b["price"] / a["price"] == pytest.approx(ideal, rel=0.01)


@pytest.mark.parametrize("index", range(20))
def test_residence_image_exists_and_can_be_sent_as_telegram_photo(index):
    spec = RULES["residence"]["levels"][index]
    path = ROOT / spec["image"]
    assert path.name == f"level_{index + 1:02d}.png"
    assert path.is_file() and path.stat().st_size > 10000
    with Image.open(path) as image:
        assert image.width >= 1024 and image.height >= 768
        image.verify()
    source = photo_source(path, RULES["media"])
    upload = prepare_photo(source, RULES["media"])
    assert len(upload.data) < 10 * 1024 * 1024
    with Image.open(BytesIO(upload.data)) as image:
        assert image.format == "JPEG" and max(image.size) <= RULES["media"]["max_side"]


def test_residence_levels_have_distinct_images():
    hashes = [hashlib.sha256((ROOT / s["image"]).read_bytes()).hexdigest() for s in RULES["residence"]["levels"]]
    assert len(set(hashes)) == 20


@pytest.mark.parametrize("hours", [0.25, 0.5, 1])
def test_valid_fractional_business_interval_and_full_jpeg_quality_are_allowed(hours):
    rules = deepcopy(RULES)
    rules["business"]["resignation_interval_hours"] = hours
    rules["business"]["upgrade_money_growth"] = rules["business"]["revenue_growth"]
    rules["media"]["jpeg_quality"] = 100
    validate_rules(rules)


@pytest.mark.parametrize("hours", [0, -0.5, True, float("nan")])
def test_invalid_business_interval_remains_rejected(hours):
    rules = deepcopy(RULES)
    rules["business"]["resignation_interval_hours"] = hours
    with pytest.raises(ValueError):
        validate_rules(rules)


async def test_half_hour_resignation_period_is_supported_by_actual_postgres(world):
    at = utcnow()
    rules = deepcopy(RULES)
    rules["business"]["resignation_interval_hours"] = 0.5
    async with world.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.money = 10**12
        c.population = rules["business"]["minimum_free_civilians"] + rules["business"]["base_workers"]
        c.land = 10**6
        c.independent = True
        c.stage = rules["business"]["license_stage"]
        for row in await s.scalars(select(Inventory).where(Inventory.country_id == 1)):
            row.amount = 10**8
        service = BusinessService(s, rules, now=at)
        await service.open(101)
        await service.hire(101, rules["business"]["base_workers"])
        b = await s.get(Business, 1)
        before = b.workers
        when = at + timedelta(hours=rules["business"]["resignation_grace_hours"] + 1, seconds=1)
        await settle_businesses(s, rules, when)
        await s.refresh(b)
        assert b.workers < before and b.salary_reserve == Decimal(0)

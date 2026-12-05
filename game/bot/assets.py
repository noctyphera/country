"""User-supplied image files; empty placeholders never reach Telegram."""

import asyncio
from pathlib import Path
from game.services.extras import extra_state
from game.core import country

ROOT = Path(__file__).resolve().parents[2] / "assets"


def available_image(relative):
    try:
        candidate = (ROOT / relative).resolve()
        if ROOT.resolve() not in candidate.parents or not candidate.is_file() or candidate.stat().st_size == 0:
            return None
    except OSError:
        return None
    return str(candidate)


async def preview(session, rules, tg, page):
    relative = None
    caption = ""
    if page.startswith("property."):
        key = page.partition(".")[2]
        spec = rules["properties"].get(key)
        if spec:
            relative = spec["image"]
            caption = spec["name"]
    elif page == "other.residence":
        c = await country(session, tg, lock=False)
        if c.independent:
            e = await extra_state(session, c.id)
            if e.residence_level:
                spec = rules["residence"]["levels"][e.residence_level - 1]
                relative = spec["image"]
                caption = spec["name"]
    if not relative:
        return None
    path = await asyncio.to_thread(available_image, relative)
    return (path, caption) if path else None

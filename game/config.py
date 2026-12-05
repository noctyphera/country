"""Validated configuration. No secrets belong in the balance files."""

from __future__ import annotations
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def load_rules(directory: Path | None = None) -> dict:
    result: dict = {}
    for path in sorted((directory or Path(os.getenv("GAME_CONFIG_DIR", ROOT / "config"))).glob("*.json")):
        data = json.loads(path.read_text())
        duplicates = result.keys() & data.keys()
        if duplicates:
            raise ValueError(f"Duplicate config sections in {path}: {duplicates}")
        result.update(data)
    if not result:
        raise ValueError("Game configuration directory is empty")
    validate_rules(result)
    return result


def validate_rules(rules: dict) -> None:
    """Reject invalid economic configurations before opening a database connection."""

    def require(condition: bool, message: str):
        if not condition:
            raise ValueError(message)

    def finite_tree(value, path="config"):
        if isinstance(value, dict):
            for key, child in value.items():
                finite_tree(child, f"{path}.{key}")
        elif isinstance(value, list):
            for child in value:
                finite_tree(child, path)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            require(math.isfinite(value) and value >= 0, f"Expected finite nonnegative number: {path}")

    finite_tree(rules)
    from game.business_config import validate_business

    validate_business(rules, require)
    small = rules["small_business"]
    for key in (
        "open_money",
        "max_level",
        "cycle_seconds",
        "income_base",
        "income_per_level",
        "storage_cycles",
        "upgrade_money",
    ):
        require(type(small[key]) is int and small[key] > 0, "Invalid small business setting: " + key)
    require(small["max_level"] <= 2**31 - 1, "Small business level is too large")
    for key in ("open_cost", "upgrade_cost"):
        require(
            set(small[key]) <= rules["resources"].keys()
            and all(type(n) is int and n >= 0 for n in small[key].values()),
            "Invalid small business recipe",
        )
    require(
        (small["income_base"] + (small["max_level"] - 1) * small["income_per_level"]) * small["storage_cycles"] < 2**63,
        "Small business cash capacity exceeds database range",
    )
    require(
        small["upgrade_money"] * small["max_level"] ** 2 < 2**63 and small["open_money"] < 2**63,
        "Small business price exceeds database range",
    )
    media = rules["media"]
    require(
        type(media["max_side"]) is int
        and 256 <= media["max_side"] <= 2560
        and type(media["jpeg_quality"]) is int
        and 1 <= media["jpeg_quality"] <= 100
        and media["max_source_pixels"] >= media["max_side"] ** 2
        and type(media["parallel_prepares"]) is int
        and media["parallel_prepares"] > 0
        and type(media["caption_limit"]) is int
        and 1 <= media["caption_limit"] <= 1024,
        "Invalid media encoding settings",
    )
    resources = rules["resources"]
    require({"food", "water", "uranium", "rocket"} <= resources.keys(), "Missing essential resources")
    for key, spec in resources.items():
        require(type(spec["price"]) is int and spec["price"] > 0, f"Invalid resource price: {key}")
    for category in ("buildings", "units"):
        for key, spec in rules[category].items():
            require(type(spec["money"]) is int and spec["money"] >= 0, f"Invalid cost: {key}")
            require(spec["cost"].keys() <= resources.keys(), f"Unknown cost resource: {key}")
            require(all(type(v) is int and v >= 0 for v in spec["cost"].values()), f"Invalid resource cost: {key}")
            if category == "buildings":
                require(spec["land"] > 0 and spec["output"] >= 0, f"Invalid building: {key}")
                require(not spec.get("resource") or spec["resource"] in resources, f"Unknown output: {key}")
            else:
                require(spec["power"] > 0, f"Invalid military power: {key}")
    for key, value in rules["jobs"].items():
        require(value > 0, f"Invalid job interval or retention: {key}")
    require(rules["energy"]["uranium_per_nuclear"] > 0, "Nuclear fuel consumption must be positive")
    require(0 < rules["energy"]["condition_max"] <= 100, "Energy condition must be within 0..100")
    for key in ("initial_hunger", "initial_army_hunger", "initial_energy_condition"):
        require(0 <= rules["country"][key] <= 100, f"Invalid initial condition: {key}")
    require(0 < rules["recruitment"]["maximum_share"] < 1, "Invalid recruitment share")
    require(0 <= rules["disasters"]["min_damage"] <= rules["disasters"]["max_damage"] < 1, "Invalid disaster damage")
    require(
        set(rules["disasters"]["kinds"]) <= {"virus", "meteor", "aliens", "fire", "earthquake"}
        and bool(rules["disasters"]["kinds"]),
        "Invalid disaster types",
    )
    require(0 <= rules["space"]["explosion_chance"] <= 1, "Invalid rocket explosion probability")
    require(rules["space"]["duration_hours"] > 0, "Invalid expedition duration")
    for key, bounds in rules["space"]["rewards"].items():
        require(key in resources and len(bounds) == 2 and 0 <= bounds[0] <= bounds[1], f"Invalid space reward: {key}")
    market = rules["market"]
    require(
        market["system_buy_multiplier"] >= 1 and 0 < market["system_sell_multiplier"] <= 1,
        "NPC prices must not allow arbitrage",
    )
    require(
        0 <= market["transfer_fee_share"] < 1
        and type(market["transfer_daily_absolute"]) is int
        and market["transfer_daily_absolute"] > 0
        and market["transfer_window_hours"] > 0,
        "Invalid transfer constraints",
    )
    require(
        rules["economy"]["house_capacity"] > 0 and rules["economy"]["income_population_floor"] > 0,
        "Invalid population denominators",
    )
    require(rules["resources"].keys().isdisjoint(rules["units"]), "Resource and unit keys must be distinct")
    require(rules["market"]["unit_prices"].keys() == rules["units"].keys(), "Every unit needs a market price")
    require(all(type(v) is int and v > 0 for v in rules["market"]["unit_prices"].values()), "Invalid unit price")
    require(
        0 < market["unit_export_multiplier"] <= market["unit_import_multiplier"], "Unit trade must not allow arbitrage"
    )
    combat = rules["combat"]
    require(
        set(combat["roles"]) == {"soldiers"} | set(rules["units"]), "Combat roles must cover all units and infantry"
    )
    require(
        all(0 < role["share"] <= 1 for role in combat["roles"].values())
        and abs(sum(role["share"] for role in combat["roles"].values()) - 1) < 1e-9,
        "Invalid role proportions",
    )
    require(
        0 <= combat["base_efficiency"] < 1
        and type(combat["phase_seconds"]) is int
        and combat["phase_seconds"] > 0
        and type(combat["max_rounds"]) is int
        and 1 <= combat["max_rounds"] <= 96,
        "Invalid combat cadence",
    )
    require(
        combat["phases"]
        and all(
            set(p["weights"]) == set(combat["roles"])
            and all(0 < v <= 1 for v in p["weights"].values())
            and abs(sum(p["weights"].values()) - 1) < 1e-9
            for p in combat["phases"]
        ),
        "Invalid combat phase weights",
    )
    require(
        set(combat["tactics"]) == {"balanced", "assault", "defend", "maneuver"}
        and all(
            0 < t["strength"] <= 2 and 0 < t["losses"] <= 2 and set(t["beats"]) <= set(combat["tactics"])
            for t in combat["tactics"].values()
        ),
        "Invalid tactics",
    )
    require(
        0 <= combat["counter_bonus"] < 1
        and 0 < combat["unsupplied_strength"] <= 1
        and 0 < combat["repair_loss_multiplier"] <= 1
        and 0 <= combat["reinforcement_share"] <= 1
        and 0 <= combat["draw_margin_share"] < 0.1,
        "Invalid support bonuses",
    )
    require(
        0 <= combat["round_loss_base"] + combat["round_loss_disadvantage"] <= 0.1
        and type(combat["points_per_round"]) is int
        and combat["points_per_round"] > 0,
        "Invalid combat losses/points",
    )
    require(
        all(type(combat[k]) is int and combat[k] > 0 for k in ("opening_supply_rounds", "supply_target_rounds"))
        and type(combat["notify_rounds"]) is bool,
        "Invalid supply settings",
    )
    require(
        set(combat["supply_per_unit"]) == set(combat["roles"])
        and all(
            set(values) <= resources.keys() and all(rate >= 0 for rate in values.values())
            for values in combat["supply_per_unit"].values()
        )
        and set(combat["repair_cost_per_power"]) <= resources.keys(),
        "Invalid combat resource costs",
    )
    war = rules["country_war"]
    require(
        war["invitation_minutes"] > 0 and war["challenge_cooldown_minutes"] > 0,
        "Invalid war invitation/matching settings",
    )
    require(0 <= war["loot_army_value_share"] <= 1, "Invalid army-value loot cap")
    require(0 <= war["power_tolerance"] < 1 and 0 <= war["strength_advantage"] <= 0.5, "Invalid war matching or odds")
    require(
        0 <= war["loot_share"] <= 1 and 0 <= war["loss_share"] <= 1 and war["duration_hours"] > 0,
        "Invalid country war costs or duration",
    )
    require(
        0 <= rules["alliance"]["loser_retention"] <= 1 and rules["alliance"]["reward_multiplier"] > 0,
        "Invalid alliance war rewards",
    )
    require(
        rules["economy"]["food_per_percent_army"] > 0 and rules["economy"]["food_per_percent_civilian"] > 0,
        "Invalid food allocation rate",
    )
    require(
        type(rules["intelligence"]["spy_resource_count"]) is int
        and 1
        <= rules["intelligence"]["spy_resource_count"]
        <= sum(v.get("tradable", False) for v in resources.values()),
        "Invalid number of spy resources",
    )
    require(
        rules["expansion"]["scaling_land"] > 0 and rules["expansion"]["land_per_purchase"] > 0, "Invalid land scaling"
    )
    stage_levels = rules["stages"]["levels"]
    require(bool(stage_levels) and stage_levels[0]["requirements"] == {}, "Stages must start without conditions")
    previous = {}
    allowed_metrics = {"population", "money", "production", "military_power", "independent"}
    for stage in stage_levels:
        requirements = stage["requirements"]
        require(
            isinstance(stage["name"], str) and 1 <= len(stage["name"]) <= 64 and requirements.keys() <= allowed_metrics,
            "Invalid country stage",
        )
        require(
            all(
                (type(value) is bool and value) if key == "independent" else type(value) is int and value >= 0
                for key, value in requirements.items()
            ),
            "Invalid stage requirements",
        )
        require(
            all(key in requirements and requirements[key] >= value for key, value in previous.items()),
            "Stage requirements must increase monotonically",
        )
        previous = requirements
    modes = rules["space"]["modes"]
    require("standard" in modes, "A standard expedition mode is required")
    for key, mode in modes.items():
        require(
            key.isascii() and key.isidentifier() and len(key) <= 16 and len(mode["name"]) <= 64,
            "Invalid expedition mode",
        )
        require(
            0 <= rules["space"]["explosion_chance"] + mode["risk_addition"] <= 1 and mode["reward_multiplier"] > 0,
            "Invalid expedition risk/rewards",
        )
        require(mode["rare_loot"].keys() <= resources.keys(), "Unknown rare cargo")
        require(
            all(
                0 <= item["chance"] <= 1 and type(item["amount"]) is int and 0 < item["amount"] <= 2**63 - 1
                for item in mode["rare_loot"].values()
            ),
            "Invalid rare cargo",
        )
    crypto = rules["crypto"]
    require(0 < crypto["min_price"] <= crypto["start_price"] <= crypto["max_price"], "Invalid crypto price bounds")
    require(
        0 < crypto["max_step"] < crypto["spread"] < 1 and crypto["scale"] > 0 and crypto["cooldown_seconds"] > 0,
        "Invalid crypto safety limits",
    )
    require(
        len(rules["property_categories"]) == 7
        and len(rules["properties"]) == 70
        and len(rules["residence"]["levels"]) == 20,
        "Property/residence catalog incomplete",
    )
    for category in rules["property_categories"]:
        items = sorted((v for v in rules["properties"].values() if v["category"] == category), key=lambda v: v["tier"])
        require(
            len(items) == 10
            and [v["tier"] for v in items] == list(range(1, 11))
            and all(a["price"] < b["price"] for a, b in zip(items, items[1:], strict=False)),
            "Invalid property progression",
        )
    require(
        type(rules["case_opening"]["batch_samples"]) is int
        and type(rules["case_opening"]["individual_threshold"]) is int
        and 1 <= rules["case_opening"]["batch_samples"] <= rules["case_opening"]["individual_threshold"],
        "Invalid case sampling",
    )
    require(
        type(rules["crypto"]["history_size"]) is int and rules["crypto"]["history_size"] > 0,
        "Invalid crypto history size",
    )
    require(
        all(
            type(v["price"]) is int and v["price"] > 0 and 0 < v["resale_share"] < 1
            for v in rules["properties"].values()
        ),
        "Invalid property prices",
    )
    require(
        type(rules["industry"]["max_level"]) is int
        and rules["industry"]["max_level"] >= 1
        and type(rules["industry"]["upgrade_money"]) is int
        and rules["industry"]["upgrade_money"] >= 0
        and rules["industry"]["upgrade_cost"].keys() <= resources.keys()
        and all(type(amount) is int and amount >= 0 for amount in rules["industry"]["upgrade_cost"].values())
        and (rules["industry"]["upgrade_money"] > 0 or any(rules["industry"]["upgrade_cost"].values())),
        "Invalid fixed industry upgrade price",
    )
    require(
        rules["mining"]["energy_per_card"] > 0
        and type(rules["mining"]["cards_per_level"]) is int
        and rules["mining"]["cards_per_level"] > 0
        and rules["mining"]["cards_per_level"] * rules["mining"]["max_level"] <= 2**31 - 1
        and rules["mining"]["max_level"] >= 1,
        "Invalid mining limits",
    )
    require(
        0 <= rules["military_economy"]["production_bonus"] <= 0.2
        and 0 <= rules["military_economy"]["export_bonus"] <= 0.2
        and rules["military_economy"]["minimum_power"] > 0,
        "Invalid army economy bonuses",
    )
    require(rules["military_economy"]["contract_hours"] > 0, "Invalid contract duration")
    bonus = rules["military_economy"]["export_bonus"]
    require(
        market["system_sell_multiplier"] * (1 + bonus) <= market["system_buy_multiplier"]
        and market["unit_export_multiplier"] * (1 + bonus) <= market["unit_import_multiplier"],
        "Army export bonus must not allow NPC arbitrage",
    )
    for case_spec in rules["cases"].values():
        require(
            case_spec["price"] > 0 and sum(d["weight"] for d in case_spec["drops"]) > 0, "Invalid case weights/price"
        )
        for drop in case_spec["drops"]:
            require(
                drop.get("resources", {}).keys() <= rules["resources"].keys()
                and drop.get("units", {}).keys() <= rules["units"].keys(),
                "Unknown case loot",
            )
            require("property" not in drop or drop["property"] in rules["properties"], "Unknown property in case")
    casino = rules["casino"]
    require(casino["timeout_seconds"] > 0, "Invalid casino delivery timeout")
    require(
        all(0 <= rate < 1 and int(hours) > 0 for hours, rate in rules["banking"]["plans"].items()), "Invalid bank rates"
    )
    require(
        0 < rules["banking"]["minimum_deposit"] <= rules["banking"]["maximum_deposit"]
        and rules["banking"]["max_active"] > 0,
        "Invalid deposit limits",
    )
    require(
        rules["banking"]["max_level"] >= 1
        and rules["banking"]["deposit_limit_growth"] > 1
        and rules["banking"]["upgrade_cost_growth"] > 1
        and 0 <= rules["banking"]["early_withdraw_loss"] < 1,
        "Invalid bank progression",
    )
    games = casino["games"]
    require(
        games.keys() == {"dice", "darts", "slots"}
        and games["dice"]["emoji"] == "🎲"
        and games["darts"]["emoji"] == "🎯"
        and games["slots"]["emoji"] == "🎰"
        and games["dice"]["payout"] / 2 < 1
        and games["darts"]["payout"] / 6 < 1
        and (games["slots"]["jackpot"] + 3 * games["slots"]["triple"] + 36 * games["slots"]["pair"]) / 64 < 1,
        "Invalid casino dice or profitable average payout",
    )
    initial = rules["initial"]
    require(
        0 <= rules["country"].get("initial_civilian_food", 0) <= initial["resources"].get("food", 0),
        "Invalid starting civilian food reserve",
    )
    require(
        type(rules["ui"].get("max_concurrent_updates", 64)) is int
        and rules["ui"].get("max_concurrent_updates", 64) > 0,
        "Invalid update concurrency",
    )
    require(initial["resources"].keys() <= resources.keys(), "Unknown starting resource")
    require(initial["buildings"].keys() <= rules["buildings"].keys(), "Unknown starting building")
    used = sum(rules["buildings"][key]["land"] * value for key, value in initial["buildings"].items())
    require(used <= initial["land"], "Starting buildings exceed available land")


RULES = load_rules()


@dataclass(frozen=True)
class Settings:
    bot_token: str
    database_url: str
    poll_seconds: float = 5.0
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv(ROOT / ".env")
        return cls(
            bot_token=os.getenv("BOT_TOKEN", ""),
            database_url=os.getenv("DATABASE_URL", "postgresql+asyncpg://country:country@localhost:5432/country"),
            poll_seconds=float(os.getenv("WORKER_POLL_SECONDS", RULES["jobs"]["poll_seconds"])),
            log_level=os.getenv("LOG_LEVEL", "INFO"),
        )

"""Reject inconsistent business economics before any worker or bot starts."""


def validate_business(rules, require):
    b = rules["business"]
    require(0 <= b["equipment_resale_share"] < 1, "Invalid equipment resale fraction")
    require(
        type(b["license_stage"]) is int and 0 <= b["license_stage"] < len(rules["stages"]["levels"]),
        "Invalid business license stage",
    )
    for key in (
        "license_money",
        "license_land",
        "base_revenue",
        "base_workers",
        "training_money",
        "salary_per_worker",
        "salary_period_hours",
        "tax_period_hours",
        "warehouse_capacity",
        "warehouse_land",
        "pending_deliveries",
        "equipment_slots",
        "equipment_slots_per_level",
        "ranking_limit",
        "numeric_guard_exponent",
    ):
        require(type(b[key]) is int and b[key] > 0, "Invalid business setting: " + key)
    require(
        type(b["resignation_interval_hours"]) in (int, float) and b["resignation_interval_hours"] > 0,
        "Invalid business setting: resignation_interval_hours",
    )
    for key in (
        "revenue_growth",
        "upgrade_money_growth",
        "upgrade_resource_growth",
        "upgrade_land_growth",
        "worker_growth",
        "warehouse_capacity_growth",
        "warehouse_price_growth",
        "warehouse_land_growth",
        "equipment_price_growth",
        "equipment_upgrade_growth",
        "equipment_energy_growth",
    ):
        require(b[key] > 1, "Business growth must exceed one: " + key)
    require(
        b["upgrade_money_growth"] >= b["revenue_growth"] >= b["equipment_energy_growth"],
        "Business price growth cannot be below income or energy demand growth",
    )
    require(
        0 < b["tax_rate"] < 1
        and 0 < b["resignation_share"] < 1
        and 0 < b["unsupplied_revenue"] <= 1
        and 0 <= b["war_cash_loss_share"] <= 1
        and b["kits_per_worker_hour"] > 0,
        "Invalid business rates",
    )
    require(
        b["salary_options"]
        and all(type(x) is int and x > 0 for x in b["salary_options"])
        and max(b["salary_options"]) <= b["salary_advance_hours"] <= b["salary_extended_hours"],
        "Invalid business payroll horizons",
    )
    require(
        set(b["departments"]) == {"marketing", "finance", "hr", "security", "operations"},
        "Missing business departments",
    )
    require(
        all(
            0 <= s["effect"] <= 1 and s["money_share"] > 0 and type(s["required"]) is bool
            for s in b["departments"].values()
        ),
        "Invalid business department",
    )
    require(
        b["departments"]["hr"]["effect"] < 1 and b["departments"]["finance"]["effect"] < 1,
        "Business payroll and taxes cannot be free",
    )
    require(
        b["equipment"]
        and all(
            s["money"] > 0
            and s["income_share"] > 0
            and s["energy"] > 0
            and b["base_revenue"] * s["income_share"] * b["unsupplied_revenue"] > s["energy"] * b["energy_import_price"]
            for s in b["equipment"].values()
        ),
        "Business equipment must have positive operating margin",
    )
    require(
        b["energy_import_price"] >= rules["energy"]["price_per_kwh"]
        and b["energy_buffer_hours"] > 0
        and b["equipment_level_offset"] >= 0,
        "Invalid business energy configuration",
    )
    require(
        b["deliveries"]
        and all(
            s["price"] > 0
            and s.get("seconds", s.get("hours", -1)) >= 0
            and type(s["minimum"]) is int
            and s["minimum"] > 0
            for s in b["deliveries"].values()
        ),
        "Invalid business delivery methods",
    )
    for key in ("upgrade_cost", "warehouse_cost", "kit_craft_cost", "equipment_upgrade_cost"):
        require(
            b[key]
            and set(b[key]) <= rules["resources"].keys()
            and all(type(n) is int and n > 0 for n in b[key].values()),
            "Invalid business resource recipe: " + key,
        )

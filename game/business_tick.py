"""Set-based business accrual. Exact time boundaries, no per-player timers/loops."""

import json
from sqlalchemy import select
from game.core import aware
from game.models import Business, Country, utcnow
from game.ticks import execute_sql


async def settle_businesses(session, rules, at=None, country_id=None):
    at = aware(at or utcnow())
    # Owners always precede assets. Shared with market, recruitment and wars.
    owners = select(Country.id).join(Business, Business.country_id == Country.id).where(Business.last_settled_at < at)
    if country_id is not None:
        owners = owners.where(Country.id == country_id)
    await session.execute(owners.order_by(Country.id).with_for_update(key_share=True))
    cfg = rules["business"]
    parameters = {
        **{k: v for k, v in cfg.items() if isinstance(v, (int, float))},
        "at": at,
        "owner": country_id or 0,
        "equipment_catalog": json.dumps([{"kind": k, **v} for k, v in cfg["equipment"].items()]),
        "marketing": cfg["departments"]["marketing"]["effect"],
        "hr": cfg["departments"]["hr"]["effect"],
        "finance": cfg["departments"]["finance"]["effect"],
        "status_text": json.dumps(
            {
                "salary": f"💸 Бизнес остановлен: закончился зарплатный резерв. Через {cfg['resignation_grace_hours']} ч. начнутся увольнения. Откройте «Прочее → Бизнес → Зарплата».",
                "tax": "🧾 Бизнес остановлен: истёк срок оплаты налогов. Налоговый резерв сохранён; оплатите налоги в меню бизнеса.",
                "staff": "👥 Бизнес остановлен: не осталось работников. Нанять сотрудников можно в меню бизнеса.",
                "war": "🛠 Бизнес временно восстанавливается после проигранной войны.",
            },
            ensure_ascii=False,
        ),
    }
    result = await execute_sql(
        session,
        """
    WITH catalog AS (
      SELECT * FROM jsonb_to_recordset(CAST(:equipment_catalog AS jsonb))
      AS x(kind text, income_share numeric, energy numeric)
    ), machines AS (
      SELECT e.country_id,
        SUM(e.amount*x.income_share*(1+(e.production_level-1)*CAST(:equipment_production_bonus AS numeric))) AS bonus,
        SUM(CEIL(e.amount*x.energy*POWER(CAST(:equipment_energy_growth AS numeric),LEAST(eb.level-1,:numeric_guard_exponent))/(1+(e.efficiency_level-1)*CAST(:equipment_efficiency_bonus AS numeric)))) AS energy
      FROM business_equipment e JOIN catalog x ON x.kind=e.kind JOIN businesses eb ON eb.country_id=e.country_id
      WHERE :owner=0 OR e.country_id=:owner GROUP BY e.country_id
    ), initial AS (
      SELECT b.*,c.telegram_id,LEAST(b.workers,c.population)::bigint AS live_workers,
        CEIL(:base_workers*POWER(CAST(:worker_growth AS numeric),LEAST(b.level-1,:numeric_guard_exponent))) AS required,
        FLOOR(LEAST(9223372036854775807,:base_revenue*POWER(CAST(:revenue_growth AS numeric),LEAST(b.level-1,:numeric_guard_exponent))*(1+COALESCE(m.bonus,0))*(1+CASE WHEN b.departments::jsonb ? 'marketing' THEN CAST(:marketing AS numeric) ELSE 0 END))) AS full_revenue,
        COALESCE(m.energy,0) AS full_energy,
        CEIL(CAST(:salary_per_worker AS numeric)/:salary_period_hours*(1-CASE WHEN b.departments::jsonb ? 'hr' THEN CAST(:hr AS numeric) ELSE 0 END)) AS worker_wage,
        CAST(:tax_rate AS numeric)*(1-CASE WHEN b.departments::jsonb ? 'finance' THEN CAST(:finance AS numeric) ELSE 0 END) AS rate,
        EXTRACT(EPOCH FROM (:at-b.last_settled_at))/3600 AS elapsed
      FROM businesses b JOIN countries c ON c.id=b.country_id LEFT JOIN machines m ON m.country_id=b.country_id
      WHERE b.last_settled_at<:at AND (:owner=0 OR b.country_id=:owner)
    ), paid AS (
      SELECT i.*,worker_wage*live_workers AS wage,
        LEAST(1,live_workers/required) AS staffing,
        FLOOR(full_revenue*LEAST(live_workers,required)/required) AS hourly_revenue,
        CEIL(full_energy*LEAST(live_workers,required)/required) AS hourly_energy,
        CEIL(live_workers*CAST(:kits_per_worker_hour AS numeric)) AS hourly_kits,
        CASE WHEN live_workers>0 AND worker_wage>0 THEN LEAST(elapsed,salary_reserve/(worker_wage*live_workers)) ELSE 0 END AS paid_hours
      FROM initial i
    ), windows AS (
      SELECT p.*,
        GREATEST(last_settled_at,COALESCE(blocked_until,last_settled_at)) AS active_start,
        LEAST(:at,tax_due_at,last_settled_at+CAST(paid_hours AS double precision)*INTERVAL '1 hour') AS active_end,
        CASE WHEN live_workers>0 AND salary_reserve<=paid_hours*wage THEN COALESCE(salary_exhausted_at,last_settled_at+CAST(paid_hours AS double precision)*INTERVAL '1 hour') ELSE NULL END AS exhausted
      FROM paid p
    ), arrivals AS (
      SELECT s.id,s.country_id,GREATEST(w.last_settled_at,s.arrives_at) AS event_at,s.amount
      FROM business_shipments s JOIN windows w ON w.country_id=s.country_id
      WHERE s.delivered_at IS NULL AND s.arrives_at<=:at
    ), events AS (
      SELECT country_id,last_settled_at AS event_at,0::numeric AS arrived FROM windows
      UNION ALL SELECT country_id,:at,0::numeric FROM windows
      UNION ALL SELECT country_id,event_at,amount::numeric FROM arrivals
    ), times AS (
      SELECT country_id,event_at,SUM(arrived) AS arrived FROM events GROUP BY country_id,event_at
    ), segments AS (
      SELECT t.*,LEAD(event_at,1,:at) OVER(PARTITION BY country_id ORDER BY event_at) AS next_at FROM times t
    ), demands AS (
      SELECT s.*,GREATEST(0,EXTRACT(EPOCH FROM(LEAST(s.next_at,w.active_end)-GREATEST(s.event_at,w.active_start)))/3600)*w.hourly_kits AS demand
      FROM segments s JOIN windows w ON w.country_id=s.country_id
    ), running AS (
      SELECT d.*,w.kits+SUM(arrived-demand) OVER(PARTITION BY d.country_id ORDER BY event_at ROWS UNBOUNDED PRECEDING) AS balance
      FROM demands d JOIN windows w ON w.country_id=d.country_id
    ), supply AS (
      SELECT country_id,SUM(arrived) AS delivered,SUM(demand) AS demand,GREATEST(0,-MIN(balance)) AS missing
      FROM running GROUP BY country_id
    ), duration AS (
      SELECT w.*,s.delivered,s.demand,s.missing,
        GREATEST(0,EXTRACT(EPOCH FROM(active_end-active_start))/3600) AS hours,
        COALESCE(w.next_resign_at,w.exhausted+CAST(:resignation_grace_hours AS double precision)*INTERVAL '1 hour') AS resign_at
      FROM windows w JOIN supply s ON s.country_id=w.country_id
    ), output AS (
      SELECT d.*,
        hourly_revenue*hours-(hourly_revenue-FLOOR(hourly_revenue*CAST(:unsupplied_revenue AS numeric)))*CASE WHEN hourly_kits>0 THEN missing/hourly_kits ELSE 0 END AS revenue,
        hourly_energy*hours AS energy_used,
        CASE WHEN exhausted IS NOT NULL AND resign_at<=:at THEN FLOOR(EXTRACT(EPOCH FROM(:at-resign_at))/(3600*:resignation_interval_hours))+1 ELSE 0 END AS resign_steps
      FROM duration d
    ), accounted AS (
      SELECT o.*,GREATEST(0,energy_used-energy_stock)*:energy_import_price AS import_cost,
        (live_workers+CASE WHEN live_workers=workers THEN resignation_carry ELSE 0 END)*POWER(1-CAST(:resignation_share AS numeric),LEAST(resign_steps,1000000)) AS exact_workers,
        LEAST(salary_reserve,paid_hours*wage) AS salary_spent
      FROM output o
    ), taxed AS (
      SELECT a.*,FLOOR(exact_workers)::bigint AS final_workers,GREATEST(0,revenue-import_cost-hours*wage)*rate AS taxes,
        GREATEST(0,salary_reserve-salary_spent) AS final_salary
      FROM accounted a
    ), prepared AS (
      SELECT t.*,CASE WHEN blocked_until>:at THEN 'war' WHEN tax_due_at<=:at THEN 'tax' WHEN final_workers=0 THEN 'staff' WHEN final_salary<=0 THEN 'salary' ELSE 'running' END AS new_status
      FROM taxed t
    ), updated AS (
      UPDATE businesses b SET
        cash=LEAST(9223372036854775807,GREATEST(0,b.cash+p.revenue-p.import_cost-p.taxes)),
        tax_reserve=LEAST(9223372036854775807,b.tax_reserve+p.taxes),
        total_profit=GREATEST(-9223372036854775807,LEAST(9223372036854775807,b.total_profit+p.revenue-p.import_cost-p.taxes-p.salary_spent)),
        salary_reserve=p.final_salary,
        kits=LEAST(9223372036854775807,GREATEST(0,b.kits+p.delivered-p.demand+p.missing)),
        energy_stock=GREATEST(0,b.energy_stock-p.energy_used),
        workers=p.final_workers,
        revision=b.revision+CASE WHEN b.workers<>p.final_workers THEN 1 ELSE 0 END,
        resignation_carry=CASE WHEN p.final_salary>0 OR p.final_workers=0 THEN 0 ELSE p.exact_workers-p.final_workers END,
        salary_exhausted_at=CASE WHEN p.final_workers>0 THEN p.exhausted ELSE NULL END,
        next_resign_at=CASE WHEN p.exhausted IS NOT NULL AND p.final_workers>0 THEN p.resign_at+CAST(p.resign_steps*:resignation_interval_hours AS double precision)*INTERVAL '1 hour' ELSE NULL END,
        last_settled_at=:at,status=p.new_status
      FROM prepared p WHERE b.country_id=p.country_id
      RETURNING b.country_id,p.telegram_id,p.status AS old_status,p.new_status
    ), delivered AS (
      UPDATE business_shipments s SET delivered_at=:at FROM arrivals a,updated u WHERE s.id=a.id AND u.country_id=s.country_id RETURNING s.id,s.country_id,s.amount
    ), notices AS (
      SELECT u.*,CAST(:status_text AS jsonb)->>u.new_status AS message FROM updated u
      WHERE u.old_status='running' AND u.new_status<>'running'
    ), logged AS (
      INSERT INTO game_events(country_id,text,created_at) SELECT country_id,message,:at FROM notices RETURNING id
    ), notified AS (
      INSERT INTO notifications(telegram_id,text,payload,buttons,created_at,next_attempt,attempts)
      SELECT telegram_id,message,'{}'::json,'[]'::json,:at,:at,0 FROM notices RETURNING id
    ), delivery_messages AS (
      SELECT d.country_id,c.telegram_id,'📦 В бизнес доставлено комплектов: '||SUM(d.amount)::text||'. Заказ перемещён на склад бизнеса.' AS message
      FROM delivered d JOIN countries c ON c.id=d.country_id GROUP BY d.country_id,c.telegram_id
    ), delivery_logged AS (
      INSERT INTO game_events(country_id,text,created_at) SELECT country_id,message,:at FROM delivery_messages RETURNING id
    ), delivery_notified AS (
      INSERT INTO notifications(telegram_id,text,payload,buttons,created_at,next_attempt,attempts)
      SELECT telegram_id,message,'{}'::json,'[]'::json,:at,:at,0 FROM delivery_messages RETURNING id
    )
    SELECT count(*) FROM updated
    """,
        parameters,
    )
    return result.scalar_one()


async def business_tick(session, rules, at):
    return await settle_businesses(session, rules, at)

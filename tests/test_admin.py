"""Web authentication, all current models, typed search and conflict-safe edits."""

from datetime import datetime
from decimal import Decimal
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from wtforms import BooleanField
from game.admin import AdminSettings, create_app
from game.admin_filters import ValueFilter
from game.models import Base, Country, Inventory, SmallBusiness, utcnow, MOSCOW


def settings():
    return AdminSettings("sqlite+aiosqlite:///:memory:", "operator", "test-password", "test-secret-" + "a" * 48)


def view_for(admin, model):
    return next(v for v in admin._views if v.model is model)


async def form_data(view, session, pk):
    obj = await session.scalar(view._stmt_by_identifier(pk))
    form_class = await view.scaffold_form()
    form = form_class(data=await view.get_form_data_for_edit(obj))
    data = {}
    for field in form:
        if isinstance(field, BooleanField):
            if field.data:
                data[field.name] = "y"
        else:
            data[field.name] = field._value()
    return data


@pytest_asyncio.fixture
async def admin_client(ui_db):
    app = create_app(settings(), ui_db.engine)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (
            await client.post("/admin/login", data={"username": "operator", "password": "test-password"})
        ).status_code == 302
        yield client, app.state.admin, ui_db


async def test_all_models_visible_and_creating_deleting_disabled(admin_client):
    client, admin, db = admin_client
    assert {v.model for v in admin._views} == {m.class_ for m in Base.registry.mappers}
    for view in admin._views:
        assert (await client.get(f"/admin/{view.identity}/list")).status_code == 200
        assert (await client.post(f"/admin/{view.identity}/create", data={})).status_code == 403
    assert (await client.delete("/admin/country/delete?pks=1")).status_code == 403
    assert (await client.post("/admin/country/import", data={})).status_code == 403


async def test_authentication_required_and_wrong_password_denied(ui_db):
    app = create_app(settings(), ui_db.engine)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/admin/country/list")).status_code == 302
        response = await client.post("/admin/login", data={"username": "operator", "password": "wrong"})
        assert response.status_code == 400
        assert (await client.get("/admin/country/list")).status_code == 302


async def test_edit_preserves_parallel_income_and_updates_country_search_name(admin_client):
    client, admin, db = admin_client
    view = view_for(admin, Country)
    async with db.sessions() as s:
        data = await form_data(view, s, "1")
        initial = (await s.get(Country, 1)).money
    data["name"] = "NewAuroria"
    async with db.sessions() as s, s.begin():
        (await s.get(Country, 1)).money += 777
    response = await client.post("/admin/country/edit/1", data=data)
    assert response.status_code == 302, response.text
    async with db.sessions() as s:
        c = await s.get(Country, 1)
        assert c.money == initial + 777 and c.name_key == "newauroria"
    # Unchanged timestamps/nullable fields are not replaced by form defaults.
    async with db.sessions() as s:
        data = await form_data(view, s, "1")
    data["money"] = "0"
    assert (await client.post("/admin/country/edit/1", data=data)).status_code == 302
    async with db.sessions() as s:
        assert (await s.get(Country, 1)).money == 0


async def test_same_field_conflict_and_forged_token_rejected(admin_client):
    client, admin, db = admin_client
    view = view_for(admin, Country)
    async with db.sessions() as s:
        data = await form_data(view, s, "1")
    data["money"] = "100000"
    async with db.sessions() as s, s.begin():
        (await s.get(Country, 1)).money += 100
    response = await client.post("/admin/country/edit/1", data=data)
    assert response.status_code == 400 and "параллельно" in response.text
    data["edit_token"] = "forged"
    assert (await client.post("/admin/country/edit/1", data=data)).status_code == 400
    async with db.sessions() as s:
        data = await form_data(view, s, "1")
    data["money"] = "-1"
    assert (await client.post("/admin/country/edit/1", data=data)).status_code == 400


async def test_related_country_and_russian_resource_search(admin_client):
    client, admin, db = admin_client
    view = view_for(admin, Inventory)
    async with db.sessions() as s:
        matches = list(await s.scalars(view.search_query(select(Inventory), "Auroria доски")))
        assert len(matches) == 1 and matches[0].resource == "wood" and matches[0].country_id == 1
        assert len(list(await s.scalars(view.search_query(select(Inventory), "%")))) == 0


async def test_typed_postgres_date_and_numeric_filters(world):
    async with world.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.money = 123456789012345678
        c.created_at = datetime(2026, 11, 15, 23, 59, tzinfo=MOSCOW)
        q = await ValueFilter(Country.money).get_filtered_query(
            select(Country), "range", "123456789012345678..123456789012345678", Country
        )
        assert [x.id for x in await s.scalars(q)] == [1]
        q = await ValueFilter(Country.created_at).get_filtered_query(select(Country), "equals", "15.11.2026", Country)
        assert 1 in [x.id for x in await s.scalars(q)]
        q = await ValueFilter(Country.money).get_filtered_query(select(Country), "equals", "garbage", Country)
        assert not list(await s.scalars(q))


async def test_new_small_business_has_editable_existing_record(admin_client):
    client, admin, db = admin_client
    async with db.sessions() as s, s.begin():
        s.add(SmallBusiness(country_id=1, level=1, cash=Decimal(0), last_settled_at=utcnow(), created_at=utcnow()))
    view = view_for(admin, SmallBusiness)
    async with db.sessions() as s:
        data = await form_data(view, s, "1")
    assert "country_id" not in data
    data["level"] = "2"
    assert (await client.post(f"/admin/{view.identity}/edit/1", data=data)).status_code == 302
    async with db.sessions() as s:
        assert (await s.get(SmallBusiness, 1)).level == 2
    async with db.sessions() as s:
        data = await form_data(view, s, "1")
    data["level"] = "100"
    assert (await client.post(f"/admin/{view.identity}/edit/1", data=data)).status_code == 400


def test_empty_admin_credentials_rejected():
    with pytest.raises(RuntimeError):
        AdminSettings("sqlite+aiosqlite://", "admin", "", "x" * 48).validate()

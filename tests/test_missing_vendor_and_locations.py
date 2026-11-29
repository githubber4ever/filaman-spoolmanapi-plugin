from unittest.mock import patch

import pydantic_settings
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_settings_init = pydantic_settings.BaseSettings.__init__


def _without_local_env(self, *args, **kwargs):
    kwargs["_env_file"] = None
    return _settings_init(self, *args, **kwargs)


with patch.object(pydantic_settings.BaseSettings, "__init__", _without_local_env):
    from app.models.base import Base
    from app.models.filament import Filament, Manufacturer
    from app.models.location import Location

    from spoolmanapi import schemas
    from spoolmanapi.service import SpoolmanService


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def events(monkeypatch):
    recorded = []

    async def fake_emit(self, resource, resource_id, event_type, payload):
        recorded.append((resource, resource_id, event_type))

    monkeypatch.setattr(SpoolmanService, "_emit_event", fake_emit)
    return recorded


async def _names(db):
    return list((await db.execute(select(Manufacturer.name).order_by(Manufacturer.id))).scalars())


def _vendor_events(events):
    return [e for e in events if e[0] == "vendor"]


# ---- locations ----

async def _locations(db, *names):
    for name in names:
        db.add(Location(name=name))
    await db.commit()


@pytest.mark.asyncio
async def test_resolve_prefers_exact_case_among_duplicates(db):
    await _locations(db, "shelf", "Shelf", "SHELF")
    assert await SpoolmanService(db)._resolve_location("Shelf") == 2
    assert await SpoolmanService(db)._resolve_location("SHELF") == 3


@pytest.mark.asyncio
async def test_resolve_lowest_id_without_exact_match(db):
    await _locations(db, "Shelf", "SHELF")
    assert await SpoolmanService(db)._resolve_location("shelf") == 1


@pytest.mark.asyncio
async def test_resolve_exact_duplicates_use_lowest_id(db):
    await _locations(db, "Shelf", "Shelf")
    assert await SpoolmanService(db)._resolve_location("Shelf") == 1


@pytest.mark.asyncio
async def test_resolve_single_match_case_insensitive_and_creates(db):
    await _locations(db, "Shelf")
    assert await SpoolmanService(db)._resolve_location("sHELF") == 1
    new_id = await SpoolmanService(db)._resolve_location("Other")
    assert new_id == 2


@pytest.mark.asyncio
async def test_rename_duplicates_renames_only_one(db):
    await _locations(db, "shelf", "Shelf", "SHELF")
    assert await SpoolmanService(db).rename_location("Shelf", "Renamed") == "Renamed"
    names = (await db.execute(select(Location.name).order_by(Location.id))).scalars().all()
    assert names == ["shelf", "Renamed", "SHELF"]


@pytest.mark.asyncio
async def test_rename_duplicates_lowest_id_without_exact(db):
    await _locations(db, "Shelf", "SHELF")
    assert await SpoolmanService(db).rename_location("shelf", "X") == "X"
    names = (await db.execute(select(Location.name).order_by(Location.id))).scalars().all()
    assert names == ["X", "SHELF"]


@pytest.mark.asyncio
async def test_rename_single_case_insensitive_and_missing(db):
    await _locations(db, "Shelf")
    assert await SpoolmanService(db).rename_location("SHELF", "New") == "New"
    assert await SpoolmanService(db).rename_location("nope", "x") is None


# ---- vendor-less filaments ----

@pytest.mark.asyncio
async def test_create_without_vendor_creates_unknown_once(db, events):
    svc = SpoolmanService(db)
    first = await svc.create_filament(schemas.FilamentParameters(name="A"))
    second = await svc.create_filament(schemas.FilamentParameters(name="B"))
    assert await _names(db) == ["Unknown"]
    assert first.vendor.name == "Unknown" and second.vendor.id == first.vendor.id
    assert _vendor_events(events) == [("vendor", first.vendor.id, schemas.EventType.added)]


@pytest.mark.asyncio
async def test_create_reuses_existing_lowercase_unknown(db, events):
    db.add(Manufacturer(name="unknown"))
    await db.commit()
    result = await SpoolmanService(db).create_filament(schemas.FilamentParameters(name="A"))
    assert await _names(db) == ["unknown"]
    assert result.vendor.id == 1
    assert _vendor_events(events) == []


@pytest.mark.asyncio
async def test_create_with_vendor_unchanged(db, events):
    db.add(Manufacturer(name="Prusa"))
    await db.commit()
    result = await SpoolmanService(db).create_filament(schemas.FilamentParameters(name="A", vendor_id=1))
    assert result.vendor.name == "Prusa"
    assert await _names(db) == ["Prusa"]
    assert _vendor_events(events) == []


@pytest.mark.asyncio
async def test_update_vendor_null_uses_placeholder(db, events):
    db.add(Manufacturer(name="Prusa"))
    await db.commit()
    svc = SpoolmanService(db)
    created = await svc.create_filament(schemas.FilamentParameters(name="A", vendor_id=1))
    updated = await svc.update_filament(
        created.id, schemas.FilamentUpdateParameters.model_validate({"vendor_id": None})
    )
    assert updated.vendor.name == "Unknown"
    assert await _names(db) == ["Prusa", "Unknown"]
    assert len(_vendor_events(events)) == 1
    again = await svc.update_filament(
        created.id, schemas.FilamentUpdateParameters.model_validate({"vendor_id": None})
    )
    assert again.vendor.id == updated.vendor.id
    assert len(_vendor_events(events)) == 1


@pytest.mark.asyncio
async def test_update_without_vendor_id_keeps_manufacturer(db, events):
    db.add(Manufacturer(name="Prusa"))
    await db.commit()
    svc = SpoolmanService(db)
    created = await svc.create_filament(schemas.FilamentParameters(name="A", vendor_id=1))
    updated = await svc.update_filament(
        created.id, schemas.FilamentUpdateParameters.model_validate({"comment": "hi"})
    )
    assert updated.vendor.name == "Prusa"
    assert await _names(db) == ["Prusa"]
    assert _vendor_events(events) == []

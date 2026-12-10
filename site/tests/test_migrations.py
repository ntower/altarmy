"""The Alembic migrations build exactly `schema.metadata`, can be undone, and keep existing data."""

from datetime import UTC, date, datetime, timedelta

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, MetaData, func, inspect, select
from sqlalchemy.exc import IntegrityError

from altarmy_site import db, schema

from .conftest import ME


def test_migrations_match_the_schema(database: db.Database) -> None:
    with database.engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": True})
        assert compare_metadata(ctx, schema.metadata) == []


def test_downgrade_to_base_and_back(database: db.Database) -> None:
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "base")
        assert set(inspect(conn).get_table_names()) <= {"alembic_version"}
        db.upgrade(conn)
        db.register_versions(conn)
        assert set(schema.metadata.tables) <= set(inspect(conn).get_table_names())


def _seed_0001(conn: Connection) -> None:
    """Local state as revision 0001 stored it: key-value settings, and no owners."""
    old = MetaData()
    old.reflect(conn)
    t = old.tables
    settings = {
        "selected_realm": "Dreamscythe",
        "selected_faction": "Horde",
        "data_version": "7",
        "altarmy_path": "C:\\WoW\\AltArmy_TBC.lua",
        "altarmy_mtime": "1790278648646352200",
        "altarmy_synced": "2026-09-24 20:53:15",
        "auctionator_path": "C:\\WoW\\Auctionator.lua",
        "auctionator_mtime": "1790278648000000000",
        "auctionator_synced": "2026-09-24 20:53:16",
        "auctionator_realm": "Dreamscythe Horde",
        "auctionator_for": "Dreamscythe\tHorde",
        "some_retired_key": "ignored",
    }
    conn.execute(
        t["settings"].insert(), [{"game_version": "tbc", "key": k, "value": v} for k, v in settings.items()]
    )
    conn.execute(
        t["settings"].insert(), [{"game_version": "forever", "key": "selected_realm", "value": "PvE"}]
    )
    for char_id, name in ((5, "Tailor"), (9, "Enchanter")):
        conn.execute(
            t["characters"]
            .insert()
            .values(
                id=char_id,
                game_version="tbc",
                realm="Dreamscythe",
                name=name,
                faction="Horde",
                class_file="MAGE",
                level=70,
            )
        )
        conn.execute(
            t["character_professions"]
            .insert()
            .values(character_id=char_id, skill_name="Tailoring", rank=375, max_rank=375)
        )
        conn.execute(
            t["character_recipes"].insert(),
            [{"character_id": char_id, "skill_name": "Tailoring", "spell_id": s} for s in (100, 200)],
        )
    added = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    conn.execute(t["ah_blocked"].insert().values(game_version="tbc", item_id=42, added_at=added))
    ah: int = conn.execute(
        t["auction_houses"]
        .insert()
        .values(game_version="tbc", realm="Dreamscythe", faction="Horde")
        .returning(t["auction_houses"].c.id)
    ).scalar_one()
    conn.execute(
        t["price_snapshots"]
        .insert()
        .values(
            auction_house_id=ah,
            source="auctionator",
            scanned_at=added,
            received_at=added,
            item_count=1,
            status="accepted",
        )
    )


def test_0002_moves_local_state_to_the_local_user(database: db.Database) -> None:
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0001")
        _seed_0001(conn)
        db.upgrade(conn)

        users = conn.execute(select(schema.users.c.uid, schema.users.c.tier)).all()
        assert [tuple(u) for u in users] == [("local", "linked")]

        s = schema.user_settings
        rows = conn.execute(select(s).order_by(s.c.game_version)).mappings().all()
        assert [dict(r) for r in rows] == [
            {
                "user_uid": "local",
                "game_version": "forever",
                "selected_realm": "PvE",
                "selected_faction": None,
                "data_version": 0,
                "time_city": None,
                "time_config": None,
            },
            {
                "user_uid": "local",
                "game_version": "tbc",
                "selected_realm": "Dreamscythe",
                "selected_faction": "Horde",
                "data_version": 7,
                "time_city": None,
                "time_config": None,
            },
        ]

        ls = schema.local_sync
        sync = conn.execute(select(ls)).mappings().one()
        assert (sync["user_uid"], sync["game_version"]) == ("local", "tbc")
        assert sync["altarmy_path"] == "C:\\WoW\\AltArmy_TBC.lua"
        assert sync["altarmy_mtime"] == 1790278648646352200
        assert db.timestamp_text(sync["altarmy_synced"]) == "2026-09-24 20:53:15"
        assert sync["auctionator_mtime"] == 1790278648000000000
        assert db.timestamp_text(sync["auctionator_synced"]) == "2026-09-24 20:53:16"
        assert sync["auctionator_realm"] == "Dreamscythe Horde"
        assert sync["auctionator_for"] == "Dreamscythe\tHorde"

        c = schema.characters
        chars = conn.execute(select(c.c.id, c.c.user_uid, c.c.name).order_by(c.c.id)).all()
        assert [tuple(r) for r in chars] == [(5, "local", "Tailor"), (9, "local", "Enchanter")]
        cp, cr = schema.character_professions, schema.character_recipes
        profs = conn.execute(select(cp.c.character_id, cp.c.rank).order_by(cp.c.character_id)).all()
        assert [tuple(r) for r in profs] == [(5, 375), (9, 375)]
        known = conn.execute(
            select(cr.c.character_id, cr.c.spell_id).order_by(cr.c.character_id, cr.c.spell_id)
        )
        assert [tuple(r) for r in known] == [(5, 100), (5, 200), (9, 100), (9, 200)]

        b = schema.ah_blocked
        blocked = conn.execute(select(b.c.user_uid, b.c.game_version, b.c.item_id)).all()
        assert [tuple(r) for r in blocked] == [("local", "tbc", 42)]
        assert conn.execute(select(schema.price_snapshots.c.item_count)).scalar_one() == 1
        assert "settings" not in inspect(conn).get_table_names()


def test_0002_downgrade_restores_the_local_users_settings(database: db.Database) -> None:
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0001")
        _seed_0001(conn)
        db.upgrade(conn)
        command.downgrade(db.alembic_config(conn), "0001")
        old = MetaData()
        old.reflect(conn)
        t = old.tables["settings"]
        tbc: dict[str, str] = dict(
            conn.execute(select(t.c.key, t.c.value).where(t.c.game_version == "tbc")).all()
        )
        assert tbc["selected_realm"] == "Dreamscythe"
        assert tbc["data_version"] == "7"
        assert tbc["altarmy_mtime"] == "1790278648646352200"
        assert tbc["auctionator_synced"] == "2026-09-24 20:53:16"
        assert tbc["auctionator_for"] == "Dreamscythe\tHorde"
        chars = old.tables["character_recipes"]
        assert len(conn.execute(select(chars)).all()) == 4
        db.upgrade(conn)


def test_0005_keeps_uploads_and_allows_paste(database: db.Database) -> None:
    u = schema.uploads
    row = {
        "user_uid": ME,
        "game_version": "tbc",
        "kind": "altarmy",
        "via": "watcher",
        "size": 10,
        "received_at": datetime(2026, 9, 25, tzinfo=UTC),
        "outcome": "accepted",
        "detail": "4 characters",
    }
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0004")
        conn.execute(u.insert().values(**row))
        db.upgrade(conn)
        conn.execute(u.insert().values(**{**row, "via": "paste"}))
        assert conn.execute(select(u.c.via).order_by(u.c.id)).scalars().all() == ["watcher", "paste"]
        assert inspect(conn).get_indexes("uploads")[0]["name"] == "ix_uploads_user_uid_received_at"


def test_0009_allows_ahledger_and_drops_forevers_shared_houses(database: db.Database) -> None:
    t, snap, obs, pc = (
        schema.auction_houses,
        schema.price_snapshots,
        schema.price_observations,
        schema.price_current,
    )
    when = datetime(2026, 9, 25, tzinfo=UTC)
    with database.engine.begin() as conn:
        fixed: set[int] = set(
            conn.execute(select(t.c.id)).scalars()
        )  # the fixed realms' houses (register_versions)
        command.downgrade(db.alembic_config(conn), "0008")
        houses: dict[tuple[str, str], int] = {}
        for version, realm, faction in (
            ("forever", "Classic PvE", ""),  # shared: dropped
            ("forever", "", ""),  # the unnamed one: kept
            ("tbc", "Dreamscythe", "Horde"),  # kept
        ):
            houses[(version, realm)] = conn.execute(
                t.insert().values(game_version=version, realm=realm, faction=faction).returning(t.c.id)
            ).scalar_one()
        for ah in houses.values():
            snapshot: int = conn.execute(
                snap.insert()
                .values(
                    auction_house_id=ah,
                    source="auctionator",
                    scanned_at=when,
                    received_at=when,
                    item_count=1,
                    status="accepted",
                )
                .returning(snap.c.id)
            ).scalar_one()
            conn.execute(obs.insert().values(snapshot_id=snapshot, item_id=1, min_buyout=5))
            conn.execute(
                pc.insert().values(
                    auction_house_id=ah, item_id=1, price=5, seen_at=when, snapshot_id=snapshot
                )
            )
        conn.execute(
            schema.realm_aliases.insert().values(
                auction_house_id=houses[("forever", "Classic PvE")],
                kind="auctionator",
                value="ClassicPvE",
            )
        )
        conn.execute(
            schema.user_settings.insert().values(
                user_uid=ME, game_version="forever", selected_realm="Classic PvE", selected_faction=""
            )
        )
        command.upgrade(db.alembic_config(conn), "0009")  # 0014 deletes Forever's Auctionator prices
        kept = {houses[("forever", "")], houses[("tbc", "Dreamscythe")]}
        assert set(conn.execute(select(t.c.id)).scalars()) == kept | fixed
        assert set(conn.execute(select(pc.c.auction_house_id)).scalars()) == kept
        assert conn.execute(select(func.count()).select_from(obs)).scalar_one() == 2
        assert conn.execute(select(schema.realm_aliases.c.value)).all() == []
        assert conn.execute(select(schema.user_settings.c.selected_realm)).scalar_one() is None
        conn.execute(
            snap.insert().values(
                auction_house_id=houses[("tbc", "Dreamscythe")],
                source="ahledger",
                scanned_at=when,
                received_at=when,
                item_count=0,
                status="accepted",
            )
        )
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(
                snap.insert().values(
                    auction_house_id=houses[("tbc", "Dreamscythe")],
                    source="nonsense",
                    scanned_at=when,
                    received_at=when,
                    item_count=0,
                    status="accepted",
                )
            )
        db.upgrade(conn)  # back to head: Postgres keeps the schema for the next test


def test_0010_records_job_runs(database: db.Database) -> None:
    t = schema.job_runs
    when = datetime(2026, 9, 27, tzinfo=UTC)
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0009")
        assert "job_runs" not in inspect(conn).get_table_names()
        db.upgrade(conn)
        conn.execute(t.insert().values(job="merge", started_at=when))
        assert conn.execute(select(t.c.job, t.c.summary, t.c.ok)).one() == ("merge", "", None)
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(t.insert().values(job="nonsense", started_at=when))


def test_0011_item_tooltip_columns_default_empty(database: db.Database) -> None:
    t = schema.items
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0010")
        assert "armor" not in {c["name"] for c in inspect(conn).get_columns("items")}
        old = MetaData()
        old.reflect(conn, only=["items"])
        required = {c.name: 0 for c in old.tables["items"].columns if not c.nullable}
        values = {**required, "game_version": "forever", "id": 1, "name": "Linen Cloth"}
        conn.execute(old.tables["items"].insert().values(**values))
        db.upgrade(conn)
        row = conn.execute(select(t.c.armor, t.c.dmg_min, t.c.dmg_max, t.c.dps, t.c.stats, t.c.effects)).one()
        assert tuple(row) == (0, 0, 0, 0.0, "[]", "[]")


def test_0013_feed_price_columns_start_empty_and_feed_tables_restart(database: db.Database) -> None:
    """The new price columns read NULL for existing rows (no cap, quantity unknown), and
    every market's last table is forgotten so the next poll records every row with them."""
    when = datetime(2026, 9, 29, tzinfo=UTC)
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0012")
        assert "sell_cap" not in {c["name"] for c in inspect(conn).get_columns("price_current")}
        old = MetaData()
        old.reflect(conn, only=["auction_houses", "price_snapshots", "price_observations", "price_current"])
        old.reflect(conn, only=["feed_tables"])
        t = old.tables
        ah: int = conn.execute(
            t["auction_houses"]
            .insert()
            .values(game_version="forever", realm="Classic PvE", faction="Horde")
            .returning(t["auction_houses"].c.id)
        ).scalar_one()
        snapshot: int = conn.execute(
            t["price_snapshots"]
            .insert()
            .values(
                auction_house_id=ah,
                source="ahledger",
                scanned_at=when,
                received_at=when,
                item_count=1,
                status="accepted",
            )
            .returning(t["price_snapshots"].c.id)
        ).scalar_one()
        conn.execute(t["price_observations"].insert().values(snapshot_id=snapshot, item_id=1, min_buyout=5))
        conn.execute(
            t["price_current"]
            .insert()
            .values(auction_house_id=ah, item_id=1, price=5, seen_at=when, snapshot_id=snapshot)
        )
        conn.execute(
            t["feed_tables"]
            .insert()
            .values(
                source="ahledger",
                market="forever.normal.horde.us",
                auction_house_id=ah,
                scanned_at=when,
                stamped_at=when,
                fetched_at=when,
                body="AHL1|forever/normal/horde/us|1|1\n1:5:5:3",
            )
        )
        command.upgrade(db.alembic_config(conn), "0013")  # 0014 deletes Forever's AHledger prices
        pc, obs = schema.price_current, schema.price_observations
        assert tuple(conn.execute(select(pc.c.price, pc.c.sell_cap, pc.c.quantity)).one()) == (5, None, None)
        assert conn.execute(select(obs.c.sell_cap)).scalar_one() is None
        assert conn.execute(select(func.count()).select_from(schema.feed_tables)).scalar_one() == 0
        db.upgrade(conn)  # back to head: Postgres keeps the schema for the next test


def test_0014_adds_the_order_book_and_drops_forevers_third_party_prices(database: db.Database) -> None:
    """Forever keeps only hand-set prices; TBC keeps everything; 'altarmy' snapshots are allowed."""
    when = datetime(2026, 9, 29, tzinfo=UTC)
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0013")
        assert "ladder" not in {c["name"] for c in inspect(conn).get_columns("price_current")}
        assert "price_sales_daily" not in inspect(conn).get_table_names()
        old = MetaData()
        old.reflect(conn)
        t = old.tables
        houses: dict[str, int] = {}
        for version, realm in (("forever", "Classic PvE"), ("tbc", "Dreamscythe")):
            houses[version] = conn.execute(
                t["auction_houses"]
                .insert()
                .values(game_version=version, realm=realm, faction="Horde", price_version=3)
                .returning(t["auction_houses"].c.id)
            ).scalar_one()
        sources = (("forever", "ahledger"), ("forever", "auctionator"), ("forever", "manual"))
        for item, (version, source) in enumerate((*sources, ("tbc", "auctionator")), start=1):
            snapshot: int = conn.execute(
                t["price_snapshots"]
                .insert()
                .values(
                    auction_house_id=houses[version],
                    source=source,
                    scanned_at=when,
                    received_at=when,
                    item_count=1,
                    status="accepted",
                )
                .returning(t["price_snapshots"].c.id)
            ).scalar_one()
            conn.execute(
                t["price_observations"].insert().values(snapshot_id=snapshot, item_id=item, min_buyout=5)
            )
            conn.execute(
                t["price_current"]
                .insert()
                .values(
                    auction_house_id=houses[version],
                    item_id=item,
                    price=5,
                    seen_at=when,
                    snapshot_id=snapshot,
                    median_7d=4,
                    scans_7d=3,
                    sell_cap=4,
                )
            )
            conn.execute(
                t["price_daily"]
                .insert()
                .values(auction_house_id=houses[version], item_id=item, day=when.date(), low=5, high=5)
            )
        conn.execute(
            t["feed_tables"]
            .insert()
            .values(
                source="ahledger",
                market="forever.normal.horde.us",
                auction_house_id=houses["forever"],
                scanned_at=when,
                stamped_at=when,
                fetched_at=when,
                body="AHL1|forever/normal/horde/us|1|1\n1:5:5:3",
            )
        )
        db.upgrade(conn)
        pc, snap, ah = schema.price_current, schema.price_snapshots, schema.auction_houses
        rows = conn.execute(
            select(
                pc.c.item_id, pc.c.price, pc.c.median_7d, pc.c.sell_cap, pc.c.ladder, pc.c.listed
            ).order_by(pc.c.item_id)
        ).all()
        assert [tuple(r) for r in rows] == [(3, 5, None, None, None, None), (4, 5, 4, 4, None, None)]
        assert sorted(conn.execute(select(snap.c.source)).scalars()) == ["auctionator", "manual"]
        assert sorted(conn.execute(select(schema.price_observations.c.item_id)).scalars()) == [3, 4]
        assert list(conn.execute(select(schema.price_daily.c.item_id)).scalars()) == [4]
        assert conn.execute(select(func.count()).select_from(schema.feed_tables)).scalar_one() == 0
        versions = {
            r.game_version: r.price_version
            for r in conn.execute(select(ah).where(ah.c.id.in_(houses.values())))
        }
        assert versions == {"forever": 4, "tbc": 3}
        conn.execute(
            snap.insert().values(
                auction_house_id=houses["forever"],
                source="altarmy",
                scanned_at=when,
                received_at=when,
                item_count=0,
                status="accepted",
            )
        )
        conn.execute(
            schema.price_sales_daily.insert().values(
                auction_house_id=houses["forever"],
                item_id=1,
                day=when.date(),
                units=2,
                copper=10,
                cancelled=0,
            )
        )
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(
                snap.insert().values(
                    auction_house_id=houses["forever"],
                    source="nonsense",
                    scanned_at=when,
                    received_at=when,
                    item_count=0,
                    status="accepted",
                )
            )


def test_0023_counts_the_scan_pairs_sales_were_seen_in(database: db.Database) -> None:
    """Existing sales rows count no pair (they were seen in some, unknown); no item has a 7-day count yet."""
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0022")
        assert "pairs" not in {c["name"] for c in inspect(conn).get_columns("price_sales_daily")}
        assert "sold_pairs_7d" not in {c["name"] for c in inspect(conn).get_columns("price_current")}
        old = MetaData()
        old.reflect(conn, only=["auction_houses", "price_sales_daily"])
        t = old.tables
        ah: int = conn.execute(
            t["auction_houses"]
            .insert()
            .values(game_version="forever", realm="Classic PvE", faction="Horde")
            .returning(t["auction_houses"].c.id)
        ).scalar_one()
        day = datetime(2026, 10, 1, tzinfo=UTC).date()
        conn.execute(
            t["price_sales_daily"]
            .insert()
            .values(auction_house_id=ah, item_id=1, day=day, units=5, copper=500, cancelled=0)
        )
        db.upgrade(conn)
        assert conn.execute(select(schema.price_sales_daily.c.pairs)).scalar_one() == 0


def test_0025_recipes_give_a_point_and_have_no_cooldown_until_reloaded(database: db.Database) -> None:
    t = schema.recipes
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0024")
        assert "num_skill_ups" not in {c["name"] for c in inspect(conn).get_columns("recipes")}
        old = MetaData()
        old.reflect(conn, only=["recipes"])
        required = {c.name: 0 for c in old.tables["recipes"].columns if not c.nullable}
        values = {**required, "game_version": "forever", "id": 1, "name": "Linen Bandage", "skill_name": ""}
        conn.execute(old.tables["recipes"].insert().values(**values))
        db.upgrade(conn)
        assert tuple(conn.execute(select(t.c.num_skill_ups, t.c.cooldown_ms)).one()) == (1, 0)


def test_0034_deletes_the_betas_realms_houses_prices_and_characters(database: db.Database) -> None:
    """Forever's beta realms go with every price and character on them; other realms and TBC stay."""
    ah, snap, pc, chars = (
        schema.auction_houses,
        schema.price_snapshots,
        schema.price_current,
        schema.characters,
    )
    when = datetime(2026, 11, 20, tzinfo=UTC)
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0033")
        houses: dict[tuple[str, str], int] = {
            key: conn.execute(
                ah.insert().values(game_version=key[0], realm=key[1], faction="Horde").returning(ah.c.id)
            ).scalar_one()
            for key in (
                ("forever", "Classic Beta PvE"),
                ("forever", "Classic PvE"),
                ("tbc", "Classic Beta PvE"),
            )
        }
        for house in houses.values():
            snapshot: int = conn.execute(
                snap.insert()
                .values(
                    auction_house_id=house,
                    source="altarmy" if house != houses[("tbc", "Classic Beta PvE")] else "auctionator",
                    scanned_at=when,
                    received_at=when,
                    item_count=1,
                    status="accepted",
                )
                .returning(snap.c.id)
            ).scalar_one()
            conn.execute(
                schema.price_observations.insert().values(snapshot_id=snapshot, item_id=1, min_buyout=5)
            )
            conn.execute(
                schema.snapshot_bodies.insert().values(
                    snapshot_id=snapshot, format=schema.SNAPSHOT_BODY_FORMATS[0], body=b"x"
                )
            )
            conn.execute(
                pc.insert().values(
                    auction_house_id=house, item_id=1, price=5, seen_at=when, snapshot_id=snapshot
                )
            )
            conn.execute(
                schema.price_daily.insert().values(
                    auction_house_id=house, item_id=1, day=when.date(), low=5, high=5
                )
            )
        for version, realm, name in (
            ("forever", "Classic Beta PvP 2", "Betty"),
            ("forever", "US PvE", "Livy"),
            ("tbc", "Classic Beta PvE", "Tibby"),
        ):
            char: int = conn.execute(
                chars.insert()
                .values(
                    user_uid=ME,
                    game_version=version,
                    realm=realm,
                    name=name,
                    faction="Horde",
                    class_file="MAGE",
                    level=1,
                )
                .returning(chars.c.id)
            ).scalar_one()
            conn.execute(
                schema.character_professions.insert().values(
                    character_id=char, skill_name="Tailoring", rank=1, max_rank=75
                )
            )
        for version in ("forever", "tbc"):
            conn.execute(
                schema.user_settings.insert().values(
                    user_uid=ME,
                    game_version=version,
                    selected_realm="Classic Beta PvE",
                    selected_faction="Horde",
                )
            )
        db.upgrade(conn)
        kept = {houses[("forever", "Classic PvE")], houses[("tbc", "Classic Beta PvE")]}
        assert kept <= set(conn.execute(select(ah.c.id)).scalars())
        assert houses[("forever", "Classic Beta PvE")] not in set(conn.execute(select(ah.c.id)).scalars())
        for table in (snap, pc, schema.price_daily):
            assert set(conn.execute(select(table.c.auction_house_id)).scalars()) == kept
        assert conn.execute(select(func.count()).select_from(schema.price_observations)).scalar_one() == 2
        assert conn.execute(select(func.count()).select_from(schema.snapshot_bodies)).scalar_one() == 2
        assert sorted(conn.execute(select(chars.c.name)).scalars()) == ["Livy", "Tibby"]
        assert conn.execute(select(func.count()).select_from(schema.character_professions)).scalar_one() == 2
        us = schema.user_settings
        selected = conn.execute(
            select(us.c.game_version, us.c.selected_realm).order_by(us.c.game_version)
        ).all()
        assert [tuple(r) for r in selected] == [("forever", None), ("tbc", "Classic Beta PvE")]


def test_0035_folds_region_ruleset_houses_into_their_fixed_realms(database: db.Database) -> None:
    """A Forever house named "US PvE" moves its scans to Americas Normal's and goes; other houses stay."""
    ah, snap, pc = schema.auction_houses, schema.price_snapshots, schema.price_current
    when = datetime(2026, 11, 20, tzinfo=UTC)
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0034")

        def house(version: str, realm: str) -> int:
            found = conn.execute(
                select(ah.c.id).where(
                    ah.c.game_version == version, ah.c.realm == realm, ah.c.faction == "Horde"
                )
            ).scalar_one_or_none()
            if found is not None:
                return int(found)
            return int(
                conn.execute(
                    ah.insert().values(game_version=version, realm=realm, faction="Horde").returning(ah.c.id)
                ).scalar_one()
            )

        normal, stray, pvp, tbc = (
            house("forever", "Americas Normal"),
            house("forever", "US PvE"),
            house("forever", "EU PvP"),  # no fixed house of its own here: renamed
            house("tbc", "US PvE"),
        )
        conn.execute(ah.delete().where(ah.c.realm == "Europe PvP", ah.c.faction == "Horde"))
        for h in (normal, stray, pvp, tbc):
            snapshot: int = conn.execute(
                snap.insert()
                .values(
                    auction_house_id=h,
                    source="altarmy",
                    scanned_at=when,
                    received_at=when,
                    item_count=1,
                    status="accepted",
                )
                .returning(snap.c.id)
            ).scalar_one()
            conn.execute(
                schema.price_observations.insert().values(snapshot_id=snapshot, item_id=1, min_buyout=5)
            )
            conn.execute(
                pc.insert().values(auction_house_id=h, item_id=1, price=5, seen_at=when, snapshot_id=snapshot)
            )
            conn.execute(
                schema.price_daily.insert().values(
                    auction_house_id=h, item_id=1, day=when.date(), low=5, high=5
                )
            )
        for version in ("forever", "tbc"):
            conn.execute(
                schema.user_settings.insert().values(
                    user_uid=ME, game_version=version, selected_realm="US PvE", selected_faction="Horde"
                )
            )
        db.upgrade(conn)
        ids: set[int] = set(conn.execute(select(ah.c.id)).scalars())
        assert stray not in ids and {normal, pvp, tbc} <= ids
        assert conn.execute(select(ah.c.realm).where(ah.c.id == pvp)).scalar_one() == "Europe PvP"
        moved: list[int] = list(conn.execute(select(snap.c.auction_house_id).order_by(snap.c.id)).scalars())
        assert moved == [normal, normal, pvp, tbc]
        assert conn.execute(select(func.count()).select_from(schema.price_observations)).scalar_one() == 4
        for table in (pc, schema.price_daily):
            assert sorted(conn.execute(select(table.c.auction_house_id)).scalars()) == sorted(
                [normal, pvp, tbc]
            )
        assert conn.execute(select(ah.c.price_version).where(ah.c.id == normal)).scalar_one() == 1
        us = schema.user_settings
        selected = conn.execute(
            select(us.c.game_version, us.c.selected_realm).order_by(us.c.game_version)
        ).all()
        assert [tuple(r) for r in selected] == [("forever", "Americas Normal"), ("tbc", "US PvE")]


def test_0036_drops_what_the_feed_derived_for_neutral_houses(database: db.Database) -> None:
    """A neutral house loses its prices, hours and ends but keeps its snapshots and their auctions."""
    ah, snap, pc = schema.auction_houses, schema.price_snapshots, schema.price_current
    when = datetime(2026, 12, 9, tzinfo=UTC)
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0035")
        houses = [
            int(
                conn.execute(
                    ah.insert()
                    .values(game_version="forever", realm="Americas Test", faction=faction)
                    .returning(ah.c.id)
                ).scalar_one()
            )
            for faction in ("Horde", "Neutral")
        ]
        horde, neutral = houses
        for h in houses:
            snapshot: int = conn.execute(
                snap.insert()
                .values(
                    auction_house_id=h,
                    source="blizzard_api",
                    scanned_at=when,
                    received_at=when,
                    item_count=1,
                    status="accepted",
                )
                .returning(snap.c.id)
            ).scalar_one()
            conn.execute(
                schema.snapshot_bodies.insert().values(snapshot_id=snapshot, format="auctions", body=b"x")
            )
            conn.execute(
                pc.insert().values(auction_house_id=h, item_id=1, price=5, seen_at=when, snapshot_id=snapshot)
            )
            conn.execute(
                ENDS_DAILY.insert().values(
                    auction_house_id=h,
                    item_id=1,
                    day=when.date(),
                    stack=1,
                    age_h=2,
                    outcome="sold",
                    auctions=1,
                    units=1,
                )
            )
        command.upgrade(db.alembic_config(conn), "0036")
        for table in (pc, ENDS_DAILY):
            assert list(conn.execute(select(table.c.auction_house_id)).scalars()) == [horde]
        assert sorted(conn.execute(select(snap.c.auction_house_id)).scalars()) == sorted([horde, neutral])
        assert conn.execute(select(func.count()).select_from(schema.snapshot_bodies)).scalar_one() == 2
        db.upgrade(conn)  # back to the newest revision, for the tests after it


# auction_ends_daily as revisions 0026 to 0036 had it (0037 split it)
ENDS_DAILY = sa.table(
    "auction_ends_daily",
    sa.column("day", sa.Date()),
    *(
        sa.column(c)
        for c in ("auction_house_id", "item_id", "stack", "age_h", "outcome", "auctions", "units")
    ),
)


def test_0037_splits_the_last_eight_days_of_ends_by_hours_and_by_stack(database: db.Database) -> None:
    """Sold and unsold by hours up, sold and expired by stack; ambiguous ends and older days are left out."""
    ah = schema.auction_houses
    today = datetime.now(UTC).date()
    with database.engine.begin() as conn:
        command.downgrade(db.alembic_config(conn), "0036")
        house = int(
            conn.execute(
                ah.insert()
                .values(game_version="forever", realm="Americas Test", faction="Horde")
                .returning(ah.c.id)
            ).scalar_one()
        )

        def end(day: date, stack: int, age_h: int, outcome: str, auctions: int) -> dict[str, object]:
            return {
                "auction_house_id": house,
                "item_id": 7,
                "day": day,
                "stack": stack,
                "age_h": age_h,
                "outcome": outcome,
                "auctions": auctions,
                "units": auctions * stack,
            }

        conn.execute(
            ENDS_DAILY.insert(),
            [
                end(today, 5, 2, "sold", 3),
                end(today, 1, 2, "bid_won", 1),
                end(today, 5, 2, "expired", 2),
                end(today, 5, 2, "pulled", 4),
                end(today, 1, 3, "relisted", 1),
                end(today, 1, 4, "ambiguous", 9),
                end(today - timedelta(days=9), 5, 2, "sold", 50),  # older than ENDS_DAYS
            ],
        )
        db.upgrade(conn)
        assert "auction_ends_daily" not in inspect(conn).get_table_names()
        h, k = schema.auction_ends_hours, schema.auction_ends_stacks
        hours = conn.execute(select(h.c.age_h, h.c.sold, h.c.unsold).order_by(h.c.age_h)).all()
        assert [tuple(r) for r in hours] == [(2, 4, 6), (3, 0, 1)]
        stacks = conn.execute(select(k.c.stack, k.c.sold, k.c.expired).order_by(k.c.stack)).all()
        assert [tuple(r) for r in stacks] == [(1, 1, 0), (5, 3, 2)]

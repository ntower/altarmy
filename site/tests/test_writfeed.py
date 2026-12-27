"""The writ feed (`writfeed`): every other house of every region, kept as far as the writ prices need it."""

from __future__ import annotations

import gzip
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, func, select

from altarmy_site import archive, blizzard, cli, db, ingest, prices, schema, versions, writfeed, writprices
from altarmy_site.versions import GameVersion

from .conftest import FOREVER as KEY
from .conftest import scanned
from .snapshot_fixtures import FOREVER, HOUR, auction, body
from .test_api import make_client

WRIT, ROBE, CLOTH = 264011, 3, 1
WANTED = frozenset({WRIT, ROBE})
T = int(db.utcnow().timestamp()) // HOUR * HOUR - 6 * HOUR
A, H, N = "Alliance Auction House", "Horde Auction House", "Blackwater Auction House"


def at(t: int) -> datetime:
    return datetime.fromtimestamp(t, UTC)


def served(t: int, *auctions: dict[str, Any], commodities: tuple[dict[str, Any], ...] = ()) -> blizzard.House:
    return blizzard.House(t, body(*auctions), body(*commodities))


class Region:
    """One region's API: the houses it lists and each one's answers in turn."""

    def __init__(
        self,
        names: Mapping[int, str],
        answers: Mapping[int, list[blizzard.House | None | Exception]] | None = None,
        down: str | None = None,
    ) -> None:
        self.names, self.answers, self.down = names, dict(answers or {}), down
        self.asked: list[tuple[int, int | None]] = []

    def houses(self) -> list[tuple[int, str]]:
        if self.down:
            raise blizzard.FeedError(self.down)
        return list(self.names.items())

    def house(self, house_id: int, since: int | None = None) -> blizzard.House | None:
        self.asked.append((house_id, since))
        got = self.answers[house_id].pop(0)
        if isinstance(got, Exception):
            raise got
        return got


def poll(
    database: db.Database, sink: archive.Sink | None = None, **regions: Region
) -> dict[tuple[str, int], writfeed.Polled]:
    polled = writfeed.poll(
        database,
        FOREVER,
        lambda r: cast(blizzard.Client, regions[r]),
        WANTED,
        sink,
        regions=tuple(regions),
    )
    return {(p.region, p.house_id): p for p in polled}


def test_every_other_house_keeps_its_writ_items_alone(database: db.Database, tmp_path: Path) -> None:
    us = Region(
        {111: A, 116: N, 119: A, 121: N},  # 111 is processed in full by feed.poll
        {119: [served(T, auction(1, WRIT, unit=500), auction(2, CLOTH, unit=5))]},
    )
    eu = Region(
        {111: A, 112: A},
        {111: [served(T, commodities=(auction(3, ROBE, unit=70, qty=4),))], 112: [served(T)]},
    )
    got = poll(database, archive.Folder(tmp_path), us=us, eu=eu)
    assert [(k, p.items, p.auctions) for k, p in sorted(got.items())] == [
        (("eu", 111), 1, 1),
        (("us", 119), 1, 2),
    ]  # the empty 112 leaves nothing
    assert us.asked == [(119, None)]
    with database.begin() as conn:
        kept = writfeed.load(conn, KEY, "us", 119)
        assert kept is not None and (kept.t, kept.auctions) == (at(T), 2)
        assert {i: [(lv.price, lv.quantity) for lv in la] for i, la in kept.ladders.items()} == {
            WRIT: [(500, 1)]
        }
        # nothing in the tables that grow
        for table in (schema.price_snapshots, schema.snapshot_bodies, schema.price_current):
            assert conn.execute(select(func.count()).select_from(table)).scalar_one() == 0
    files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.gz"))
    day = f"{at(T):%Y/%m/%d}/{at(T):%Y-%m-%dT%H%M%SZ}.csv.gz"
    assert files == [f"houses/forever/eu/111/{day}", f"houses/forever/us/119/{day}"]
    raw = gzip.decompress((tmp_path / files[1]).read_bytes()).decode().split("\n")
    assert raw == [f"1,{WRIT},1,500,,LONG", f"2,{CLOTH},1,5,,LONG"]  # every auction, not just the writs'


def test_a_house_keeps_one_row_however_often_it_is_polled(database: db.Database) -> None:
    eu = Region(
        {111: A},
        {111: [served(T, auction(1, WRIT, unit=500)), None, served(T + HOUR, auction(1, WRIT, unit=500))]},
    )
    poll(database, eu=eu)
    assert poll(database, eu=eu)["eu", 111].items is None  # nothing new
    poll(database, eu=eu)
    assert eu.asked == [(111, None), (111, T), (111, T)]
    with database.begin() as conn:
        assert conn.execute(select(func.count()).select_from(schema.writ_houses)).scalar_one() == 1
        kept = writfeed.load(conn, KEY, "eu", 111)
    assert kept is not None and kept.t == at(T + HOUR)
    assert kept.ladders[WRIT][0].age == 1  # seen in the snapshot before too


def test_a_snapshot_cut_short_is_held_back_but_not_for_good(database: db.Database, tmp_path: Path) -> None:
    many = [auction(i, WRIT, unit=500) for i in range(1, 101)]
    short = [auction(1, WRIT, unit=900)]
    late = T + int(writfeed.PARTIAL_HOLD.total_seconds()) + HOUR
    eu = Region({111: A}, {111: [served(T, *many), served(T + HOUR, *short), served(late, *short)]})
    sink = archive.Folder(tmp_path)
    poll(database, sink, eu=eu)
    assert poll(database, sink, eu=eu)["eu", 111].held
    with database.begin() as conn:
        kept = writfeed.load(conn, KEY, "eu", 111)
    assert kept is not None and kept.t == at(T)
    assert len(list(tmp_path.rglob("*.gz"))) == 2  # archived all the same
    assert poll(database, sink, eu=eu)["eu", 111].items == 1


class Broken:
    def put(self, name: str, path: Path) -> None:
        raise OSError("bucket gone")


def test_failures_leave_the_rest_collected(database: db.Database) -> None:
    eu = Region(
        {110: A, 111: A},
        {110: [blizzard.FeedError("/110: 503")], 111: [served(T, auction(1, WRIT, unit=500))]},
    )
    kr = Region({}, down="auctions: 403")
    got = poll(database, Broken(), kr=kr, eu=eu)
    assert (got["kr", 0].error, got["kr", 0].known) == ("auctions: 403", False)
    assert got["eu", 110].error == "/110: 503"
    stored = got["eu", 111]  # its archiving failed, its prices are served
    assert stored.items == 1 and stored.error == "not archived: OSError: bucket gone"
    assert poll(database, eu=Region({}, down="x"))["eu", 0].known  # collected before: news


def test_the_houses_longest_unseen_go_first_and_none_starts_late(database: db.Database) -> None:
    eu = Region(
        {110: A, 111: A},
        {110: [served(T, auction(1, WRIT, unit=5))], 111: [served(T - HOUR, auction(1, WRIT, unit=5))]},
    )
    poll(database, eu=eu)
    eu.answers = {110: [None], 111: [None]}
    ticks = iter([0.0, 0.0, writfeed.BUDGET + 1])
    polled = writfeed.poll(
        database,
        FOREVER,
        lambda r: cast(blizzard.Client, eu),
        WANTED,
        None,
        regions=("eu",),
        clock=lambda: next(ticks),
    )
    assert [(p.house_id, p.error) for p in polled] == [(111, None), (110, "no time left this hour")]


def test_the_job_s_deadline_stops_the_writ_houses(database: db.Database) -> None:
    eu = Region({110: A, 111: A}, {110: [served(T, auction(1, WRIT, unit=5))], 111: []})
    polled = writfeed.poll(
        database,
        FOREVER,
        lambda r: cast(blizzard.Client, eu),
        WANTED,
        None,
        regions=("eu",),
        clock=lambda: 100.0,
        deadline=50.0,  # the job's time ran out before the writ houses began
    )
    assert {p.error for p in polled} == {"no time left this hour"}


def test_a_house_gone_for_a_month_is_dropped(database: db.Database) -> None:
    old = int((db.utcnow() - writfeed.KEEP - timedelta(hours=1)).timestamp())
    poll(database, eu=Region({111: A}, {111: [served(old, auction(1, WRIT, unit=5))]}))
    poll(database, eu=Region({}))
    with database.begin() as conn:
        assert writfeed.times(conn, KEY) == {}


# --- what the public routes make of it --------------------------------------------------------------
@pytest.fixture
def public(
    tmp_path: Path,
    db2_paths: dict[str, Path],
    game_versions: dict[str, GameVersion],
    conn: Connection,
    database: db.Database,
) -> TestClient:
    """The app with nobody signed in, its game data with a writ for the robe."""
    ingest.build_db(db2_paths, conn, KEY)
    conn.execute(schema.items.insert().values(game_version=KEY, id=WRIT, name="Craftsman's Writ: Green Robe"))
    db.set_build(conn, KEY, "writfeed-build")
    client = make_client(database, game_versions, tmp_path / "nodist")
    del client.headers["Authorization"]
    return client


def ask(public: TestClient, realm: str, faction: str = "Horde") -> Any:
    params = {"game_version": KEY, "realm": realm, "faction": faction}
    return public.get("/api/public/writ-prices", params=params)


def stamp(t: int) -> str:
    return at(t).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_the_writ_feeds_houses_are_served_with_when_they_were_gathered(
    public: TestClient, database: db.Database
) -> None:
    house = served(T, auction(1, WRIT, unit=500, qty=2))
    poll(database, eu=Region({120: H}, {120: [house]}), kr=Region({114: H}, {114: [house]}))
    body = ask(public, "europe-rp").json()
    assert {k: body[k] for k in ("realmLabel", "blizzardHouse", "houseConfirmed", "dataAt", "sources")} == {
        "realmLabel": "Europe RP",
        "blizzardHouse": 120,
        "houseConfirmed": True,
        "dataAt": stamp(T),
        "sources": ["blizzard_api"],
    }
    writ, robe = body["items"][str(WRIT)], body["items"][str(ROBE)]
    assert (writ["listed"], writ["seenAt"], writ["levels"]) == (True, stamp(T), [[500, 2]])
    assert (robe["listed"], robe["seenAt"], robe["levels"]) == (False, stamp(T), [])  # looked for, not there
    assert ask(public, "korea-normal").json()["blizzardHouse"] == 114
    assert ask(public, "europe-rp", "Alliance").status_code == 404
    realms = public.get("/api/public/writ-realms", params={"game_version": KEY}).json()["realms"]
    assert [(r["key"], r["region"]) for r in realms] == [("europe-rp", "europe"), ("korea-normal", "korea")]
    assert realms[0]["factions"] == {
        "Alliance": None,
        "Horde": {"dataAt": stamp(T), "blizzardHouse": 120, "houseConfirmed": True},
    }


def test_a_realm_whose_house_is_only_inferred_says_so(public: TestClient, database: db.Database) -> None:
    poll(database, tw=Region({114: H}, {114: [served(T, auction(1, WRIT, unit=500))]}))
    assert ask(public, "taiwan-normal").json()["houseConfirmed"] is False
    realms = public.get("/api/public/writ-realms", params={"game_version": KEY}).json()["realms"]
    assert [(r["key"], r["factions"]["Horde"]["houseConfirmed"]) for r in realms] == [
        ("taiwan-normal", False)
    ]
    unsure = [
        r.key for r in writprices.offered(FOREVER) if r.open and r.writ_houses and not r.houses_confirmed
    ]
    assert unsure == ["taiwan-normal", "taiwan-pvp"]


def test_the_newer_of_a_scan_and_the_writ_feed_wins(
    public: TestClient, conn: Connection, database: db.Database
) -> None:
    scanned(conn, {ROBE: [(900, 2)], WRIT: [(5000, 1)]}, at(T), "Europe Normal", "Horde")
    poll(database, eu=Region({114: H}, {114: [served(T + HOUR, auction(1, WRIT, unit=500))]}))
    body = ask(public, "europe-normal").json()
    assert (body["dataAt"], body["sources"]) == (stamp(T + HOUR), ["blizzard_api"])
    assert body["items"][str(WRIT)]["levels"] == [[500, 1]]
    assert body["items"][str(ROBE)]["listed"] is False  # gone since the scan
    scanned(conn, {ROBE: [(950, 2)]}, at(T + 2 * HOUR), "Europe Normal", "Horde")
    body = ask(public, "europe-normal").json()
    assert (body["dataAt"], body["sources"]) == (stamp(T + 2 * HOUR), ["altarmy"])
    assert body["items"][str(ROBE)]["levels"] == [[950, 2]]


def test_a_price_set_by_hand_does_not_make_the_house_look_fresh(
    public: TestClient, conn: Connection, database: db.Database
) -> None:
    ah = scanned(conn, {ROBE: [(900, 2)]}, at(T), "Americas Normal", "Horde")
    prices.set_price(conn, ah, WRIT, 4000)
    europe = prices.auction_house(conn, KEY, "Europe Normal", "Horde")
    poll(database, eu=Region({114: H}, {114: [served(T, auction(1, ROBE, unit=70))]}))
    prices.set_price(conn, europe, WRIT, 4000)
    fed = ask(public, "europe-normal").json()
    assert (fed["dataAt"], fed["sources"]) == (stamp(T), ["blizzard_api", "manual"])
    assert fed["items"][str(ROBE)]["levels"] == [[70, 1]]
    body = ask(public, "americas-normal").json()
    assert body["dataAt"] == stamp(T) and body["houseConfirmed"] is True
    realms = public.get("/api/public/writ-realms", params={"game_version": KEY}).json()["realms"]
    assert realms[0]["factions"]["Horde"]["dataAt"] == stamp(T)


def test_the_houses_fed_in_full_are_the_writ_houses_too() -> None:
    for spec in FOREVER.realms:
        full = {f: h for f, h in spec.blizzard_houses if f != versions.NEUTRAL}
        assert full == {f: h for f, h in spec.writ_houses.items() if full}
    known = [h for houses in versions.WRIT_HOUSES.values() for _, h in houses]
    assert len(known) == len(set(known)) and not versions.NEUTRAL_HOUSES & set(known)
    assert writprices.fixed_realm(FOREVER, "taiwan-pvp", "Horde").api_region == "tw"


def test_the_feed_job_collects_the_writ_houses_after_its_own(
    tmp_path: Path,
    db2_paths: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dbfile = tmp_path / "f.sqlite"
    normal = next(r for r in FOREVER.realms if r.key == "americas-normal")
    only = replace(normal, blizzard_houses=(("Horde", 114),))
    monkeypatch.setitem(versions.VERSIONS, KEY, replace(FOREVER, realms=(only,)))
    database = db.Database(db.sqlite_url(dbfile))
    with database.begin() as conn:
        ingest.build_db(db2_paths, conn, KEY)
        conn.execute(
            schema.items.insert().values(game_version=KEY, id=WRIT, name="Craftsman's Writ: Green Robe")
        )
        db.set_build(conn, KEY, "writfeed-job")
    database.dispose()
    house = served(T, auction(1, WRIT, unit=500))
    clients = {
        "us": Region({114: H, 120: H}, {114: [house], 120: [house]}),
        "eu": Region({114: H}, {114: [house]}),
        "kr": Region({}, down="auctions: 403"),
        "tw": Region({}),
    }
    monkeypatch.setattr(blizzard, "from_env", lambda region: clients[region])
    cli.main(["--db", str(dbfile), "feed", "--archive", str(tmp_path / "bucket")])
    out = capsys.readouterr().out
    assert "Americas Normal Horde (house 114): 1 items" in out
    assert "Writs us house 120 (Horde Auction House): 1 writ items of 1 auctions" in out
    assert "Writs eu house 114 (Horde Auction House): 1 writ items of 1 auctions" in out
    assert "Writs kr: auctions: 403" in out and "writ-house-failed" not in out
    assert len(list((tmp_path / "bucket").rglob("*.gz"))) == 3  # and the house the feed processes in full

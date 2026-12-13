"""The public writ prices (`writprices`, `GET /api/public/writ-prices`): the Writ route planner's feed."""

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection

from altarmy_site import api, book, db, ingest, prices, ratelimit, schema, writprices
from altarmy_site.versions import GameVersion

from .conftest import FOREVER, scanned
from .test_api import make_client

REALM = "Americas Normal"
WRIT = 264011  # Craftsman's Writ: Green Robe
ROBE, OTHER_ROBE, BOUND_ROBE = 3, 50, 51  # the crafted robe, another tradable one, a soulbound one
PARAMS = {"game_version": FOREVER, "realm": "americas-normal", "faction": "Horde"}
URL = "/api/public/writ-prices"
PLANNER = "https://writ-route.web.app"


@pytest.fixture
def public(
    tmp_path: Path, vendor_csv: Path, game_versions: dict[str, GameVersion], database: db.Database
) -> TestClient:
    """The app with nobody signed in."""
    client = make_client(database, game_versions, tmp_path / "nodist")
    del client.headers["Authorization"]
    return client


@pytest.fixture
def writs(db2_paths: dict[str, Path], conn: Connection) -> Connection:
    """The test game data (1 Linen Cloth, 2 Coarse Thread, 3 Green Robe, which a recipe makes) plus the
    writ for the robe, two more items named Green Robe (one tradable, one bound on pickup) and a vendor
    selling the other robe at 250 a stack of 2."""
    ingest.build_db(db2_paths, conn, FOREVER)
    for row in (  # one at a time: an executemany takes its columns from the first row
        {"id": WRIT, "name": "Craftsman's Writ: Green Robe"},
        {"id": OTHER_ROBE, "name": "Green Robe", "buy_price": 250, "buy_count": 2},
        {"id": BOUND_ROBE, "name": "Green Robe", "bonding": 1},
    ):
        conn.execute(schema.items.insert().values(game_version=FOREVER, **row))
    conn.execute(schema.vendor_items.insert(), [{"game_version": FOREVER, "item_id": OTHER_ROBE}])
    db.set_build(conn, FOREVER, "writ-build")  # a new load: the writ items worked out afresh
    return conn


def test_the_writ_items_are_the_writs_and_what_their_orders_can_mean(writs: Connection) -> None:
    assert writprices.writ_items(writs, FOREVER) == {WRIT, ROBE, OTHER_ROBE}


def test_a_writ_misnaming_its_item_means_the_nearest_crafted_one(writs: Connection) -> None:
    """As the addon's generate-writs.py reads a writ (the game's "Elixir of Ogre's Strength" means Elixir of
    Ogre Strength, "Potion of Demonslaying" Potion of Demon Slaying): punctuation and spaces aside, else the
    one crafted name nearest within two edits."""
    misnamed, spaced, far = 264012, 264013, 264014
    for row in (
        {"id": misnamed, "name": "Craftsman's Writ: Green Robes"},  # one edit from Green Robe
        {"id": spaced, "name": "Craftsman's Writ: GreenRobe"},
        {"id": far, "name": "Craftsman's Writ: Grey Rope"},  # three edits: nothing
    ):
        writs.execute(schema.items.insert().values(game_version=FOREVER, **row))
    db.set_build(writs, FOREVER, "writ-build-2")
    assert writprices.writ_items(writs, FOREVER) == {WRIT, misnamed, spaced, far, ROBE, OTHER_ROBE}
    assert writprices.writ_targets(writs, FOREVER) == {
        WRIT: {ROBE, OTHER_ROBE},
        misnamed: {ROBE, OTHER_ROBE},
        spaced: {ROBE, OTHER_ROBE},
        far: set(),
    }


def test_writ_prices_serve_the_writ_items_alone(public: TestClient, writs: Connection) -> None:
    at = db.utcnow().replace(microsecond=0) - timedelta(minutes=5)
    scanned(writs, {ROBE: [(900, 2), (1000, 3)], WRIT: [(5000, 1)], 1: [(20, 40)]}, at, REALM, "Horde")
    res = public.get(URL, params=PARAMS)
    assert res.status_code == 200
    body = res.json()
    stamp = at.strftime("%Y-%m-%dT%H:%M:%SZ")

    def listed(levels: list[list[int]]) -> dict[str, object]:
        return {"listed": True, "seenAt": stamp, "levels": levels, "tail": False, "vendor": None}

    assert body == {
        "format": 1,
        "gameVersion": FOREVER,
        "realm": "americas-normal",
        "realmLabel": "Americas Normal",
        "faction": "Horde",
        "blizzardHouse": 114,
        "houseConfirmed": True,
        "dataAt": stamp,
        "sources": ["altarmy"],
        "items": {
            str(ROBE): listed([[900, 2], [1000, 3]]),
            str(WRIT): listed([[5000, 1]]),
            # asked, never priced: still there, with what a vendor charges a unit (250 / 2, rounded up)
            str(OTHER_ROBE): {"listed": False, "seenAt": None, "levels": [], "tail": False, "vendor": 125},
        },
    }  # Linen Cloth (1) is priced but no writ's: never served


def test_an_item_gone_from_the_newest_scan_is_unlisted(public: TestClient, writs: Connection) -> None:
    at = db.utcnow() - timedelta(hours=1)
    scanned(writs, {ROBE: [(900, 2)], WRIT: [(5000, 1)]}, at, REALM, "Horde")
    scanned(writs, {WRIT: [(5000, 1)]}, at + timedelta(minutes=10), REALM, "Horde")
    robe = public.get(URL, params=PARAMS).json()["items"][str(ROBE)]
    assert (robe["listed"], robe["levels"], robe["tail"]) == (False, [], False)


def test_at_most_thirteen_levels_are_served_the_rest_pooled_as_a_tail() -> None:
    ladder = tuple(book.Level(100 + i, 1, 1) for i in range(14))
    levels, tail = writprices._served(ladder)
    assert len(levels) == 13 and tail
    assert levels[-1] == (112, 2)  # levels 13-14 at the cheapest of their prices
    stored = (*(book.Level(100 + i, 1, 1) for i in range(12)), book.Level(200, 7, 3, tail=True))
    assert writprices._served(stored) == ((*((100 + i, 1) for i in range(12)), (200, 7)), True)  # lossless
    pooled = (book.Level(5, 1, 1), book.Level(9, 4, 2, tail=True))
    assert writprices._served(pooled) == (((5, 1), (9, 4)), True)


def test_writ_prices_say_who_their_sources_are(public: TestClient, writs: Connection) -> None:
    ah = scanned(writs, {ROBE: [(900, 2)]}, db.utcnow() - timedelta(hours=1), REALM, "Horde")
    prices.set_price(writs, ah, WRIT, 4000)  # a hand-set price: one level
    body = public.get(URL, params=PARAMS).json()
    assert body["sources"] == ["altarmy", "manual"]
    assert body["items"][str(WRIT)]["levels"] == [[4000, 1]]


def test_bad_requests_are_400(public: TestClient, writs: Connection) -> None:
    for wrong in (
        {"realm": "nowhere"},
        {"realm": "americas-hardcore"},  # not open yet
        {"faction": "Neutral"},
        {"faction": "horde"},
        {"game_version": "retail"},
    ):
        assert public.get(URL, params={**PARAMS, **wrong}).status_code == 400, wrong
        assert public.get(URL, params={**PARAMS, **wrong}).headers["Cache-Control"] == "no-store"
    for missing in ("realm", "faction"):  # a missing parameter is a 400 too, not FastAPI's 422
        res = public.get(URL, params={k: v for k, v in PARAMS.items() if k != missing})
        assert res.status_code == 400, missing
    bare = TestClient(public.app)  # without the test client's default game_version
    assert bare.get(URL, params={"realm": "americas-normal", "faction": "Horde"}).status_code == 400


def test_a_house_without_prices_is_404(public: TestClient, writs: Connection) -> None:
    scanned(writs, {ROBE: [(900, 2)]}, db.utcnow(), REALM, "Alliance")  # the other faction's
    res = public.get(URL, params=PARAMS)
    assert res.status_code == 404
    assert res.headers["Cache-Control"] == "no-store"  # the CDN must not keep a 404 for minutes


def test_writ_prices_are_cached_and_open_to_the_planner_alone(public: TestClient, writs: Connection) -> None:
    scanned(writs, {ROBE: [(900, 2)]}, db.utcnow(), REALM, "Horde")
    res = public.get(URL, params=PARAMS, headers={"Origin": PLANNER})
    assert res.headers["Cache-Control"] == "public, max-age=300, s-maxage=300"
    assert res.headers["Access-Control-Allow-Origin"] == PLANNER
    assert res.headers["Vary"] == "Origin"
    assert "Access-Control-Allow-Credentials" not in res.headers
    for origin in sorted(api.WRIT_PRICES_ORIGINS):
        got = public.get(URL, params=PARAMS, headers={"Origin": origin})
        assert got.headers["Access-Control-Allow-Origin"] == origin
    other = public.get(URL, params=PARAMS, headers={"Origin": "https://evil.example"})
    assert other.status_code == 200 and "Access-Control-Allow-Origin" not in other.headers
    bare = public.get(URL, params=PARAMS)  # curl, a crawler: no Origin
    assert bare.status_code == 200 and "Access-Control-Allow-Origin" not in bare.headers
    # neither is cached: a CDN keying on the URL alone must never keep an answer the planner can't read
    assert other.headers["Cache-Control"] == bare.headers["Cache-Control"] == "no-store"
    assert bare.headers["Vary"] == "Origin"
    # the rest of the API stays uncached and closed to other origins
    versions = public.get("/api/versions", headers={"Origin": PLANNER})
    assert versions.headers["Cache-Control"] == "no-store"
    assert "Access-Control-Allow-Origin" not in versions.headers


def test_the_preflight_is_answered_for_the_planner_alone(public: TestClient) -> None:
    ask = {"Access-Control-Request-Method": "GET"}
    res = public.options(URL, params=PARAMS, headers={"Origin": PLANNER, **ask})
    assert res.status_code == 204
    assert res.headers["Access-Control-Allow-Origin"] == PLANNER
    assert res.headers["Access-Control-Allow-Methods"] == "GET"
    other = public.options(URL, params=PARAMS, headers={"Origin": "https://evil.example", **ask})
    assert other.status_code == 403 and "Access-Control-Allow-Origin" not in other.headers
    elsewhere = public.options("/api/versions", headers={"Origin": PLANNER, **ask})
    assert "Access-Control-Allow-Origin" not in elsewhere.headers


def test_writ_prices_are_rate_limited_per_address(
    tmp_path: Path, game_versions: dict[str, GameVersion], database: db.Database, writs: Connection
) -> None:
    scanned(writs, {ROBE: [(900, 2)]}, db.utcnow(), REALM, "Horde")
    limits = ratelimit.Limits(per_ip=2, per_uid=1, window=60)
    client = make_client(database, game_versions, tmp_path / "nodist", limits=limits)
    del client.headers["Authorization"]
    ip = {"X-Forwarded-For": "203.0.113.9", "Origin": PLANNER}
    got = [client.get(URL, params=PARAMS, headers=ip) for _ in range(3)]
    assert [r.status_code for r in got] == [200, 200, 429]
    assert got[2].headers["Cache-Control"] == "no-store"
    assert got[2].headers["Access-Control-Allow-Origin"] == PLANNER  # so the planner can read the 429

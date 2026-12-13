"""The realms the Writ route planner offers (`writprices.writ_realms`, `GET /api/public/writ-realms`)."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection

from altarmy_site import api, db, prices, schema, versions, writprices
from altarmy_site.versions import GameVersion

from .conftest import FOREVER
from .test_api import make_client

URL = "/api/public/writ-realms"
PARAMS = {"game_version": FOREVER}
PLANNER = "https://writ-route.web.app"


@pytest.fixture
def public(tmp_path: Path, game_versions: dict[str, GameVersion], database: db.Database) -> TestClient:
    """The app with nobody signed in."""
    client = make_client(database, game_versions, tmp_path / "nodist")
    del client.headers["Authorization"]
    return client


def snapshot(
    conn: Connection,
    realm: str,
    faction: str,
    at: datetime,
    *,
    status: str = "accepted",
    source: str = prices.ALTARMY,
) -> None:
    """A price snapshot row of the realm and faction's house, taken at `at`."""
    ah = prices.auction_house(conn, FOREVER, realm, faction)
    conn.execute(
        schema.price_snapshots.insert().values(
            auction_house_id=ah,
            source=source,
            scanned_at=at,
            received_at=at,
            item_count=1,
            status=status,
        )
    )


def ago(**delta: float) -> datetime:
    return db.utcnow().replace(microsecond=0) - timedelta(**delta)


def test_realms_with_recent_prices_are_offered_in_the_versions_order(
    public: TestClient, conn: Connection
) -> None:
    snapshot(conn, "Asia Normal", "Horde", ago(days=3))  # after Europe, though it sorts before it
    snapshot(conn, "Europe Normal", "Alliance", ago(days=2))
    snapshot(conn, "Americas PvP", "Horde", ago(hours=3), source=prices.BLIZZARD)  # any source
    snapshot(conn, "Americas Normal", "Alliance", ago(days=1))
    newest = ago(minutes=10)
    snapshot(conn, "Americas Normal", "Alliance", newest)
    snapshot(conn, "Americas Normal", "Horde", ago(hours=1))
    res = public.get(URL, params=PARAMS)
    assert res.status_code == 200
    body = res.json()
    assert body["format"] == 1 and body["gameVersion"] == FOREVER
    assert [r["key"] for r in body["realms"]] == [
        "americas-normal",
        "americas-pvp",
        "europe-normal",
        "asia-normal",
    ]
    first = body["realms"][0]
    assert first["label"] == "Americas Normal"
    assert (first["region"], first["ruleset"]) == ("americas", "normal")
    assert first["factions"]["Alliance"] == {
        "dataAt": newest.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "blizzardHouse": 111,
        "houseConfirmed": True,
    }
    assert first["factions"]["Horde"]["blizzardHouse"] == 114
    pvp, europe = body["realms"][1], body["realms"][2]
    assert pvp["factions"]["Alliance"] is None and pvp["factions"]["Horde"]["blizzardHouse"] == 113
    assert europe["factions"]["Horde"] is None
    assert europe["factions"]["Alliance"]["blizzardHouse"] == 111  # numbered as the Americas'


def test_stale_and_quarantined_prices_offer_nothing(public: TestClient, conn: Connection) -> None:
    snapshot(conn, "Americas Normal", "Alliance", ago(days=writprices.REALM_DATA_DAYS, hours=1))
    snapshot(conn, "Americas Normal", "Horde", ago(hours=1), status="quarantined")
    snapshot(conn, "Americas PvP", "Horde", ago(days=31))
    snapshot(conn, "Americas PvP", "Alliance", ago(hours=2))
    realms = public.get(URL, params=PARAMS).json()["realms"]
    assert [r["key"] for r in realms] == ["americas-pvp"]
    assert realms[0]["factions"]["Horde"] is None


def test_closed_neutral_beta_and_other_houses_are_never_offered(public: TestClient, conn: Connection) -> None:
    snapshot(conn, "Americas Hardcore", "Horde", ago(hours=1))  # not open yet
    snapshot(conn, "Americas Normal", versions.NEUTRAL, ago(hours=1))
    snapshot(conn, "Classic Beta PvE", "Horde", ago(hours=1))
    snapshot(conn, "", "", ago(hours=1))  # the unnamed house
    snapshot(conn, "Some Realm", "Horde", ago(hours=1))
    assert public.get(URL, params=PARAMS).json()["realms"] == []
    snapshot(conn, "Americas Normal", "Horde", ago(hours=1))
    realms = public.get(URL, params=PARAMS).json()["realms"]
    assert [r["key"] for r in realms] == ["americas-normal"]
    assert set(realms[0]["factions"]) == {"Alliance", "Horde"}


def test_writ_realms_read_the_houses_at_the_time_given(conn: Connection) -> None:
    at = ago(days=10)
    snapshot(conn, "Americas Normal", "Horde", at)
    version = versions.VERSIONS[FOREVER]
    now = at + timedelta(days=writprices.REALM_DATA_DAYS)
    assert [r.realm.key for r in writprices.writ_realms(conn, version, now)] == ["americas-normal"]
    later = now + timedelta(seconds=1)
    assert writprices.writ_realms(conn, version, later) == []


def test_bad_versions_are_400(public: TestClient) -> None:
    for wrong in ("retail", "tbc"):  # unknown; no fixed realms
        res = public.get(URL, params={"game_version": wrong})
        assert res.status_code == 400, wrong
        assert res.headers["Cache-Control"] == "no-store"
    bare = TestClient(public.app)  # without the test client's default game_version
    assert bare.get(URL).status_code == 400


def test_writ_realms_are_cached_and_open_to_the_planner_alone(public: TestClient, conn: Connection) -> None:
    snapshot(conn, "Americas Normal", "Horde", ago(hours=1))
    res = public.get(URL, params=PARAMS, headers={"Origin": PLANNER})
    assert res.status_code == 200
    assert res.headers["Cache-Control"] == "public, max-age=300, s-maxage=300"
    assert res.headers["Access-Control-Allow-Origin"] == PLANNER
    assert res.headers["Vary"] == "Origin"
    for origin in sorted(api.WRIT_PRICES_ORIGINS):
        got = public.get(URL, params=PARAMS, headers={"Origin": origin})
        assert got.headers["Access-Control-Allow-Origin"] == origin
    other = public.get(URL, params=PARAMS, headers={"Origin": "https://evil.example"})
    assert other.status_code == 200 and "Access-Control-Allow-Origin" not in other.headers
    bare = public.get(URL, params=PARAMS)
    assert bare.status_code == 200 and "Access-Control-Allow-Origin" not in bare.headers
    assert other.headers["Cache-Control"] == bare.headers["Cache-Control"] == "no-store"
    assert bare.headers["Vary"] == "Origin"
    wrong = public.get(URL, params={"game_version": "retail"}, headers={"Origin": PLANNER})
    assert wrong.status_code == 400 and wrong.headers["Cache-Control"] == "no-store"
    assert wrong.headers["Access-Control-Allow-Origin"] == PLANNER  # so the planner can read the 400


def test_the_preflight_is_answered_for_the_planner_alone(public: TestClient) -> None:
    ask = {"Access-Control-Request-Method": "GET"}
    res = public.options(URL, params=PARAMS, headers={"Origin": PLANNER, **ask})
    assert res.status_code == 204
    assert res.headers["Access-Control-Allow-Origin"] == PLANNER
    assert res.headers["Access-Control-Allow-Methods"] == "GET"
    assert res.headers["Vary"] == "Origin"
    other = public.options(URL, params=PARAMS, headers={"Origin": "https://evil.example", **ask})
    assert other.status_code == 403 and "Access-Control-Allow-Origin" not in other.headers

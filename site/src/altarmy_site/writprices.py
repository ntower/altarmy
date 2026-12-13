"""The public writ prices: what a fixed realm's auction house lists of the Craftsman's Writs and the items
their orders can mean, for the guild's Writ route planner (`GET /api/public/writ-prices`).

The items served are the writs themselves (items named "Craftsman's Writ: <item>") and every item a writ's
order can mean (`writ_targets`): each tradable item carrying the wanted item's name, and each item a craft
recipe makes under it, names compared as the addon's generate-writs.py compares them (letters and digits
only, else the one crafted name within `MAX_DISTANCE` edits: the game misnames a few, "Elixir of Ogre's
Strength"). Nothing else is ever served. Their ladders are the counted ones plans buy
from (`prices.counted`), at most `MAX_LEVELS` levels; their vendor prices are what the engine pays a
spawned vendor (`store.load_market`'s: DB2's BuyPrice over VendorStackCount, rounded up, where
vendor_items says a vendor sells it). The set of items is worked out once per game data load.

Prices come from the house's price store (`price_current`: the houses fed in full, and players' scans) and
from the writ feed's row of its Blizzard house (`writfeed`, every other one); the newer wins, item by item.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Connection, func, select

from . import book, db, prices, schema, turnins, versions, writfeed
from .versions import GameVersion

FORMAT = 1
# a house is offered (`writ_realms`) while it has an accepted scan or snapshot this recent
REALM_DATA_DAYS = 30
MAX_LEVELS = 13  # levels served per item (a stored ladder's 12 and its tail); any more pooled into the last


@dataclass(frozen=True)
class WritItem:
    listed: bool
    seen_at: datetime | None
    levels: tuple[tuple[int, int], ...]  # (unit price, units), cheapest first
    tail: bool  # the last level pools dearer listings
    vendor: int | None  # what a vendor charges a unit, where a spawned vendor sells it


@dataclass(frozen=True)
class WritPrices:
    realm: versions.RealmSpec
    faction: str
    blizzard_house: int | None
    house_confirmed: bool  # whether that house is known to be the realm's, not just inferred
    data_at: datetime  # when the auctions served were gathered, the newest
    sources: tuple[str, ...]  # of the prices served, the Blizzard feed first
    items: dict[int, WritItem]


class NoPrices(LookupError):
    """The house has no accepted scan or snapshot yet."""


@dataclass(frozen=True)
class RealmHouse:
    data_at: datetime  # when the auctions were last gathered, by scan, snapshot or writ feed
    blizzard_house: int | None  # Blizzard's auction house id, if mapped
    house_confirmed: bool  # whether that house is known to be the realm's, not just inferred


@dataclass(frozen=True)
class WritRealm:
    realm: versions.RealmSpec
    factions: dict[str, RealmHouse | None]  # by `versions.FACTIONS`; None: no recent prices


def writ_realms(conn: Connection, version: GameVersion, now: datetime | None = None) -> list[WritRealm]:
    """The open realms with prices to serve (the version's fixed ones, then `versions.WRIT_REALMS`), in order:
    each whose Alliance or Horde house has a full scan or snapshot within `REALM_DATA_DAYS`, in the price
    store or the writ feed; a faction without one is None. Never the neutral house. ValueError for a version
    without fixed realms."""
    if not version.realms:
        raise ValueError(f"{version.label} has no fixed realms.")
    specs = [r for r in offered(version) if r.open]
    if not specs:
        return []
    since = (now or db.utcnow()) - timedelta(days=REALM_DATA_DAYS)
    ah, snap = schema.auction_houses, schema.price_snapshots
    rows = conn.execute(
        select(ah.c.realm, ah.c.faction, func.max(snap.c.scanned_at).label("data_at"))
        .join(snap, snap.c.auction_house_id == ah.c.id)
        .where(
            ah.c.game_version == version.key,
            ah.c.realm.in_([r.name for r in specs]),
            ah.c.faction.in_(versions.FACTIONS),
            snap.c.status == "accepted",
            snap.c.source.in_(prices.SCANNED),
            snap.c.scanned_at >= since,
        )
        .group_by(ah.c.realm, ah.c.faction)
        .order_by(ah.c.realm, ah.c.faction)
    )
    newest = {(r.realm, r.faction): db.utc(r.data_at) for r in rows}
    fed = {house: t for house, t in writfeed.times(conn, version.key).items() if t >= since}
    out = []
    for spec in specs:
        houses = spec.writ_houses
        factions: dict[str, RealmHouse | None] = {}
        for f in versions.FACTIONS:
            house = houses.get(f)
            at = [newest.get((spec.name, f)), None if house is None else fed.get((spec.api_region, house))]
            gathered = max((t for t in at if t is not None), default=None)
            factions[f] = None if gathered is None else RealmHouse(gathered, house, spec.houses_confirmed)
        if any(factions.values()):
            out.append(WritRealm(spec, factions))
    return out


def offered(version: GameVersion) -> tuple[versions.RealmSpec, ...]:
    """The realms whose writ prices may be asked for: the fixed ones, and the writ feed's own."""
    return (*version.realms, *versions.WRIT_REALMS) if version.realms else ()


def fixed_realm(version: GameVersion, realm_key: str, faction: str) -> versions.RealmSpec:
    """The open realm (`offered`) keyed `realm_key`, if `faction` is one of its houses'; else ValueError."""
    spec = next((r for r in offered(version) if r.key == realm_key), None)
    if spec is None or not spec.open:
        raise ValueError(f"{realm_key!r} is not an open realm of {version.label}.")
    if faction not in versions.FACTIONS:
        raise ValueError(f"The faction must be one of {', '.join(versions.FACTIONS)}.")
    return spec


def writ_prices(conn: Connection, version: GameVersion, realm_key: str, faction: str) -> WritPrices:
    """What the realm and faction's auction house lists of the writ items. ValueError for a realm or
    faction that isn't one; NoPrices when the house has no prices yet."""
    spec = fixed_realm(version, realm_key, faction)
    ah = prices.find_auction_house(conn, version.key, spec.name, faction)
    house = spec.writ_houses.get(faction)
    fed = None if house is None else writfeed.load(conn, version.key, spec.api_region, house)
    scan_at = None if ah is None else _gathered(conn, ah, prices.SCANNED)
    data_at = max((t for t in (scan_at, None if fed is None else fed.t) if t is not None), default=None)
    if data_at is None and ah is not None:
        data_at = _gathered(conn, ah)  # prices set by hand alone
    if data_at is None:
        raise NoPrices(f"{spec.label} {faction} has no prices yet.")
    wanted = writ_items(conn, version.key)
    vendor = vendor_prices(conn, version.key, wanted)
    items = {i: WritItem(False, None, (), False, vendor.get(i)) for i in sorted(wanted)}
    stored: dict[int, str] = {}  # each priced item's source
    pc, snap = schema.price_current, schema.price_snapshots
    rows = conn.execute(
        select(
            pc.c.item_id,
            pc.c.price,
            pc.c.quantity,
            pc.c.seen_at,
            pc.c.ladder,
            pc.c.listed,
            pc.c.median_7d,
            pc.c.scans_7d,
            snap.c.source,
        )
        .join(snap, snap.c.id == pc.c.snapshot_id)
        .where(pc.c.auction_house_id == ah, pc.c.item_id.in_(sorted(wanted)))
        .order_by(pc.c.item_id)
    )
    for r in rows:
        ladder: tuple[book.Level, ...]
        if r.ladder is None:  # a hand-set price: one level, of the units it says (else one)
            listed, ladder = True, (book.Level(int(r.price), r.quantity or 1, 1),)
        else:
            listed = bool(r.listed)
            ladder = prices.counted(book.decode(r.ladder), r.median_7d, r.scans_7d) if listed else ()
        levels, tail = _served(ladder)
        items[r.item_id] = WritItem(listed, db.utc(r.seen_at), levels, tail, vendor.get(r.item_id))
        stored[r.item_id] = r.source
    if fed is not None:  # like a scan a whole house: an item either lacks was unlisted then
        for i, had in items.items():
            priced_at = had.seen_at or scan_at
            if priced_at is not None and priced_at >= fed.t:
                continue
            on_sale = fed.ladders.get(i)
            levels, tail = _served(prices.counted(on_sale, None, None) if on_sale else ())
            items[i] = WritItem(bool(on_sale), fed.t, levels, tail, had.vendor)
            stored[i] = prices.BLIZZARD
    sources = set(stored.values())
    return WritPrices(
        spec,
        faction,
        house,
        spec.houses_confirmed,
        data_at,
        tuple(sorted(sources, key=lambda s: (s != prices.BLIZZARD, s))),
        items,
    )


def _gathered(
    conn: Connection, auction_house_id: int, sources: tuple[str, ...] | None = None
) -> datetime | None:
    """When the house's newest accepted snapshot of `sources` (any by default) was taken; None without one.
    `prices.SCANNED` are the ones of the whole house: a price set by hand says nothing of the rest."""
    snap = schema.price_snapshots
    newest = select(func.max(snap.c.scanned_at)).where(
        snap.c.auction_house_id == auction_house_id, snap.c.status == "accepted"
    )
    if sources is not None:
        newest = newest.where(snap.c.source.in_(sources))
    at = conn.execute(newest).scalar_one_or_none()
    return None if at is None else db.utc(at)


def _served(ladder: book.Ladder) -> tuple[tuple[tuple[int, int], ...], bool]:
    """(levels, tail): at most MAX_LEVELS, the rest pooled into the last at its price, as a tail does."""
    if len(ladder) > MAX_LEVELS:
        kept, rest = ladder[: MAX_LEVELS - 1], ladder[MAX_LEVELS - 1 :]
        return (*((lv.price, lv.quantity) for lv in kept), (rest[0].price, book.quantity(rest))), True
    return tuple((lv.price, lv.quantity) for lv in ladder), bool(ladder) and ladder[-1].tail


def vendor_prices(conn: Connection, game_version: str, item_ids: frozenset[int]) -> dict[int, int]:
    """{item id: what a spawned vendor charges a unit} of those vendors sell, as the engine prices them."""
    i, v = schema.items, schema.vendor_items
    sold = select(v.c.item_id).where(v.c.game_version == game_version, v.c.item_id == i.c.id).exists()
    rows = conn.execute(
        select(i.c.id, i.c.buy_price, i.c.buy_count).where(
            i.c.game_version == game_version, i.c.buy_price > 0, i.c.id.in_(sorted(item_ids)), sold
        )
    )
    return {r.id: -(-r.buy_price // max(1, r.buy_count)) for r in rows}


MAX_DISTANCE = 2  # edits between a writ's name and the crafted item it means (the addon's generate-writs.py)

_cache: dict[tuple[str, str | None, int], dict[int, frozenset[int]]] = {}
_lock = threading.Lock()


def writ_items(conn: Connection, game_version: str) -> frozenset[int]:
    """Every writ item and every item a writ's order can mean, for the version's loaded game data."""
    targets = writ_targets(conn, game_version)
    return frozenset(targets).union(*targets.values())


def writ_targets(conn: Connection, game_version: str) -> dict[int, frozenset[int]]:
    """{writ item: the items its order can mean}, worked out once per game data load."""
    build, loads = db.get_loaded(conn, game_version)
    key = (game_version, build, loads)
    with _lock:
        found = _cache.get(key)
    if found is None:
        found = _read(conn, game_version)
        with _lock:
            _cache.clear()  # one load per version is ever current
            _cache[key] = found
    return found


def _normal(name: str) -> str:
    """A name as the addon's generate-writs.py compares it: lower case, letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _distance(a: str, b: str) -> int:
    """Levenshtein's edit distance."""
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def _meant(wanted: str, crafted: set[str]) -> str:
    """The (normalized) name a writ for `wanted` means: its own, punctuation and spaces aside, else the one
    crafted name nearest it within MAX_DISTANCE edits (as generate-writs.py's match_candidates; a tie means
    none here, where the generator stops)."""
    target = _normal(wanted)
    if target in crafted:
        return target
    near: dict[int, set[str]] = {}
    for name in crafted:
        d = _distance(target, name)
        if d <= MAX_DISTANCE:
            near.setdefault(d, set()).add(name)
    if not near:
        return target  # perhaps a tradable item no recipe makes
    names = near[min(near)]
    return next(iter(names)) if len(names) == 1 else target


def _read(conn: Connection, game_version: str) -> dict[int, frozenset[int]]:
    items = schema.items
    rows = conn.execute(
        select(items.c.id, items.c.name, items.c.bonding).where(items.c.game_version == game_version)
    ).all()
    writs = {r.id: r.name[len(turnins.WRIT) :] for r in rows if r.name.startswith(turnins.WRIT)}
    by_name: dict[str, set[int]] = {}
    for r in rows:
        if r.id not in writs and r.bonding not in (1, 4):  # not BoP or a quest item
            by_name.setdefault(_normal(r.name), set()).add(r.id)
    recipes = schema.recipes
    crafted: dict[str, set[int]] = {}  # what craft recipes make, tradable or not, by name
    for m in conn.execute(
        select(items.c.id, items.c.name)
        .join(
            recipes,
            (recipes.c.game_version == items.c.game_version) & (recipes.c.output_item_id == items.c.id),
        )
        .where(items.c.game_version == game_version)
    ):
        crafted.setdefault(_normal(m.name), set()).add(m.id)
    out = {}
    for writ, wanted in writs.items():
        meant = _meant(wanted, set(crafted))
        out[writ] = frozenset(by_name.get(meant, set()) | crafted.get(meant, set()))
    return out

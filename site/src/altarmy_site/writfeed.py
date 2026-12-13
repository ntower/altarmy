"""The writ feed: every Alliance and Horde auction house of every region Blizzard's API serves, kept only as
far as the Writ route planner needs it (`writprices`).

The houses of `versions.BLIZZARD_HOUSES` are processed in full by `feed.poll`, hundreds of MB of database
each. Every other house takes this way instead, right after it in the same hourly job:

- its whole snapshot goes straight to the archive (`raw_name`: one gzipped file per house and hour, lines of
  `id,item,quantity,unit_price,bid,time_left`, as `archive.encode_auctions` writes them), never through the
  database;
- the database keeps the writ items' ladders of the newest snapshot alone, one row per house (`writ_houses`).

Houses are found by asking each region for its list, not from a table of ours, so a new ruleset's are
collected from the day Blizzard lists them; and both the row and the files are keyed by Blizzard's region and
house id, since whose a house is may be a guess (`versions.WRIT_HOUSES`).
"""

from __future__ import annotations

import gzip
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import Connection, select

from . import archive, blizzard, book, db, schema, snapshots
from .versions import NEUTRAL_HOUSES, GameVersion

REGIONS = ("us", "eu", "kr", "tw")  # the API regions that serve Forever
KEEP = timedelta(days=30)  # a house not refreshed for this long is dropped
PARTIAL_HOLD = timedelta(hours=6)  # a snapshot cut short is held back while the one before is this recent
BUDGET = 20 * 60.0  # seconds: no house is started after this, well inside the job's 30 min timeout
FAILED_ALERT = "writ-house-failed"  # the `Run.warn` tag of a house (or region) collected before that failed


@dataclass(frozen=True)
class WritHouse:
    """A house's newest snapshot, as far as it is kept."""

    t: datetime  # when its auctions were gathered
    auctions: int  # in the whole snapshot
    ladders: dict[int, book.Ladder]  # the writ items listed


@dataclass(frozen=True)
class Polled:
    """One house's poll; `house_id` 0 stands for a region whose houses could not be listed."""

    region: str
    house_id: int
    name: str = ""
    items: int | None = None  # writ items listed; None: nothing new, or not recorded
    auctions: int = 0
    held: bool = False  # it looked cut short: archived, but the row stays
    error: str | None = None  # why it was not fetched, read or archived (it may be recorded still)
    known: bool = False  # collected before, so an error is news


# --- the stored row ---------------------------------------------------------------------------------
def encode(ladders: Mapping[int, book.Ladder]) -> bytes:
    """`item:ladder` per item, gzipped."""
    lines = [f"{item}:{book.encode(ladder)}" for item, ladder in sorted(ladders.items())]
    return gzip.compress("\n".join(lines).encode(), mtime=0)


def decode(blob: bytes) -> dict[int, book.Ladder]:
    text = gzip.decompress(blob).decode()
    split = (line.split(":", 1) for line in text.split("\n")) if text else ()
    return {int(item): book.decode(ladder) for item, ladder in split}


def load(conn: Connection, game_version: str, region: str, house_id: int) -> WritHouse | None:
    """The house's newest snapshot; None before the first."""
    t = schema.writ_houses
    row = conn.execute(
        select(t.c.gathered_at, t.c.auctions, t.c.body).where(
            t.c.game_version == game_version, t.c.api_region == region, t.c.house_id == house_id
        )
    ).first()
    return None if row is None else WritHouse(db.utc(row.gathered_at), row.auctions, decode(row.body))


def times(conn: Connection, game_version: str) -> dict[tuple[str, int], datetime]:
    """{(API region, house id): when its newest snapshot was gathered} of every house collected."""
    t = schema.writ_houses
    rows = conn.execute(
        select(t.c.api_region, t.c.house_id, t.c.gathered_at).where(t.c.game_version == game_version)
    )
    return {(r.api_region, r.house_id): db.utc(r.gathered_at) for r in rows}


def record(
    conn: Connection,
    game_version: str,
    region: str,
    house_id: int,
    name: str,
    snap: snapshots.Snapshot,
    wanted: frozenset[int],
) -> int | None:
    """Replace the house's row with the snapshot's ladders of the `wanted` items, their levels aged; how many
    are listed, or None when the snapshot is held back as cut short."""
    at = datetime.fromtimestamp(snap.t, UTC)
    before = load(conn, game_version, region, house_id)
    if (
        before is not None
        and before.auctions >= snapshots.PARTIAL_MIN
        and len(snap.auctions) < before.auctions * snapshots.PARTIAL_SHARE
        and at - before.t <= PARTIAL_HOLD
    ):
        return None
    old = {} if before is None else before.ladders
    kept = replace(snap, auctions=tuple(a for a in snap.auctions if a.item_id in wanted))
    ladders = {i: book.aged(old.get(i, ()), ladder) for i, ladder in snapshots.ladders(kept).items()}
    db.upsert(
        conn,
        schema.writ_houses,
        [
            {
                "game_version": game_version,
                "api_region": region,
                "house_id": house_id,
                "name": name[:64],
                "gathered_at": at,
                "auctions": len(snap.auctions),
                "body": encode(ladders),
            }
        ],
        ["game_version", "api_region", "house_id"],
        ["name", "gathered_at", "auctions", "body"],
    )
    return len(ladders)


# --- the archive ------------------------------------------------------------------------------------
def raw_name(game_version: str, region: str, house_id: int, t: int) -> str:
    """The snapshot's file in the archive."""
    at = datetime.fromtimestamp(t, UTC)
    return f"houses/{game_version}/{region}/{house_id}/{at:%Y/%m/%d}/{at:%Y-%m-%dT%H%M%SZ}.csv.gz"


def _archive(sink: archive.Sink, name: str, snap: snapshots.Snapshot) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "auctions.csv.gz"
        path.write_bytes(archive.encode_auctions(snap))
        sink.put(name, path)


# --- the hourly poll --------------------------------------------------------------------------------
def poll(
    database: db.Database,
    version: GameVersion,
    client_for: Callable[[str], blizzard.Client],
    wanted: frozenset[int],
    sink: archive.Sink | None,
    *,
    regions: tuple[str, ...] = REGIONS,
    clock: Callable[[], float] = time.monotonic,
) -> list[Polled]:
    """Fetch, archive and record every house of `regions` that `feed.poll` doesn't process, the one longest
    unseen first, starting none after BUDGET seconds. A house or region that fails is a `Polled.error`; one
    whose archiving fails is recorded all the same. An empty house never seen before leaves nothing."""
    started = clock()
    with database.begin() as conn:
        t = schema.writ_houses
        conn.execute(t.delete().where(t.c.game_version == version.key, t.c.gathered_at < db.utcnow() - KEEP))
        seen = times(conn, version.key)
    full = {(r.api_region, house) for r in version.realms if r.open for _, house in r.blizzard_houses}
    out: list[Polled] = []
    todo: list[tuple[str, int, str]] = []
    for region in regions:
        try:
            listed = client_for(region).houses()
        except blizzard.FeedError as e:
            out.append(Polled(region, 0, error=str(e), known=any(r == region for r, _ in seen)))
            continue
        todo += [
            (region, house_id, name)
            for house_id, name in listed
            if (region, house_id) not in full
            and house_id not in NEUTRAL_HOUSES
            and "blackwater" not in name.lower()
        ]
    never = datetime.min.replace(tzinfo=UTC)
    todo.sort(key=lambda h: (seen.get((h[0], h[1]), never), h[0], h[1]))
    for region, house_id, name in todo:
        since = seen.get((region, house_id))
        known = since is not None
        if clock() - started > BUDGET:
            out.append(Polled(region, house_id, name, error="no time left this hour", known=known))
            continue
        try:
            house = client_for(region).house(house_id, None if since is None else int(since.timestamp()))
            if house is None or (since is not None and house.t <= since.timestamp()):
                out.append(Polled(region, house_id, name, known=known))
                continue
            snap = snapshots.parse_blizzard(
                house.listings, t=house.t, realm=region, faction=name, commodities=house.commodities
            )
        except (blizzard.FeedError, ValueError) as e:
            out.append(Polled(region, house_id, name, error=str(e), known=known))
            continue
        if not snap.auctions and not known:
            continue
        error = None
        if sink is not None:
            try:
                _archive(sink, raw_name(version.key, region, house_id, snap.t), snap)
            except Exception as e:  # whatever the bucket's library raises: the prices are still worth keeping
                error = f"not archived: {type(e).__name__}: {e}"
        with database.begin() as conn:
            items = record(conn, version.key, region, house_id, name, snap, wanted)
        out.append(
            Polled(region, house_id, name, items, len(snap.auctions), items is None, error, known=known)
        )
    return out

"""The merge: pooled price statistics per auction house, run hourly (`altarmy-site merge`, a Cloud Run
job).

For every item with `price_daily` rows in the last LOOKBACK_DAYS days:

- `price_daily.median`: the median of that day's Auctionator low and high plus the price in every accepted
  snapshot scanned that (UTC) day, each clamped to the day's low..high.
- `price_current.median_7d`: the median of the item's daily medians on its latest SAMPLE_DAYS days with
  data (one sample per day, so a busy day doesn't outweigh the rest); `avail_7d` the median of those days'
  availability; `scans_7d` how many days that was. Latest days with data rather than the last 7 calendar
  days: one player scans every few days, and a lone overpriced listing must not be the only sample.

A snapshot's price is its market price where it has one (an Alt Army scan: the price a little way into
the listed units), else its minimum buyout.

- `price_current.sale_rate`: the units a day that sold over the last SALES_DAYS days
  (`price_sales_daily`, which Alt Army's scans fill); `sale_price`: by units, the middle price they sold
  for, once MIN_SALES sold.

From the hourly snapshots (`feed.py`), over the last FEED_DAYS days:

- `price_daily.open`/`close`: the market price in the day's first and last hour (`price_hourly`), whose
  market prices are also the day's samples where it has no observations (the snapshots write none).
- `ttl_hours`: the hours by which half the auctions sell (`snapshots.km_median` over `auction_ends_hours`
  and the auctions still live in `auction_state`); `sell_through` the share of auctions that sold rather
  than ran out; `stacks` the same per stack size.
- `resolved_2d`/`resolved_days`: the auctions that ended (sold, won or ran out; for a day of addon scans
  alone, the units bought and cancelled) over today and yesterday, and the days with RESOLVED_MIN of
  them. They open the item's auction figures (`gate`): `normal` with NORMAL_DAYS such days, else
  `launch` in a house's first LAUNCH_DAYS days with RESOLVED_MIN over the two days.

Items without a day in the lookback get NULLs. A merge that changed anything bumps
`auction_houses.price_version`, which moves `store.market_stamp`, so every instance's cached market is
rebuilt.

The merge redoes only what moved (`merge_progress`: the newest accepted snapshot it covered and the day it
merged for). A house with no snapshot accepted since it was merged today is skipped; otherwise the daily
figures are recomputed only for the days the new snapshots were scanned on (every day of the window on its
first merge, after an Auctionator upload, which writes days of its history, and for a day with no median
yet), the other days' stored medians feeding the 7-day columns, which are recomputed whenever the house is
merged. `run` merges each house in a transaction of its own, so its locks are held only while it is merged.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import Connection, bindparam, exc, func, select, update

from . import db, jobs, prices, schema, snapshots, versions

SAMPLE_DAYS = 7  # the latest days with data that make an item's median
LOOKBACK_DAYS = 30  # how far back those days may be
SALES_DAYS = prices.SALES_DAYS  # the calendar days whose inferred sales count
MIN_SALES = prices.MIN_SALES  # fewer units sold than this say nothing of a price
# Past this many rows price_observations should be partitioned by month: the merge then logs a warning
# tagged PARTITION_ALERT, which a log-based alert policy posts to Discord (deploy/setup.sh `alerts`).
PARTITION_AT = 5_000_000
PARTITION_ALERT = "partition-observations"

FEED_DAYS = 7  # the days of ended auctions that time to sell and sell-through are from
RESOLVED_MIN = 20  # ended auctions in a day (or two, at launch) that open an item's auction figures
NORMAL_DAYS = 2  # ... on this many days of the last week
LAUNCH_DAYS = prices.LAUNCH_DAYS  # a house's first days, when two days with RESOLVED_MIN are enough

Stats = tuple[int | None, int | None, int | None]  # median_7d, avail_7d, scans_7d
# ttl_hours, sell_through, stacks, resolved_2d, resolved_days, gate
Feed = tuple[float | None, float | None, str | None, int | None, int | None, str | None]
NO_FEED: Feed = (None, None, None, None, None, None)
Sales = tuple[int | None, float | None, int | None]  # sale_price, sale_rate, sold_pairs_7d


def median(values: Sequence[int]) -> int:
    """The median, rounded down to whole copper."""
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) // 2


@dataclass(frozen=True)
class HouseMerge:
    """One auction house's merge."""

    auction_house_id: int
    changed: bool  # anything moved (its price version was bumped)
    skipped: bool = False  # nothing new since it was merged today: not merged
    days: int = 0  # the days whose daily figures were recomputed
    seconds: Mapping[str, float] = field(default_factory=dict, compare=False)  # per step (`jobs.Stopwatch`)
    error: str | None = None  # why it wasn't merged (a deadlock): done again in full next time


def houses(conn: Connection, game_version: str | None = None) -> list[int]:
    """The auction houses the merge covers (of `game_version`, else of every version): all but the neutral
    ones, which the feed only archives (`feed.archive_snapshot`)."""
    t = schema.auction_houses
    query = select(t.c.id).where(t.c.faction != versions.NEUTRAL).order_by(t.c.id)
    if game_version is not None:
        query = query.where(t.c.game_version == game_version)
    return list(conn.execute(query).scalars())


def merge(conn: Connection, game_version: str | None = None, *, today: date | None = None) -> dict[int, bool]:
    """Merge every auction house of `game_version` (else of every version) on one connection. Returns
    {id: changed}."""
    day = today or db.utcnow().date()
    return {ah: merge_house(conn, ah, day).changed for ah in houses(conn, game_version)}


def run(
    database: db.Database, game_version: str | None = None, *, today: date | None = None
) -> list[HouseMerge]:
    """The hourly merge: every auction house of `game_version` (else of every version), each in a
    transaction of its own, so a house's locks are held only while it is merged and every house merged is
    kept whatever happens to the next."""
    day = today or db.utcnow().date()
    with database.begin() as conn:
        ids = houses(conn, game_version)
    out = []
    for ah in ids:
        with database.connect() as conn:
            try:
                out.append(merge_house(conn, ah, day, commit=conn.commit))
                conn.commit()
            except exc.OperationalError as e:  # a deadlock with an upload or the feed: the others go on
                conn.rollback()
                out.append(HouseMerge(ah, False, error=str(e.orig).splitlines()[0]))
    return out


def merge_auction_house(conn: Connection, auction_house_id: int, today: date) -> bool:
    """Merge one auction house (`merge_house`); True if anything changed."""
    return merge_house(conn, auction_house_id, today).changed


def merge_house(
    conn: Connection, auction_house_id: int, today: date, *, commit: Callable[[], None] | None = None
) -> HouseMerge:
    """Recompute the auction house's daily medians and 7-day columns, as far as anything new calls for:
    nothing when no snapshot was accepted since it was merged today; else the daily figures of the days the
    new snapshots fall on (`_dirty_days`) and the 7-day columns.

    Everything is read first; then the rows that moved are written `WRITE_CHUNK` at a time, `commit` called
    after each chunk (`run` commits; a caller owning the transaction passes none), so an upload to the house
    never waits on more than one chunk's locks; the progress row comes last, so a merge cut short is done
    again in full next time (its writes are what that merge writes anyway)."""
    commit = commit or (lambda: None)
    watch = jobs.Stopwatch()
    with watch.step("progress"):
        progress = _progress(conn, auction_house_id)
        newest = _newest_snapshot(conn, auction_house_id)
    if progress is not None and progress[1] == today and (newest is None or newest <= progress[0]):
        return HouseMerge(auction_house_id, False, skipped=True, seconds=watch.seconds)
    start = today - timedelta(days=LOOKBACK_DAYS - 1)
    pd, pc = schema.price_daily, schema.price_current
    with watch.step("days"):
        days = conn.execute(
            select(pd.c.item_id, pd.c.day, pd.c.low, pd.c.high, pd.c.available, pd.c.median)
            .add_columns(pd.c.open, pd.c.close)
            .where(pd.c.auction_house_id == auction_house_id, pd.c.day >= start, pd.c.day <= today)
        ).all()
        dirty = _dirty_days(conn, auction_house_id, None if progress is None else progress[0], start, today)
        # a day never merged (no median stored) is recomputed whatever said so
        dirty |= {r.day for r in days if r.median is None}
    with watch.step("samples"):
        samples = _scan_samples(conn, auction_house_id, start, today, dirty)
    with watch.step("hours"):
        hours = _hours(conn, auction_house_id, today, dirty)
        for key, day_hours in hours.items():
            if key not in samples:
                samples[key] = [h.market for h in day_hours.values()]

    daily_updates = []
    # (day, daily median, available)
    per_item: dict[int, list[tuple[date, int, int | None]]] = defaultdict(list)
    for r in days:
        if r.day not in dirty:
            per_item[r.item_id].append((r.day, r.median, r.available))
            continue
        clamped = [min(max(p, r.low), r.high) for p in samples.get((r.item_id, r.day), ())]
        m = median([r.low, r.high, *clamped])
        per_item[r.item_id].append((r.day, m, r.available))
        slots = hours.get((r.item_id, r.day))
        opened, closed = (r.open, r.close)
        if slots:
            opened, closed = slots[min(slots)].market, slots[max(slots)].market
        if (m, opened, closed) != (r.median, r.open, r.close):
            daily_updates.append({"i": r.item_id, "d": r.day, "m": m, "o": opened, "c": closed})
    with watch.step("sales"):
        sold = _sales(conn, auction_house_id, today)
    with watch.step("feed"):
        fed = _feed(conn, auction_house_id, today)
    # one update per item whatever moved, so a row is rewritten once
    updates = []
    with watch.step("current"):
        for r in conn.execute(
            select(pc.c.item_id, pc.c.median_7d, pc.c.avail_7d, pc.c.scans_7d)
            .add_columns(pc.c.sale_price, pc.c.sale_rate, pc.c.sold_pairs_7d)
            .add_columns(pc.c.ttl_hours, pc.c.sell_through, pc.c.stacks, pc.c.resolved_2d, pc.c.resolved_days)
            .add_columns(pc.c.gate)
            .where(pc.c.auction_house_id == auction_house_id)
            .order_by(pc.c.item_id)  # the order every merge writes them in
        ):
            now = (
                *_stats(per_item.get(r.item_id, [])),
                *sold.get(r.item_id, (None, None, None)),
                *fed.get(r.item_id, NO_FEED),
            )
            if now != tuple(r[1:]):
                updates.append(dict(zip(_CURRENT, (r.item_id, *now), strict=True)))
    commit()  # the reads' transaction ends here: it held no row locks, but nothing written waits on it
    with watch.step("write daily"):
        daily = (
            update(pd)
            .where(
                pd.c.auction_house_id == auction_house_id,
                pd.c.item_id == bindparam("i"),
                pd.c.day == bindparam("d"),
            )
            .values(median=bindparam("m"), open=bindparam("o"), close=bindparam("c"))
        )
        # in key order, as every merge writes them, so two writers meet in one order
        for chunk in _chunks(sorted(daily_updates, key=lambda u: (u["i"], u["d"]))):
            conn.execute(daily, chunk)
            commit()
    with watch.step("write current"):
        current = (
            update(pc)
            .where(pc.c.auction_house_id == auction_house_id, pc.c.item_id == bindparam("b_item"))
            .values({column: bindparam(f"b_{column}") for column in _CURRENT[1:]})
        )
        for chunk in _chunks([{f"b_{k}": v for k, v in u.items()} for u in updates]):
            conn.execute(current, chunk)
            commit()

    changed = bool(daily_updates or updates)
    if changed:
        prices.bump_price_version(conn, auction_house_id)
    with watch.step("progress"):
        _set_progress(conn, auction_house_id, newest if newest is not None else 0, today)
    return HouseMerge(auction_house_id, changed, days=len(dirty), seconds=watch.seconds)


# rows written per transaction (`merge_house`)
WRITE_CHUNK = 1000


def _chunks(rows: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    for i in range(0, len(rows), WRITE_CHUNK):
        yield rows[i : i + WRITE_CHUNK]


# price_current's columns the merge keeps, after the item (in the order merge_house reads them)
_CURRENT = (
    "item",
    "median_7d",
    "avail_7d",
    "scans_7d",
    "sale_price",
    "sale_rate",
    "sold_pairs_7d",
    "ttl_hours",
    "sell_through",
    "stacks",
    "resolved_2d",
    "resolved_days",
    "gate",
)


def _progress(conn: Connection, auction_house_id: int) -> tuple[int, date] | None:
    """(the newest snapshot id merged, the day merged for) of the house; None before its first merge."""
    t = schema.merge_progress
    row = conn.execute(
        select(t.c.snapshot_id, t.c.merged_day).where(t.c.auction_house_id == auction_house_id)
    ).first()
    return None if row is None else (int(row.snapshot_id), row.merged_day)


def _set_progress(conn: Connection, auction_house_id: int, snapshot_id: int, today: date) -> None:
    db.upsert(
        conn,
        schema.merge_progress,
        [
            {
                "auction_house_id": auction_house_id,
                "snapshot_id": snapshot_id,
                "merged_day": today,
                "merged_at": db.utcnow(),
            }
        ],
        ["auction_house_id"],
    )


def _newest_snapshot(conn: Connection, auction_house_id: int) -> int | None:
    """The id of the house's newest accepted snapshot."""
    t = schema.price_snapshots
    found = conn.execute(
        select(func.max(t.c.id)).where(t.c.auction_house_id == auction_house_id, t.c.status == "accepted")
    ).scalar_one_or_none()
    return None if found is None else int(found)


def _dirty_days(
    conn: Connection, auction_house_id: int, merged: int | None, start: date, today: date
) -> set[date]:
    """The days of the window whose daily figures may have moved since snapshot `merged` was merged: those
    of the accepted snapshots since (an upload may carry a scan up to 30 days old), every day before the
    house's first merge (`merged` None) or after an Auctionator upload (it writes days of its history)."""
    window = {start + timedelta(days=n) for n in range((today - start).days + 1)}
    if merged is None:
        return window
    t = schema.price_snapshots
    dirty: set[date] = set()
    for source, scanned_at in conn.execute(
        select(t.c.source, t.c.scanned_at).where(
            t.c.auction_house_id == auction_house_id, t.c.status == "accepted", t.c.id > merged
        )
    ):
        if source == prices.AUCTIONATOR:
            return window
        dirty.add(db.utc(scanned_at).date())
    return dirty & window


def _stats(days: list[tuple[date, int, int | None]]) -> Stats:
    latest = sorted(days, reverse=True)[:SAMPLE_DAYS]
    if not latest:
        return None, None, None
    available = [a for _, _, a in latest if a is not None]
    return median([m for _, m, _ in latest]), median(available) if available else None, len(latest)


def _sales(conn: Connection, auction_house_id: int, today: date) -> dict[int, Sales]:
    """{item_id: (sale price, units sold a day, pairs of scans they sold in)} over the SALES_DAYS days up
    to `today`, for items that sold at all. The sale price is, by units, the middle of the days' average
    prices; None under MIN_SALES units."""
    t = schema.price_sales_daily
    rows = conn.execute(
        select(t.c.item_id, t.c.units, t.c.copper, t.c.pairs)
        .where(
            t.c.auction_house_id == auction_house_id,
            t.c.day > today - timedelta(days=SALES_DAYS),
            t.c.day <= today,
            t.c.units > 0,
        )
        .order_by(t.c.item_id, t.c.day)
    )
    days: dict[int, list[tuple[int, int]]] = defaultdict(list)  # (average price, units)
    pairs: dict[int, int] = defaultdict(int)
    for r in rows:
        days[r.item_id].append((r.copper // r.units, r.units))
        pairs[r.item_id] += r.pairs
    out: dict[int, Sales] = {}
    for item_id, sold in days.items():
        units = sum(u for _, u in sold)
        out[item_id] = (_middle(sold) if units >= MIN_SALES else None, units / SALES_DAYS, pairs[item_id])
    return out


def _hours(
    conn: Connection, auction_house_id: int, today: date, days: Set[date]
) -> dict[tuple[int, date], dict[int, prices.Hour]]:
    """{(item_id, day): {hour: Hour}} of the house's `price_hourly` rows of `days` (those it keeps)."""
    t = schema.price_hourly
    kept = sorted(d for d in days if today - timedelta(days=prices.HOURLY_DAYS) < d <= today)
    if not kept:
        return {}
    rows = conn.execute(
        select(t.c.item_id, t.c.day, t.c.hours).where(
            t.c.auction_house_id == auction_house_id, t.c.day.in_(kept)
        )
    )
    out = {}
    for r in rows:
        unpacked = prices.unpack_hours(r.hours)
        if unpacked:
            out[(r.item_id, r.day)] = unpacked
    return out


def _feed(conn: Connection, auction_house_id: int, today: date) -> dict[int, Feed]:
    """{item_id: Feed} from the ended auctions and the day's sales of the last FEED_DAYS days."""
    since = today - timedelta(days=FEED_DAYS)
    events: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    censored: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    stacks: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    hours = schema.auction_ends_hours
    for item_id, age_h, sold, unsold in conn.execute(
        select(hours.c.item_id, hours.c.age_h, func.sum(hours.c.sold), func.sum(hours.c.unsold))
        .where(hours.c.auction_house_id == auction_house_id, hours.c.day > since, hours.c.day <= today)
        .group_by(hours.c.item_id, hours.c.age_h)
    ):
        if sold:
            events[item_id][age_h] += int(sold)
        if unsold:
            censored[item_id][age_h] += int(unsold)
    by_stack = schema.auction_ends_stacks
    for item_id, stack, sold, expired in conn.execute(
        select(by_stack.c.item_id, by_stack.c.stack, func.sum(by_stack.c.sold), func.sum(by_stack.c.expired))
        .where(
            by_stack.c.auction_house_id == auction_house_id, by_stack.c.day > since, by_stack.c.day <= today
        )
        .group_by(by_stack.c.item_id, by_stack.c.stack)
    ):
        stacks[item_id][stack][0] += int(sold)
        stacks[item_id][stack][1] += int(expired)
    state = schema.auction_state
    body = conn.execute(
        select(state.c.body).where(state.c.auction_house_id == auction_house_id)
    ).scalar_one_or_none()
    if body is not None:
        for (item_id, age), n in snapshots.live_ages(snapshots.decode_state(body)).items():
            censored[item_id][age] += n

    sales = schema.price_sales_daily
    resolved: dict[int, dict[date, int]] = defaultdict(dict)
    through: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for r in conn.execute(
        select(sales).where(
            sales.c.auction_house_id == auction_house_id, sales.c.day > since, sales.c.day <= today
        )
    ):
        ended = r.auctions_sold + r.bid_sold + r.expired
        counted = ended + r.posted + r.relisted + r.ambiguous
        resolved[r.item_id][r.day] = ended if counted else r.units + r.cancelled
        through[r.item_id][0] += r.auctions_sold + r.bid_sold
        through[r.item_id][1] += r.expired

    launch = prices.in_launch(conn, auction_house_id, today)
    out: dict[int, Feed] = {}
    for item_id in set(events) | set(censored) | set(resolved):
        by_day = resolved.get(item_id, {})
        recent = by_day.get(today, 0) + by_day.get(today - timedelta(days=1), 0)
        days = sum(1 for n in by_day.values() if n >= RESOLVED_MIN)
        gate = "normal" if days >= NORMAL_DAYS else "launch" if launch and recent >= RESOLVED_MIN else None
        sold, expired = through.get(item_id, [0, 0])
        per_stack = stacks.get(item_id, {})
        out[item_id] = (
            snapshots.km_median(events.get(item_id, {}), censored.get(item_id, {})),
            snapshots.sell_through(sold, expired),
            ",".join(f"{k}:{v[0]}/{v[1]}" for k, v in sorted(per_stack.items())) or None,
            recent if by_day else None,
            days if by_day else None,
            gate,
        )
    return out


def _middle(priced: list[tuple[int, int]]) -> int:
    """The price of the middle unit of (price, units) pairs."""
    half = sum(u for _, u in priced) / 2
    seen = 0
    for price, units in sorted(priced):
        seen += units
        if seen >= half:
            return price
    raise ValueError("no units")


def _scan_samples(
    conn: Connection, auction_house_id: int, start: date, today: date, days: Set[date]
) -> dict[tuple[int, date], list[int]]:
    """{(item_id, day): prices} from the accepted snapshots scanned on `days` of the window."""
    snap, obs = schema.price_snapshots, schema.price_observations
    wanted = sorted(d for d in days if start <= d <= today)
    if not wanted:
        return {}
    # from the first such day to the end of the last: what falls between is passed over below
    since = datetime.combine(wanted[0], time(), db.utcnow().tzinfo)
    until = datetime.combine(wanted[-1] + timedelta(days=1), time(), db.utcnow().tzinfo)
    rows = conn.execute(
        select(
            obs.c.item_id,
            snap.c.scanned_at,
            func.coalesce(obs.c.market_price, obs.c.min_buyout).label("min_buyout"),
        )
        .join(snap, snap.c.id == obs.c.snapshot_id)
        .where(
            snap.c.auction_house_id == auction_house_id,
            snap.c.status == "accepted",
            snap.c.scanned_at >= since,
            snap.c.scanned_at < until,
        )
    )
    out: dict[tuple[int, date], list[int]] = defaultdict(list)
    for r in rows:
        day = db.utc(r.scanned_at).date()
        if day in days:
            out[(r.item_id, day)].append(int(r.min_buyout))
    return out


def observation_count(conn: Connection) -> int:
    """About how many rows `price_observations` has (`db.row_estimate`: the hourly merge never reads the
    table to count it): partition it by month once this passes PARTITION_AT."""
    return db.row_estimate(conn, schema.price_observations)

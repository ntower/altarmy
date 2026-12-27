"""The merge: pooled price statistics per auction house, run hourly (`altarmy-site merge`, a Cloud Run
job).

For every item with `price_daily` rows in the last LOOKBACK_DAYS days:

- `price_daily.median`: the median of that day's Auctionator low and high plus the price in every accepted
  snapshot scanned that (UTC) day, each clamped to the day's low..high.
- `price_current.median_7d`: the median of the item's daily medians on its latest SAMPLE_DAYS days with
  data (one sample per day, so a busy day doesn't outweigh the rest); `scans_7d` how many days that was.
  Latest days with data rather than the last 7 calendar days: one player scans every few days, and a lone
  overpriced listing must not be the only sample.

A snapshot's price is its market price where it has one (an Alt Army scan: the price a little way into
the listed units), else its minimum buyout.

- `price_current.sale_rate`: the units a day that sold over the last SALES_DAYS days
  (`price_sales_daily`, which Alt Army's scans fill); `sale_price`: by units, the middle price they sold
  for, once MIN_SALES sold.

From the hourly snapshots (`feed.py`), over the last FEED_DAYS days:

- `price_daily.open`/`close`: the market price in the day's first and last hour (`price_hourly`), whose
  market prices are also the day's samples where it has no observations (the snapshots write none).
- `resolved_2d`: the auctions that ended (sold, won or ran out, from `price_sales_daily`; for a day of
  addon scans alone, the units bought and cancelled) over today and yesterday. With the days of the window
  with RESOLVED_MIN of them they open the item's auction figures (`gate`): `normal` with NORMAL_DAYS such
  days, else `launch` in a house's first LAUNCH_DAYS days with RESOLVED_MIN over the two days.

Items without a day in the lookback get NULLs. A merge that changed anything bumps
`auction_houses.price_version`, which moves `store.market_stamp`, so every instance's cached market is
rebuilt.

The merge redoes only what moved (`merge_progress`: the newest accepted snapshot it covered and the day it
merged for). A house with no snapshot accepted since it was merged today is skipped; otherwise the daily
figures are recomputed only for the days the new snapshots were scanned on (every day of the window on its
first merge, after an Auctionator upload, which writes days of its history, and for a day with no median
yet). The 7-day columns are an item's earlier days (`Week`) and today (`Today`) put together (`finish`):
the day's first merge of a house reads every day of the windows and keeps the earlier days' part in
`merge_base`; the merges after it that day read today's rows alone, unless new snapshots fall on an earlier
day, which reads every day again. `run` commits as it goes, so a house's locks are held only briefly.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import Connection, bindparam, exc, func, select, update

from . import db, jobs, prices, schema, versions

SAMPLE_DAYS = 7  # the latest days with data that make an item's median
LOOKBACK_DAYS = 30  # how far back those days may be
SALES_DAYS = prices.SALES_DAYS  # the calendar days whose inferred sales count
MIN_SALES = prices.MIN_SALES  # fewer units sold than this say nothing of a price
# Past this many rows price_observations should be partitioned by month: the merge then logs a warning
# tagged PARTITION_ALERT, which a log-based alert policy posts to Discord (deploy/setup.sh `alerts`).
PARTITION_AT = 5_000_000
PARTITION_ALERT = "partition-observations"

FEED_DAYS = 7  # the days of ended auctions whose counts open the gate
RESOLVED_MIN = 20  # ended auctions in a day (or two, at launch) that open an item's auction figures
NORMAL_DAYS = 2  # ... on this many days of the last week
LAUNCH_DAYS = prices.LAUNCH_DAYS  # a house's first days, when two days with RESOLVED_MIN are enough

SalesDay = tuple[int, int]  # a day's average sale price and units sold
# median_7d, scans_7d, sale_price, sale_rate, sold_pairs_7d, resolved_2d, gate: price_current's merge columns
Current = tuple[int | None, int | None, int | None, float | None, int | None, int | None, str | None]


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
    full: bool = False  # the 7-day columns were worked out from every day, not from `merge_base` and today
    seconds: Mapping[str, float] = field(default_factory=dict, compare=False)  # per step (`jobs.Stopwatch`)
    error: str | None = None  # why it wasn't merged (a deadlock): done again in full next time


@dataclass
class Week:
    """What an item's days before today add to its 7-day columns (a `merge_base` row)."""

    medians: list[int] = field(default_factory=list)  # its latest daily medians, newest first
    sold: list[SalesDay] = field(default_factory=list)  # each day of the sales window it sold on
    pairs: int = 0  # the pairs of scans those sales were seen in
    sales_rows: bool = False  # any sales row in the feed's window
    busy_days: int = 0  # days with RESOLVED_MIN auctions ended
    yesterday: int = 0  # the auctions that ended the day before


@dataclass
class Today:
    """What an item's day being merged adds."""

    median: int | None = None
    sold: SalesDay | None = None
    pairs: int = 0
    sales_row: bool = False
    resolved: int = 0


def finish(week: Week, today: Today, launch: bool) -> Current:
    """The item's 7-day columns from its earlier days and today: whichever way they were read, so a merge
    from `merge_base` and one from every day agree."""
    latest = ([today.median] if today.median is not None else [])[:SAMPLE_DAYS] + week.medians
    latest = latest[:SAMPLE_DAYS]
    sold = week.sold + ([today.sold] if today.sold is not None else [])
    units = sum(u for _, u in sold)
    recent = today.resolved + week.yesterday
    days = week.busy_days + (today.resolved >= RESOLVED_MIN)
    rows = week.sales_rows or today.sales_row
    gate = "normal" if days >= NORMAL_DAYS else "launch" if launch and recent >= RESOLVED_MIN else None
    return (
        median(latest) if latest else None,
        len(latest) or None,
        (_middle(sold) if units >= MIN_SALES else None) if sold else None,
        units / SALES_DAYS if sold else None,
        week.pairs + today.pairs if sold else None,
        recent if rows else None,
        gate if rows else None,
    )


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
    """The hourly merge: every auction house of `game_version` (else of every version), each on a
    connection of its own committing as it goes (`merge_house`), so every house merged is kept whatever
    happens to the next."""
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


@dataclass(frozen=True)
class Progress:
    snapshot_id: int  # the newest accepted snapshot merged
    merged_day: date  # the day it was merged for
    base_day: date | None  # the day its `merge_base` rows were built for; None: they aren't whole


def merge_house(
    conn: Connection, auction_house_id: int, today: date, *, commit: Callable[[], None] | None = None
) -> HouseMerge:
    """Recompute the auction house's daily medians and 7-day columns, as far as anything new calls for:
    nothing when no snapshot was accepted since it was merged today; else the daily figures of the days the
    new snapshots fall on (`_dirty_days`) and the 7-day columns. Those come from today's rows and the
    house's `merge_base`, what its earlier days add, which the day's first merge builds from every day of
    the windows (as does any merge whose new snapshots fall on an earlier day: a late scan, an Auctionator
    upload), so within a day only that day's rows are read.

    Everything is read first; then the rows that moved are written `WRITE_CHUNK` at a time, `commit` called
    after each chunk (`run` commits; a caller owning the transaction passes none), so an upload to the house
    never waits on more than one chunk's locks; the progress row comes last, so a merge cut short is done
    again in full next time (its writes are what that merge writes anyway)."""
    commit = commit or (lambda: None)
    watch = jobs.Stopwatch()
    with watch.step("progress"):
        progress = _progress(conn, auction_house_id)
        newest = _newest_snapshot(conn, auction_house_id)
    if (
        progress is not None
        and progress.merged_day == today
        and (newest is None or newest <= progress.snapshot_id)
    ):
        return HouseMerge(auction_house_id, False, skipped=True, seconds=watch.seconds)
    start = today - timedelta(days=LOOKBACK_DAYS - 1)
    pd, pc = schema.price_daily, schema.price_current
    with watch.step("dirty"):
        dirty = _dirty_days(
            conn, auction_house_id, None if progress is None else progress.snapshot_id, start, today
        )
    full = progress is None or progress.base_day != today or any(d < today for d in dirty)
    first = start if full else today
    with watch.step("days"):
        # every day's stored median (only today's, from merge_base); then all of the days to recompute
        stored = conn.execute(
            select(pd.c.item_id, pd.c.day, pd.c.median).where(
                pd.c.auction_house_id == auction_house_id, pd.c.day >= first, pd.c.day <= today
            )
        ).all()
        # a day never merged (no median stored) is recomputed whatever said so
        dirty |= {r.day for r in stored if r.median is None}
        redo = conn.execute(
            select(pd.c.item_id, pd.c.day, pd.c.low, pd.c.high, pd.c.median, pd.c.open, pd.c.close).where(
                pd.c.auction_house_id == auction_house_id, pd.c.day.in_(sorted(dirty))
            )
        ).all()
    with watch.step("samples"):
        samples = _scan_samples(conn, auction_house_id, start, today, dirty)
    with watch.step("hours"):
        hours = _hours(conn, auction_house_id, today, dirty)
        for key, day_hours in hours.items():
            if key not in samples:
                samples[key] = [h.market for h in day_hours.values()]

    medians: dict[int, list[tuple[date, int]]] = defaultdict(list)  # per item, (day, daily median)
    for r in stored:
        if r.day not in dirty:
            medians[r.item_id].append((r.day, r.median))
    daily_updates = []
    for d in redo:
        clamped = [min(max(p, d.low), d.high) for p in samples.get((d.item_id, d.day), ())]
        m = median([d.low, d.high, *clamped])
        medians[d.item_id].append((d.day, m))
        slots = hours.get((d.item_id, d.day))
        opened, closed = (d.open, d.close)
        if slots:
            opened, closed = slots[min(slots)].market, slots[max(slots)].market
        if (m, opened, closed) != (d.median, d.open, d.close):
            daily_updates.append({"i": d.item_id, "d": d.day, "m": m, "o": opened, "c": closed})

    todays: dict[int, Today] = defaultdict(Today)
    weeks: dict[int, Week] = defaultdict(Week)
    for item_id, days in medians.items():
        for day, m in sorted(days, reverse=True):
            if day == today:
                todays[item_id].median = m
            elif len(weeks[item_id].medians) < SAMPLE_DAYS:
                weeks[item_id].medians.append(m)
    with watch.step("sales"):
        _sales_rows(conn, auction_house_id, today, full, todays, weeks)
    if not full:
        with watch.step("base"):
            weeks = _load_base(conn, auction_house_id)
    launch = prices.in_launch(conn, auction_house_id, today)
    updates = []  # one per item whatever moved, so a row is rewritten once
    with watch.step("current"):
        for r in conn.execute(
            select(pc.c.item_id, *(pc.c[c] for c in _CURRENT[1:]))
            .where(pc.c.auction_house_id == auction_house_id)
            .order_by(pc.c.item_id)  # the order every merge writes them in
        ):
            now = finish(weeks.get(r.item_id, NO_WEEK), todays.get(r.item_id, NO_DAY), launch)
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
    if full:
        with watch.step("write base"):
            _save_base(conn, auction_house_id, weeks, commit)

    changed = bool(daily_updates or updates)
    if changed:
        prices.bump_price_version(conn, auction_house_id)
    with watch.step("progress"):
        _set_progress(conn, auction_house_id, newest if newest is not None else 0, today, today)
    return HouseMerge(auction_house_id, changed, days=len(dirty), full=full, seconds=watch.seconds)


NO_WEEK = Week()
NO_DAY = Today()

# rows written per transaction (`merge_house`)
WRITE_CHUNK = 1000


def _chunks(rows: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    for i in range(0, len(rows), WRITE_CHUNK):
        yield rows[i : i + WRITE_CHUNK]


# price_current's columns the merge keeps, after the item (in the order `finish` gives them)
_CURRENT = (
    "item",
    "median_7d",
    "scans_7d",
    "sale_price",
    "sale_rate",
    "sold_pairs_7d",
    "resolved_2d",
    "gate",
)


def _sales_rows(
    conn: Connection,
    auction_house_id: int,
    today: date,
    full: bool,
    todays: dict[int, Today],
    weeks: dict[int, Week],
) -> None:
    """Add the house's `price_sales_daily` rows to `todays`, and with `full` its earlier days in the sales
    and feed windows to `weeks`."""
    t = schema.price_sales_daily
    back = max(SALES_DAYS, FEED_DAYS) if full else 1
    for r in conn.execute(
        select(t.c.item_id, t.c.day, t.c.units, t.c.copper, t.c.pairs, t.c.cancelled)
        .add_columns(t.c.auctions_sold, t.c.bid_sold, t.c.expired, t.c.posted, t.c.relisted, t.c.ambiguous)
        .where(
            t.c.auction_house_id == auction_house_id,
            t.c.day > today - timedelta(days=back),
            t.c.day <= today,
        )
    ):
        ended = r.auctions_sold + r.bid_sold + r.expired
        counted = ended + r.posted + r.relisted + r.ambiguous
        resolved = ended if counted else r.units + r.cancelled
        sold = (r.copper // r.units, r.units) if r.units > 0 else None
        if r.day == today:
            day = todays[r.item_id]
            day.sales_row, day.resolved, day.sold = True, resolved, sold
            day.pairs = r.pairs if sold else 0
            continue
        week = weeks[r.item_id]
        if sold is not None and r.day > today - timedelta(days=SALES_DAYS):
            week.sold.append(sold)
            week.pairs += r.pairs
        if r.day > today - timedelta(days=FEED_DAYS):
            week.sales_rows = True
            week.busy_days += resolved >= RESOLVED_MIN
            if r.day == today - timedelta(days=1):
                week.yesterday = resolved


def _load_base(conn: Connection, auction_house_id: int) -> dict[int, Week]:
    t = schema.merge_base
    return {
        r.item_id: Week(
            [int(m) for m in r.medians.split(",") if m],
            [_sales_day(s) for s in r.sold.split(",") if s],
            r.pairs,
            r.sales_rows,
            r.busy_days,
            r.yesterday,
        )
        for r in conn.execute(select(t).where(t.c.auction_house_id == auction_house_id))
    }


def _sales_day(text: str) -> SalesDay:
    price, _, units = text.partition("*")
    return int(price), int(units)


def _save_base(
    conn: Connection, auction_house_id: int, weeks: Mapping[int, Week], commit: Callable[[], None]
) -> None:
    """Replace the house's `merge_base` rows, said to be whole only once all are written (`base_day`)."""
    t, mp = schema.merge_base, schema.merge_progress
    conn.execute(update(mp).where(mp.c.auction_house_id == auction_house_id).values(base_day=None))
    conn.execute(t.delete().where(t.c.auction_house_id == auction_house_id))
    commit()
    rows = [
        {
            "auction_house_id": auction_house_id,
            "item_id": item_id,
            "medians": ",".join(map(str, w.medians)),
            "sold": ",".join(f"{p}*{u}" for p, u in w.sold),
            "pairs": w.pairs,
            "sales_rows": w.sales_rows,
            "busy_days": w.busy_days,
            "yesterday": w.yesterday,
        }
        for item_id, w in sorted(weeks.items())
        if w != NO_WEEK
    ]
    for chunk in _chunks(rows):
        conn.execute(t.insert(), chunk)
        commit()


def _progress(conn: Connection, auction_house_id: int) -> Progress | None:
    """How far the house's merges have got; None before its first."""
    t = schema.merge_progress
    row = conn.execute(
        select(t.c.snapshot_id, t.c.merged_day, t.c.base_day).where(t.c.auction_house_id == auction_house_id)
    ).first()
    return None if row is None else Progress(int(row.snapshot_id), row.merged_day, row.base_day)


def _set_progress(
    conn: Connection, auction_house_id: int, snapshot_id: int, today: date, base_day: date
) -> None:
    db.upsert(
        conn,
        schema.merge_progress,
        [
            {
                "auction_house_id": auction_house_id,
                "snapshot_id": snapshot_id,
                "merged_day": today,
                "merged_at": db.utcnow(),
                "base_day": base_day,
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

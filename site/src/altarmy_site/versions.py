"""The game versions the app supports: TBC Anniversary and WoW: Forever.

Alt Army runs on both clients and writes the same `AltArmy_TBC.lua` on each; only the WoW flavor folder
(`_anniversary_`, `_forever_` or the beta's `_classic_beta_`) tells them apart. Every version shares one
database, keyed by `key`.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

GameVersionKey = Literal["tbc", "forever"]
DATA_DIR = Path("data")
# Alt Army Sync bundles this module: it imports nothing of the package (tests/test_sync_imports.py)
AH_CUT = 0.05  # auction house cut taken from the sale price (deposit ignored)
MAIL_POSTAGE = 30  # copper per attached item


@dataclass(frozen=True)
class ProfessionRank:
    """A rank a profession trainer teaches: from `train_at` skill and character `level`, it lets the skill
    go up to `cap`."""

    name: str
    train_at: int
    level: int
    cap: int


# Vanilla's and TBC's ranks: each is taught 25 points before the one below it caps
PROFESSION_RANKS = (
    ProfessionRank("Apprentice", 1, 5, 75),
    ProfessionRank("Journeyman", 50, 10, 150),
    ProfessionRank("Expert", 125, 20, 225),
    ProfessionRank("Artisan", 200, 35, 300),
    ProfessionRank("Master", 275, 50, 375),
)


@dataclass(frozen=True)
class RealmSpec:
    """One of a version's fixed realms. Each has an Alliance and a Horde auction house (`FACTIONS`), whose
    rows `db.register_versions` creates. A realm name in an upload is this realm when it is `name` or one
    of `aliases` (`canonical_realm`), the names Blizzard and the client give it."""

    key: str  # americas-normal, europe-pvp, ...: stable, for paths
    label: str
    name: str  # the auction houses' realm
    aliases: tuple[str, ...] = ()
    open: bool = True  # False until the realm opens (Hardcore, a couple of months after launch)
    region: str = ""  # a `REGIONS` key, whose realm names it takes (`GameVersion.coalesced_realms`)
    ruleset: str = ""  # a `RULESETS` key
    # (faction, Blizzard auction house id) of the houses the hourly feed polls (`BLIZZARD_HOUSES`)
    blizzard_houses: tuple[tuple[str, int], ...] = ()

    @property
    def writ_houses(self) -> dict[str, int]:
        """Blizzard's house by faction, as the writ prices read them (`WRIT_HOUSES`); none without an API."""
        return dict(WRIT_HOUSES.get(self.ruleset, ())) if self.api_region else {}

    @property
    def houses_confirmed(self) -> bool:
        """Whether its houses are known to be its own, not just inferred (`CONFIRMED_HOUSES`)."""
        return (self.region, self.ruleset) in CONFIRMED_HOUSES

    @property
    def api_region(self) -> str:
        """The Battle.net API region its houses are served from ("us"), or "" for none."""
        return API_REGIONS.get(self.region, "")


# WoW: Forever's mega-server names its realms "<cluster> <region><shard> Realm <n> <ruleset>" ("CAMWOW US2
# Realm 3 PvE"); every realm of a region and ruleset is one, whatever its shard (the client says coalesced:
# party, mail, auction house; US2 and US3 play together)
COALESCED_REALM = re.compile(r"^(?P<group>.*?(?P<region>[A-Za-z]+))\d*\s+Realm\s+\d+\s+(?P<ruleset>\S+)$")
# Since Forever 1.60.1 (2026-11-20) the client names no realm, and the addon files characters and scans under
# their region and ruleset ("US PvE"), read from the game rules
REGION_RULESET = re.compile(r"^(?P<region>[A-Za-z]+)\s+(?P<ruleset>\S+)$")
# The WoW: Forever beta's realms ("Classic Beta PvE", "Classic Beta PvP 2", Auctionator's "ClassicBetaPvE"):
# the site keeps none of their characters or scans (`GameVersion.is_beta_realm`)
BETA_REALM = re.compile(r"beta", re.IGNORECASE)
# (key, label, the region codes realm names use): US, AU and EU seen (Oceania's AU realms play in Blizzard's
# US region, sharing its guilds and houses, and the addon names them "US"); Asia's codes are a guess
REGIONS = (
    ("americas", "Americas", ("US", "AU")),
    ("europe", "Europe", ("EU",)),
    ("asia", "Asia", ("KR", "TW", "CN", "AS")),
)
# (key, label, the words realm names end in, open): PvE is Normal; RP's and Hardcore's words are a guess
RULESETS = (
    ("normal", "Normal", ("PvE", "Normal"), True),
    ("pvp", "PvP", ("PvP",), True),
    ("rp", "RP", ("RP", "RPPvE", "Roleplay"), True),
    ("rppvp", "RP-PvP", ("RPPvP", "RP-PvP"), True),
    ("hardcore", "Hardcore", ("Hardcore", "HC"), False),
)


# The Battle.net API region (`dynamic-forever-<region>`) each `REGIONS` key's houses are served from
# (Korea and Taiwan are regions of the writ feed's alone: `WRIT_REALMS`)
API_REGIONS = {"americas": "us", "europe": "eu", "korea": "kr", "taiwan": "tw"}
# Which of Blizzard's Forever auction houses is which realm's, by (region, ruleset): (faction, house id).
# The API numbers a region's houses 110-125 in Alliance/Horde/Blackwater triples and lists all of them
# under every ruleset, never saying whose they are. Americas Normal is 111/114 (outof.games lists them),
# PvP the other large pair, 110/113 (inferred); RP and RP-PvP (119/120, 123/124, which is which unknown)
# and Europe wait for `altarmy-site feed-match` against a fresh scan. The Blackwater (neutral) house of a
# triple, 117 for Normal (outof.games) and 116 for PvP, is recorded under `NEUTRAL` for history alone.
BLIZZARD_HOUSES: dict[tuple[str, str], tuple[tuple[str, int], ...]] = {
    ("americas", "normal"): (("Alliance", 111), ("Horde", 114), ("Neutral", 117)),
    ("americas", "pvp"): (("Alliance", 110), ("Horde", 113), ("Neutral", 116)),
}
# Which houses are whose for the writ feed (`writfeed`), which keeps every other house's writ items alone, by
# ruleset. Blizzard numbers the houses alike in every region, but never says whose they are: the ids are
# umbralmarket.com's house list's, checked against players' scans (`CONFIRMED_HOUSES`). 112/115/118 were empty
# (Hardcore's, by auctionhouse.tk.gg). A wrong row only mislabels: the feed stores and archives by region and
# house id, so fixing it here is enough.
WRIT_HOUSES: dict[str, tuple[tuple[str, int], ...]] = {
    "normal": (("Alliance", 111), ("Horde", 114)),
    "pvp": (("Alliance", 110), ("Horde", 113)),
    "rp": (("Alliance", 119), ("Horde", 120)),
    "rppvp": (("Alliance", 123), ("Horde", 124)),
}
# The neutral (Blackwater) houses, which the writ feed passes over
NEUTRAL_HOUSES = frozenset({116, 117, 118, 121, 125})
# The (region, ruleset)s whose houses are known, not just inferred from the numbering. On 2026-12-14
# AHledger's price tables (players' addon scans, labelled by ruleset and faction) were held against every
# house of their region: how many of a scan's cheapest prices the house lists, to the copper. All 16 of the
# Americas and Europe fit their own house best, 14 at 56-96% with the next at most 9%; the two scans days old
# (Americas RP-PvP Horde, Europe RP Alliance) are settled by elimination. Korea PvP's Alliance fit at 95%; the
# rest of Korea follows from that (two Alliance houses in use) and the numbering. Taiwan had no scans: add it
# once one, or `altarmy-site feed-match`, has matched it.
CONFIRMED_HOUSES = frozenset(
    {(region, ruleset) for region in ("americas", "europe") for ruleset in WRIT_HOUSES}
    | {("korea", "normal"), ("korea", "pvp")}
)


def regional_realms() -> tuple[RealmSpec, ...]:
    """A fixed realm per region and ruleset ("Americas Normal"), the regions in `REGIONS`' order."""
    return tuple(
        RealmSpec(
            f"{region}-{ruleset}",
            f"{rlabel} {slabel}",
            f"{rlabel} {slabel}",
            open=is_open,
            region=region,
            ruleset=ruleset,
            blizzard_houses=BLIZZARD_HOUSES.get((region, ruleset), ()),
        )
        for region, rlabel, _ in REGIONS
        for ruleset, slabel, _, is_open in RULESETS
    )


# Realms only the writ prices offer (`writprices`), no fixed realms of the site's: Blizzard's API serves Korea
# and Taiwan apart, where the site has one Asia, and lists only these two rulesets there
WRIT_REALMS = tuple(
    RealmSpec(
        f"{region}-{ruleset}", f"{rlabel} {slabel}", f"{rlabel} {slabel}", region=region, ruleset=ruleset
    )
    for region, rlabel in (("korea", "Korea"), ("taiwan", "Taiwan"))
    for ruleset, slabel in (("normal", "Normal"), ("pvp", "PvP"))
)


FACTIONS = ("Alliance", "Horde")  # each fixed realm's auction houses; the neutral one is left out
# The faction the feed records a fixed realm's neutral (Blackwater) house under: collected for history, never
# offered (`prices.coverage` and `freshest_auction_house` leave it out, and nobody can select it)
NEUTRAL = "Neutral"


@dataclass(frozen=True)
class GameVersion:
    key: GameVersionKey
    label: str
    wago_product: str  # wago.tools product whose DB2 tables describe this client
    flavor_folders: tuple[str, ...]  # WoW install subfolders whose WTF holds this client's SavedVariables
    data_dir: Path  # hand-maintained CSVs: disenchant.csv, vendor_items.csv
    interface: int  # the client's interface number (## Interface in addon TOCs)
    max_level: int  # the level cap
    max_skill: int  # the highest profession skill rank
    ah_cut: float = AH_CUT
    # whether the version's disenchant table has been checked in game: until it is, a disenchant's sale is
    # never more than likely (`service.verdict`)
    disenchant_verified: bool = False
    mail_postage: int = MAIL_POSTAGE  # copper per attachment
    # Prices come from the Alt Army addon's full scans (and prices set by hand) alone: `prices.record_book`
    first_party_prices: bool = False
    # An item sells on the AH only once enough of its auctions have ended (`merge`'s gate,
    # `engine.Market.ah_open`); until then crafts sell to a vendor
    gated_prices: bool = False
    # the client numbers its containers as retail does (WoW: Forever's Enum.BagIndex: bags 0-5, bank tabs
    # 6-14), else as Classic (bags 0-4, the bank -1 and bank bags 5-11): where `altarmy` reads holdings
    retail_bags: bool = False
    # (standing, percent off) at a vendor for the buyer's standing with the vendor's faction (5 Friendly,
    # 6 Honored, 7 Revered, 8 Exalted; see `reputation`); standings not listed get nothing off
    reputation_discounts: tuple[tuple[int, int], ...] = ()
    # The hourly auction snapshots (`snapshots`): each time-left bucket's (more than, at most) seconds left,
    # Classic's (Forever's too: on 2026-11-19 its new auctions started in MEDIUM, LONG or VERY_LONG, those
    # posted in MEDIUM were gone within 2 hours and those posted in LONG moved to MEDIUM 6 hours later, in
    # 10 hourly snapshots of 4 houses); the durations an auction can be posted for, in hours;
    # and the longest gap between two snapshots that still tells what ended in between
    time_left_buckets: tuple[tuple[str, int, int], ...] = (
        ("SHORT", 0, 1800),
        ("MEDIUM", 1800, 7200),
        ("LONG", 7200, 28800),
        ("VERY_LONG", 28800, 86400),
    )
    auction_hours: tuple[int, ...] = (2, 8, 24)
    # What posting costs: this share of what a vendor pays for the stack, per 2 hours it is up (vanilla's,
    # until checked in game: 5% for 2 hours, 60% for 24)
    ah_deposit_rate: float = 0.05
    ah_min_deposit: int = 0  # copper: the least an auction's deposit is (Forever: 1s)
    snapshot_gap: int = 4500  # seconds: an hour and a quarter, so a late snapshot still follows
    # the fixed realms, whose auction houses always exist (empty: realms come from uploads, as on TBC)
    realms: tuple[RealmSpec, ...] = ()
    coalesced_realms: bool = False  # realm names are `COALESCED_REALM`'s, one realm per region and ruleset
    drops_beta_realms: bool = False  # uploads' characters and scans on a `BETA_REALM` are left out

    def ah_deposit(self, vendor_price: int, units: int, stack: int = 1, hours: int = 24) -> int:
        """What posting `units` in auctions of `stack` for `hours` costs: per auction `ah_deposit_rate`
        of what a vendor pays for its units per 2 hours, at least `ah_min_deposit` (estimated)."""
        stack = max(1, stack)

        def one(n: int) -> int:
            return max(self.ah_min_deposit, math.ceil(vendor_price * n * self.ah_deposit_rate * hours / 2))

        full, rest = divmod(units, stack)
        return full * one(stack) + (one(rest) if rest else 0)

    def canonical_realm(self, name: str) -> RealmSpec | None:
        """The fixed realm a realm name stands for (its name or an alias, ignoring case and spaces; with
        `coalesced_realms`, a `COALESCED_REALM` or `REGION_RULESET` name's region and ruleset)."""
        wanted = _squash(name)
        for spec in self.realms:
            if wanted in {_squash(n) for n in (spec.name, *spec.aliases)}:
                return spec
        coalesced = self._coalesced(name)
        if coalesced is None and self.coalesced_realms:
            coalesced = REGION_RULESET.match(name.strip())
        if coalesced is not None:
            region, ruleset = _region_of(coalesced["region"]), _ruleset_of(coalesced["ruleset"])
            for spec in self.realms:
                if (spec.region, spec.ruleset) == (region, ruleset) and region and ruleset:
                    return spec
        return None

    def is_beta_realm(self, name: str) -> bool:
        """Whether a realm name is one of the beta's, whose characters and scans the site leaves out."""
        return self.drops_beta_realms and BETA_REALM.search(name) is not None

    def realm_name(self, name: str) -> str:
        """The realm a realm name is one with, which characters are grouped by and whose auction houses
        price them: the fixed realm's name; else, for a coalesced realm of no fixed one, its group
        ("CAMWOW US PvE": the name without its shard and "Realm <n>"); else the name as it is."""
        spec = self.canonical_realm(name)
        if spec is not None:
            return spec.name
        coalesced = self._coalesced(name)
        return name if coalesced is None else f"{coalesced['group']} {coalesced['ruleset']}"

    def _coalesced(self, name: str) -> re.Match[str] | None:
        return COALESCED_REALM.match(name.strip()) if self.coalesced_realms else None

    @property
    def buckets(self) -> dict[str, tuple[int, int]]:
        """`time_left_buckets` by name, as `snapshots.diff` takes them."""
        return {name: (lo, hi) for name, lo, hi in self.time_left_buckets}

    @property
    def profession_ranks(self) -> tuple[ProfessionRank, ...]:
        """The profession ranks a trainer teaches here, up to `max_skill`."""
        return tuple(r for r in PROFESSION_RANKS if r.cap <= self.max_skill)

    def trainable_cap(self, level: int) -> int:
        """The highest skill a character of `level` can train a profession to: the cap of the highest rank
        whose level they have (`max_skill` when the level is unknown, 0)."""
        if level <= 0:
            return self.max_skill
        return max((r.cap for r in self.profession_ranks if r.level <= level), default=0)

    @property
    def disenchant_csv(self) -> Path:
        return self.data_dir / "disenchant.csv"

    @property
    def vendor_csv(self) -> Path:
        return self.data_dir / "vendor_items.csv"

    @property
    def vendor_recipes_csv(self) -> Path:
        """Recipe items vendors sell, limited stock included (Forever only: `vmangos.vendor_recipes`)."""
        return self.data_dir / "vendor_recipes.csv"

    @property
    def sources_csv(self) -> Path:
        """Where recipe items come from: vendors, drops, quests (Forever: `vmangos.recipe_item_sources`)."""
        return self.data_dir / "recipe_item_sources.csv"

    @property
    def vendor_overrides_csv(self) -> Path:
        """What vendors really pay or charge where the build's DB2 is wrong (written by hand: `ingest`)."""
        return self.data_dir / "vendor_overrides.csv"

    @property
    def vendor_offers_csv(self) -> Path:
        """Everything spawned vendors sell, limited stock included, with where they stand (Forever:
        `vmangos.vendor_offers`; Vendor runs)."""
        return self.data_dir / "vendor_offers.csv"

    @property
    def processing_csv(self) -> Path:
        """The recipes Process trade goods ranks, by group (written by hand: `processing`)."""
        return self.data_dir / "processing.csv"

    @property
    def trainer_costs_csv(self) -> Path:
        """What trainers charge to teach each spell (Forever: `vmangos.trainer_costs`)."""
        return self.data_dir / "trainer_costs.csv"

    @property
    def cities_dir(self) -> Path:
        """City presets for timing crafts (`timing.CityMap` JSON), from scripts/build_cities.py."""
        return self.data_dir / "cities"


VERSIONS: dict[str, GameVersion] = {
    "forever": GameVersion(
        key="forever",
        label="WoW: Forever",
        wago_product="wow_classic_beta",
        flavor_folders=("_forever_", "_classic_beta_"),
        data_dir=DATA_DIR / "forever",
        interface=16001,
        max_level=60,
        max_skill=300,
        first_party_prices=True,
        gated_prices=True,
        retail_bags=True,
        ah_min_deposit=100,
        reputation_discounts=((6, 10), (7, 10), (8, 10)),  # vanilla's: 10% from Honored, no more after
        realms=regional_realms(),
        coalesced_realms=True,
        drops_beta_realms=True,
    ),
    "tbc": GameVersion(
        key="tbc",
        label="TBC Anniversary",
        wago_product="wow_anniversary",
        flavor_folders=("_anniversary_",),
        data_dir=DATA_DIR / "tbc",
        interface=20506,
        max_level=70,
        max_skill=375,
    ),
}
DEFAULT_VERSION: GameVersionKey = "forever"


def get(key: str) -> GameVersion:
    """The version named `key`; ValueError listing the known ones otherwise."""
    try:
        return VERSIONS[key]
    except KeyError:
        raise ValueError(f"unknown game version {key!r}; expected one of {', '.join(VERSIONS)}") from None


def version_of_build(build: str) -> GameVersionKey:
    """Which version a DB2 build belongs to: 2.x is TBC, anything else (1.60.x) is Forever."""
    return "tbc" if build.startswith("2.") else "forever"


def _squash(name: str) -> str:
    return "".join(name.split()).lower()


def _region_of(code: str) -> str:
    return next((key for key, _, codes in REGIONS if code.upper() in codes), "")


def _ruleset_of(word: str) -> str:
    return next((key for key, _, words, _ in RULESETS if _squash(word) in {_squash(w) for w in words}), "")

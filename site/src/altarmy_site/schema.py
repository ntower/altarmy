"""The database schema as SQLAlchemy Core tables, shared by SQLite (development, tests) and Postgres.

Alembic migrations (`migrations/`) create it; a test checks they match. All money is integer copper. Game
data is keyed by `game_version`; prices by auction house, whose row carries the version. User state
(settings, characters, AH blocks) is keyed by `user_uid` and `game_version`.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    UniqueConstraint,
    false,
    true,
)

metadata = MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }
)

PRICE_SOURCES = ("auctionator", "ahledger", "altarmy", "ahdb", "blizzard_api", "csv", "manual")
TIERS = ("free", "linked")
UPLOAD_KINDS = ("altarmy", "auctionator")
UPLOAD_VIA = ("browser", "watcher", "paste")
UPLOAD_OUTCOMES = ("accepted", "rejected")
SNAPSHOT_STATUSES = ("accepted", "quarantined")
# The CLI jobs whose runs are recorded. ahledger is gone (`jobs.CADENCE` has the scheduled ones); its
# old runs stay.
JOBS = ("ingest", "merge", "prune", "ahledger", "feed")


def _version(primary_key: bool = True) -> Column[str]:
    return Column(
        "game_version", String(16), ForeignKey("game_versions.id"), primary_key=primary_key, nullable=False
    )


def _owner(primary_key: bool = True) -> Column[str]:
    return Column(
        "user_uid",
        String(128),
        ForeignKey("users.uid", ondelete="CASCADE"),
        primary_key=primary_key,
        nullable=False,
    )


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


# --- game data -------------------------------------------------------------------------------------
game_versions = Table(
    "game_versions",
    metadata,
    Column("id", String(16), primary_key=True),  # versions.GameVersion.key: tbc | forever
    Column("wago_product", String(64), nullable=False),
    Column("build", String(32)),  # the DB2 build loaded; NULL before the first game data download
    # game data loads so far (`db.set_build`): moves the cached markets' stamp even when the same build
    # is loaded again (ingest --force, a changed disenchant.csv)
    Column("loads", Integer, nullable=False, default=0, server_default="0"),
    # `ingest.fingerprint` of the load: the ingest code and hand-maintained CSVs that made the game data, so
    # `ingest --only-if-new` reloads the same build when they changed; NULL before revision 0020's first load
    Column("ingest_fingerprint", String(64)),
    Column("interface", Integer),  # client interface number, e.g. 20506
)

items = Table(
    "items",
    metadata,
    _version(),
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("name", Text, nullable=False),
    Column("quality", Integer, nullable=False, default=1),  # 0 poor, 1 common, 2 uncommon, 3 rare, 4 epic
    Column("item_level", Integer, nullable=False, default=0),
    Column("required_level", Integer, nullable=False, default=0),
    Column("class_id", Integer, nullable=False, default=0),  # 2 weapon, 4 armor, ...
    Column("subclass_id", Integer, nullable=False, default=0),
    Column("sell_price", Integer, nullable=False, default=0),  # vendor buys from you
    Column("buy_price", Integer, nullable=False, default=0),  # per buy_count units, if a vendor sells it
    Column("bonding", Integer, nullable=False, default=0),  # 1 on pickup, 2 on equip, 3 on use, 4 quest
    Column("inventory_type", Integer, nullable=False, default=0),  # equip slot: 5 chest, 13 one-hand, ...
    Column("item_delay", Integer, nullable=False, default=0),  # weapon speed, ms
    Column("container_slots", Integer, nullable=False, default=0),
    Column("subclass_name", Text),  # ItemSubClass display name, e.g. Cloth, Sword
    Column("required_skill", Text),  # skill line name, e.g. Engineering
    Column("required_skill_rank", Integer, nullable=False, default=0),
    Column("description", Text),  # flavor text
    Column("icon", Text),  # icon file name, lowercase, without extension
    Column("buy_count", Integer, nullable=False, default=1),  # vendors sell stacks of this many
    Column("stack_size", Integer, nullable=False, default=1),  # units per stack (one mail attachment)
    # Tooltip numbers and lines computed at ingest (itemstats.py); 0 / "[]" in databases from before them
    Column("armor", Integer, nullable=False, default=0, server_default="0"),
    Column("dmg_min", Integer, nullable=False, default=0, server_default="0"),
    Column("dmg_max", Integer, nullable=False, default=0, server_default="0"),
    Column("dps", Float, nullable=False, default=0.0, server_default="0"),
    Column("stats", Text, nullable=False, default="[]", server_default="[]"),  # JSON list of white lines
    Column("effects", Text, nullable=False, default="[]", server_default="[]"),  # JSON [{trigger, text}]
    # False when ItemSparse flags it NO_DISENCHANT (Enchanting's wands, PvP rank gear); true in old databases
    Column("disenchantable", Boolean, nullable=False, default=True, server_default=true()),
    # its sell_price (and maybe buy_price) is a hand-written override of DB2's (`ingest.vendor_overrides`)
    Column("sell_price_overridden", Boolean, nullable=False, default=False, server_default=false()),
    Index(None, "game_version", "name"),
)

recipes = Table(
    "recipes",
    metadata,
    _version(),
    # SkillLineAbility.ID; a conversion's is ingest.CONVERSION_ID_BASE + its spell id
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("spell_id", Integer, nullable=False),
    Column("name", Text, nullable=False),
    # "craft": a profession recipe; "convert": an item's Use spell turning enchanting materials into
    # others (3 lesser essences into a greater and back), skill line 0 and skill name ""; "enchant": a
    # profession's spell enchanting an item, which makes none (`output_item_id` 0)
    Column("kind", Text, nullable=False, default="craft", server_default="craft"),
    Column("skill_line", Integer, nullable=False),
    Column("skill_name", Text, nullable=False),
    Column("min_skill", Integer, nullable=False, default=0),
    Column("trivial_low", Integer, nullable=False, default=0),  # yellow -> green threshold
    Column("trivial_high", Integer, nullable=False, default=0),  # green -> grey threshold
    Column("output_item_id", Integer, nullable=False),
    Column("output_count", Integer, nullable=False, default=1),
    # SpellMisc.CastingTimeIndex -> SpellCastTimes.Base: one cast, ms; 0 if instant or unknown
    Column("cast_time_ms", Integer, nullable=False, default=0, server_default="0"),
    # the object it is cast at (SpellCastingRequirements.RequiresSpellFocus's SpellFocusObject name as
    # `timing.station_kind` spells it: anvil, cooking_fire, spinning_wheel, ...); "" for none
    Column("station", Text, nullable=False, default="", server_default=""),
    # ItemSparse.RequiredSkillRank of the recipe item teaching it (the lowest, if several do); else the
    # skill the trainer asks for (the version's trainer_costs.csv), 1 for a recipe that comes with the
    # profession (SkillLineAbility.AcquireMethod 1); 0 if nothing says (DB2 doesn't, for trainers')
    Column("learn_skill", Integer, nullable=False, default=0, server_default="0"),
    # what teaches it (`engine.Source`): "recipe" a recipe item that can be traded, "bop" only recipe
    # items that bind on pickup, "trainer" no item (a profession trainer)
    Column("source", Text, nullable=False, default="trainer", server_default="trainer"),
    # copper the cheapest trainer asks to teach it (the version's trainer_costs.csv); 0 if none does or
    # nothing says (revision 0024)
    Column("train_cost", Integer, nullable=False, default=0, server_default="0"),
    # skill points a craft gives while it can (SkillLineAbility.NumSkillUps): 0 when DB2 says none, or for a
    # craft or enchant with no thresholds at all, which the game shows grey (revision 0025)
    Column("num_skill_ups", Integer, nullable=False, default=1, server_default="1"),
    # the spell's cooldown, ms: the longer of SpellCooldowns' RecoveryTime and CategoryRecoveryTime, the
    # normal difficulty's row first; 0 for none (revision 0025)
    Column("cooldown_ms", Integer, nullable=False, default=0, server_default="0"),
)

recipe_reagents = Table(
    "recipe_reagents",
    metadata,
    _version(),
    Column("recipe_id", Integer, primary_key=True, autoincrement=False),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
    Column("count", Integer, nullable=False),
    Column(
        "slot", Integer, nullable=False
    ),  # position in SpellReagents (0..7): the order a recipe lists them
    ForeignKeyConstraint(
        ["game_version", "recipe_id"], ["recipes.game_version", "recipes.id"], ondelete="CASCADE"
    ),
)

# Disenchant results are server-side loot data, NOT in DB2. Seeded from data/<version>/disenchant.csv.
disenchant = Table(
    "disenchant",
    metadata,
    Column("id", Integer, primary_key=True),
    _version(primary_key=False),
    Column("item_class", Integer, nullable=False),
    Column("quality", Integer, nullable=False),
    Column("min_ilvl", Integer, nullable=False),
    Column("max_ilvl", Integer, nullable=False),
    Column("result_item_id", Integer, nullable=False),
    Column("chance", Float, nullable=False),  # 0..1 per disenchant
    Column("min_count", Integer, nullable=False),
    Column("max_count", Integer, nullable=False),
    Index(None, "game_version"),
)

# Which items vendors sell (unlimited stock) is server-side data, NOT in DB2. Seeded from
# data/<version>/vendor_items.csv; the price is items.buy_price / buy_count.
vendor_items = Table(
    "vendor_items",
    metadata,
    _version(),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
)

# The items teaching each recipe's spell (DB2 ItemEffect, trigger 6), for saying where to get a recipe.
recipe_items = Table(
    "recipe_items",
    metadata,
    _version(),
    Column("spell_id", Integer, primary_key=True, autoincrement=False),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
)

# Where recipe items come from (vendors, drops, quests) is server-side data, NOT in DB2. Seeded from
# data/<version>/recipe_item_sources.csv (`vmangos.recipe_item_sources`: vanilla's world, so Forever's own
# recipe items have none); `seq` keeps the file's order.
item_sources = Table(
    "item_sources",
    metadata,
    _version(),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
    Column("seq", Integer, primary_key=True, autoincrement=False),
    Column("kind", Text, nullable=False),  # vendor | drop | object | container | world_drop | quest | more
    Column("name", Text, nullable=False),  # the NPC, object, container item or quest; "" for world_drop/more
    Column("zone", Text, nullable=False),  # "" if unknown
    Column("side", Text, nullable=False),  # alliance | horde | "" (both)
    Column("chance", Float, nullable=False),  # drop chance, percent; 0 if not a drop
    Column("count", Integer, nullable=False),  # world_drop: creatures dropping it; more: other sources
    Column("levels", Text, nullable=False),  # world_drop/quest: level range ("30-40"); "" otherwise
    Column("limited", Boolean, nullable=False),  # vendor: limited stock
    # vendor: the zone map it stands on (AreaTable id: frontend/public/maps/<area>.jpg), 0 if none, and
    # where on it (percent)
    Column("area", Integer, nullable=False, default=0, server_default="0"),
    Column("map_x", Float, nullable=False, default=0.0, server_default="0"),
    Column("map_y", Float, nullable=False, default=0.0, server_default="0"),
)

# --- users and their state ------------------------------------------------------------------------
# Firebase uids ("local" too: the single user of the removed local mode, created by revision 0002). The
# tier is the one the user's last token carried.
users = Table(
    "users",
    metadata,
    Column("uid", String(128), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("linked_at", DateTime(timezone=True)),  # first seen with a linked (non-anonymous) account
    Column("tier", String(16), nullable=False),
    Column("trust_score", Float, nullable=False, default=1.0, server_default="1"),  # used from Phase 6
    CheckConstraint(f"tier IN ({_in(TIERS)})", name="tier"),
)

user_settings = Table(
    "user_settings",
    metadata,
    _owner(),
    _version(),
    Column("selected_realm", Text),  # whose characters count, with selected_faction; NULL: the largest group
    Column("selected_faction", String(16)),
    # bumped whenever the user's characters or prices were re-imported, so the front end refetches
    Column("data_version", Integer, nullable=False, default=0, server_default="0"),
    Column("time_city", Text),  # the city preset profit per hour is timed in; NULL: the faction's default
    Column("time_config", Text),  # JSON: the user's timing.TimeConfig overrides; NULL: the defaults
)

# Unused since local mode was removed (2026-09): kept one release so the previous release's instances,
# still serving while a deploy rolls out, can read it; the next revision drops it.
local_sync = Table(
    "local_sync",
    metadata,
    _owner(),
    _version(),
    Column("altarmy_path", Text),
    Column("altarmy_mtime", BigInteger),  # ns
    Column("altarmy_synced", DateTime(timezone=True)),
    Column("auctionator_path", Text),
    Column("auctionator_mtime", BigInteger),
    Column(
        "auctionator_synced", DateTime(timezone=True)
    ),  # set even when the scan had no prices for the realm
    Column("auctionator_realm", Text),  # Auctionator's key for the selection; "" if it has none
    Column("auctionator_for", Text),  # the selection the prices were recorded for: realm, a tab, faction
)

# How many times a recipe's steps were copied at an auction house, per hour (never by whom): Craft and sell
# divides what it says to post among them, so a list many follow doesn't flood its own market.
copy_counts = Table(
    "copy_counts",
    metadata,
    Column(
        "auction_house_id", Integer, ForeignKey("auction_houses.id", ondelete="CASCADE"), primary_key=True
    ),
    Column("recipe_id", Integer, primary_key=True, autoincrement=False),
    Column("hour", DateTime(timezone=True), primary_key=True),  # the hour's start, UTC
    Column("copies", Integer, nullable=False),
)

# Characters from the Alt Army addon's SavedVariables, each WoW account's replaced by its every upload.
characters = Table(
    "characters",
    metadata,
    Column("id", Integer, primary_key=True),
    _owner(primary_key=False),
    _version(primary_key=False),
    Column("realm", Text, nullable=False),
    Column("name", Text, nullable=False),
    # the WoW account they were uploaded from (the addon's `accountId`); None before the addon named it
    Column("source", String(64)),
    Column("faction", String(16), nullable=False),  # Horde | Alliance | "" (never scanned)
    Column("class_file", String(32), nullable=False),  # e.g. PALADIN
    Column("level", Integer, nullable=False),
    # when the addon last scanned their bags and bank (the game server's Unix time); None if it didn't say
    Column("bags_at", BigInteger),
    Column("bank_at", BigInteger),
    UniqueConstraint("user_uid", "game_version", "realm", "name"),
)

character_professions = Table(
    "character_professions",
    metadata,
    Column("character_id", Integer, ForeignKey("characters.id", ondelete="CASCADE"), primary_key=True),
    Column("skill_name", String(64), primary_key=True),
    Column("rank", Integer, nullable=False),
    Column("max_rank", Integer, nullable=False),
)

character_recipes = Table(
    "character_recipes",
    metadata,
    Column("character_id", Integer, ForeignKey("characters.id", ondelete="CASCADE"), primary_key=True),
    Column("skill_name", String(64), primary_key=True),
    Column("spell_id", Integer, primary_key=True, autoincrement=False),  # matches recipes.spell_id
)

# Legacy talents (WoW: Forever) by their spell id; `talents.py` says which change profits.
character_talents = Table(
    "character_talents",
    metadata,
    Column("character_id", Integer, ForeignKey("characters.id", ondelete="CASCADE"), primary_key=True),
    Column("spell_id", Integer, primary_key=True, autoincrement=False),
    Column("rank", Integer, nullable=False),
)

# Standings with the city factions (`reputation.CITY_FACTIONS`), which discount their vendors' prices.
character_reputations = Table(
    "character_reputations",
    metadata,
    Column("character_id", Integer, ForeignKey("characters.id", ondelete="CASCADE"), primary_key=True),
    Column("faction_id", Integer, primary_key=True, autoincrement=False),  # DB2 Faction
    Column("standing", Integer, nullable=False),  # 1 Hated .. 8 Exalted
)

# What a character holds in their bags and bank (`altarmy.Holding`): What I hold.
character_items = Table(
    "character_items",
    metadata,
    Column("character_id", Integer, ForeignKey("characters.id", ondelete="CASCADE"), primary_key=True),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
    Column("place", String(8), primary_key=True),  # bags | bank
    Column("bound", Boolean, primary_key=True),
    Column("count", Integer, nullable=False),
)

# Items the user keeps whatever they would sell for: What I hold never says to sell them. Ingest leaves them
# alone.
kept_items = Table(
    "kept_items",
    metadata,
    _owner(),
    _version(),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
    Column("added_at", DateTime(timezone=True), nullable=False),
)

# Items the user never wants sold on the AH (only vendor or disenchant). Ingest leaves them alone.
ah_blocked = Table(
    "ah_blocked",
    metadata,
    _owner(),
    _version(),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
    Column("added_at", DateTime(timezone=True), nullable=False),
)

# Recipes the user marked as favorites: listed first in their searches. Ingest leaves them alone.
favorite_recipes = Table(
    "favorite_recipes",
    metadata,
    _owner(),
    _version(),
    Column("recipe_id", Integer, primary_key=True, autoincrement=False),
    Column("added_at", DateTime(timezone=True), nullable=False),
)

# Every addon file a user uploaded (the file itself is never stored), for their history and rate limit.
uploads = Table(
    "uploads",
    metadata,
    Column("id", Integer, primary_key=True),
    _owner(primary_key=False),
    _version(primary_key=False),
    Column("kind", String(16), nullable=False),
    Column("via", String(16), nullable=False),
    Column("size", Integer, nullable=False),  # bytes, decompressed
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("outcome", String(16), nullable=False),
    Column("detail", Text, nullable=False),  # what it imported, or why it was rejected
    CheckConstraint(f"kind IN ({_in(UPLOAD_KINDS)})", name="kind"),
    CheckConstraint(f"via IN ({_in(UPLOAD_VIA)})", name="via"),
    CheckConstraint(f"outcome IN ({_in(UPLOAD_OUTCOMES)})", name="outcome"),
    Index(None, "user_uid", "received_at"),
)

# Keys the CLI watcher uploads with. Only a hash is kept; the key is shown once when it is made.
# Unused since API keys were removed; dropped with local_sync in the next revision, once the release
# without them is deployed (the previous one still reads it while a deploy rolls out).
api_keys = Table(
    "api_keys",
    metadata,
    Column("id", Integer, primary_key=True),
    _owner(primary_key=False),
    Column("key_hash", String(64), nullable=False, unique=True),  # SHA-256 hex
    Column("prefix", String(16), nullable=False),  # the key's start, to tell keys apart
    Column("label", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("last_used_at", DateTime(timezone=True)),
)

# --- prices ----------------------------------------------------------------------------------------
# What a vendor paid and charged for an item in each build loaded, a row where either moved (`ingest`):
# the Admin page's vendor price suspects compare snapshots with the price in force when they were taken.
vendor_price_history = Table(
    "vendor_price_history",
    metadata,
    _version(),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
    Column("build", String(32), primary_key=True),
    Column("loaded_at", DateTime(timezone=True), nullable=False),
    Column("sell_price", Integer, nullable=False),
    Column("buy_price", Integer, nullable=False),
)

# One auction house per (version, realm, faction); faction "" is an auction house both factions share.
auction_houses = Table(
    "auction_houses",
    metadata,
    Column("id", Integer, primary_key=True),
    _version(primary_key=False),
    Column("realm", String(64), nullable=False),  # "" for the unnamed auction house (no realm selected)
    Column("faction", String(16), nullable=False),
    Column("region", String(16)),  # informational: us, eu, test, ...
    # bumped by each merge that changed price_current's 7-day columns, so cached markets notice
    Column("price_version", Integer, nullable=False, default=0, server_default="0"),
    UniqueConstraint("game_version", "realm", "faction"),
)

# Other names for an auction house: Auctionator's realm key, later addon realm names and Blizzard ids.
realm_aliases = Table(
    "realm_aliases",
    metadata,
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("kind", String(16), primary_key=True),  # auctionator
    Column("value", String(128), primary_key=True),
    Index(None, "kind", "value"),
)

price_snapshots = Table(
    "price_snapshots",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("source", String(16), nullable=False),
    # who sent it (a users.uid). No foreign key: adding one makes SQLite rebuild this table, whose drop
    # would cascade into price_observations.
    Column("uploader_uid", String(128)),
    Column("scanned_at", DateTime(timezone=True), nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("item_count", Integer, nullable=False),  # items in the scan (observations hold only news)
    Column("status", String(16), nullable=False, default="accepted"),
    Column("build", String(32)),  # the game build it was taken under (revision 0026); NULL: unknown
    CheckConstraint(f"source IN ({_in(PRICE_SOURCES)})", name="source"),
    CheckConstraint(f"status IN ({_in(SNAPSHOT_STATUSES)})", name="status"),
    # a house's newest (`store.market_stamp`, every page's stamp check) and first or recent ones (revision
    # 0032), without reading the house's whole history
    Index(None, "auction_house_id", "status", "id"),
    Index(None, "auction_house_id", "status", "scanned_at"),
)

# A snapshot's full scan (revision 0032), kept until the archive has it (`archive`, `prices.prune`): an
# Alt Army scan's ladders (`book`) or a feed snapshot's auctions (`auctions`), gzipped text (`archive`'s
# `encode_book`, `encode_auctions`). Quarantined snapshots keep theirs too.
SNAPSHOT_BODY_FORMATS = ("book", "auctions")
snapshot_bodies = Table(
    "snapshot_bodies",
    metadata,
    Column(
        "snapshot_id",
        Integer,
        ForeignKey("price_snapshots.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    ),
    Column("format", String(16), nullable=False),
    Column("body", LargeBinary, nullable=False),
    CheckConstraint(f"format IN ({_in(SNAPSHOT_BODY_FORMATS)})", name="format"),
)

# How far the long-term archive (`archive`) has written (revision 0032): every UTC day up to `through`
# is in it, so `prices.prune` may drop it. One row, name "days".
archive_progress = Table(
    "archive_progress",
    metadata,
    Column("name", String(32), primary_key=True),
    Column("through", Date, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

# How far the merge (`merge.py`) has got with each auction house: the newest accepted snapshot it covered
# and the day it merged for, so an hour with nothing new skips the house and a merge recomputes only the
# days new snapshots fall on (revision 0039).
merge_progress = Table(
    "merge_progress",
    metadata,
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    ),
    Column("snapshot_id", Integer, nullable=False),  # no key: snapshots are pruned
    Column("merged_day", Date, nullable=False),
    Column("merged_at", DateTime(timezone=True), nullable=False),
)

# Prices a snapshot added: only items whose price or last-seen day moved. Pruned after KEEP_DAYS once
# archived (`prices.prune`).
price_observations = Table(
    "price_observations",
    metadata,
    Column(
        "snapshot_id",
        Integer,
        ForeignKey("price_snapshots.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
    Column("min_buyout", BigInteger, nullable=False),
    Column("quantity", Integer),
    Column("listings", Integer),
    # a price feed's cap, unused since AHledger went (revision 0014); dropped by the next revision
    Column("sell_cap", BigInteger),
    # an Alt Army scan's: the unit price a little way into the listed units (`book.market_price`)
    Column("market_price", BigInteger),
    Index(None, "item_id"),
)

# What the engine prices with: the newest observation per auction house and item.
price_current = Table(
    "price_current",
    metadata,
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("item_id", Integer, primary_key=True, autoincrement=False),
    Column("price", BigInteger, nullable=False),
    Column("seen_at", DateTime(timezone=True), nullable=False),
    Column("snapshot_id", Integer, ForeignKey("price_snapshots.id"), nullable=False, index=True),
    Column("median_7d", BigInteger),  # filled by the Phase 6 merge job
    Column("avail_7d", Integer),
    Column("scans_7d", Integer),
    Column("sell_cap", BigInteger),  # unused since revision 0014; dropped by the next revision
    Column("quantity", Integer),  # units listed at the newest sighting; NULL: unknown
    # From Alt Army's full scans (`prices.record_book`); NULL for prices from any other source.
    Column("ladder", Text),  # the units listed at each price (`book.encode`); "" when none are
    Column("listed", Boolean),  # False: the newest complete scan had none (price is the last one seen)
    Column("market_price", BigInteger),  # `book.market_price` of the ladder; the last one when unlisted
    Column("sale_price", BigInteger),  # what units sold for over the last week (the merge); NULL: too few
    Column("sale_rate", Float),  # units sold a day over the last week (the merge)
    Column("sold_pairs_7d", Integer),  # the pairs of scans those sales were seen in (the merge); NULL: none
    # Revision 0027. The time-weighted market price over 24 and 72 hours, kept up by every scan and
    # snapshot (`prices.ewma`), and when it was last moved
    Column("ewma_24h", BigInteger),
    Column("ewma_72h", BigInteger),
    Column("ewma_at", DateTime(timezone=True)),
    # From the hourly snapshots (the merge): the hours by which half the auctions sell (`ttl_hours`), the
    # share that sold rather than ran out (`sell_through`), per stack size `stack:sold/expired,...`
    # (`stacks`), and the auctions that ended (sold, won or ran out) over the last two days and the days
    # of the last week with RESOLVED_MIN of them: what opens the item's auction figures (`gate`: normal,
    # launch; NULL: not yet)
    Column("ttl_hours", Float),
    Column("sell_through", Float),
    Column("stacks", Text),
    Column("resolved_2d", Integer),
    Column("resolved_days", Integer),
    Column("gate", String(8)),
)

# The last price table AHledger served per market. Unused since revision 0014, which emptied it; dropped
# by the next revision.
feed_tables = Table(
    "feed_tables",
    metadata,
    Column("source", String(16), primary_key=True),
    Column("market", String(64), primary_key=True),
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("scanned_at", DateTime(timezone=True), nullable=False),  # the table's own time
    Column("stamped_at", DateTime(timezone=True), nullable=False),  # the seen_at its rows were recorded at
    Column("fetched_at", DateTime(timezone=True), nullable=False),
    Column("body", Text, nullable=False),  # the table as served
)

# One row per auction house, item and day, for charts and stale checks.
price_daily = Table(
    "price_daily",
    metadata,
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("item_id", Integer, nullable=False),
    Column("day", Date, nullable=False),
    Column("low", BigInteger, nullable=False),
    Column("median", BigInteger),  # filled by the Phase 6 aggregation
    Column("high", BigInteger, nullable=False),
    Column("available", Integer),  # most seen that day
    Column("open", BigInteger),  # the market price in the day's first and last hour (revision 0026)
    Column("close", BigInteger),
    PrimaryKeyConstraint("auction_house_id", "item_id", "day"),
    Index(None, "auction_house_id", "day"),  # a house's recent days (revision 0032)
)

# Each item's price per hour of a day, from every scan and snapshot: `h:low*market*units*auctions` entries
# appended as they come, the last of an hour winning (`prices.record_hours`, `unpack_hours`; rows from before
# begin with 24 slots by hour). Kept 14 days; the merge rolls it into price_daily.
price_hourly = Table(
    "price_hourly",
    metadata,
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("item_id", Integer, nullable=False),
    Column("day", Date, nullable=False),
    Column("hours", Text, nullable=False),
    PrimaryKeyConstraint("auction_house_id", "item_id", "day"),
)

# The auctions live on a house after its newest hourly snapshot (`snapshots.encode_state`, gzipped), what
# the next snapshot is told apart against. One row per house.
auction_state = Table(
    "auction_state",
    metadata,
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    ),
    Column("snapshot_id", Integer),  # the price_snapshots row it is from (no key: snapshots are pruned)
    Column("t", DateTime(timezone=True), nullable=False),
    Column("auctions", Integer, nullable=False),
    Column("body", LargeBinary, nullable=False),
)

# The writ feed (`writfeed`): the writ items' ladders in the newest snapshot of each of Blizzard's houses the
# site doesn't process in full. One row per house, replaced by each snapshot, so it never grows; keyed by
# Blizzard's own region and house id, since whose a house is may be a guess (`versions.WRIT_HOUSES`).
writ_houses = Table(
    "writ_houses",
    metadata,
    Column("game_version", String(16), nullable=False),
    Column("api_region", String(8), nullable=False),  # us, eu, kr, tw
    Column("house_id", Integer, nullable=False),
    Column("name", String(64), nullable=False),  # as the API names it: "Horde Auction House"
    Column(
        "gathered_at", DateTime(timezone=True), nullable=False
    ),  # when the auctions were gathered (Last-Modified)
    Column("auctions", Integer, nullable=False),  # in the whole snapshot, to tell one cut short
    Column("body", LargeBinary, nullable=False),  # `item:ladder` lines, gzipped (`writfeed.encode`)
    PrimaryKeyConstraint("game_version", "api_region", "house_id"),
)

# The auctions that ended between hourly snapshots with a known age, per house, UTC day and item, counted two
# ways (`snapshots.end_counts`; revision 0037 split them from one table by stack and hours up, which made
# a row of nearly every auction): what time to sell and sell-through by stack are worked out from. Kept
# `prices.ENDS_DAYS`. By whole hours up: sold (bought out or won by a bid) and unsold (ran out, pulled or
# relisted; an ambiguous end counts neither way).
auction_ends_hours = Table(
    "auction_ends_hours",
    metadata,
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("day", Date, nullable=False),
    Column("item_id", Integer, nullable=False),
    Column("age_h", Integer, nullable=False),
    Column("sold", Integer, nullable=False),
    Column("unsold", Integer, nullable=False),
    PrimaryKeyConstraint("auction_house_id", "day", "item_id", "age_h"),
)

# ... and by stack size: sold and expired (ran out)
auction_ends_stacks = Table(
    "auction_ends_stacks",
    metadata,
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("day", Date, nullable=False),
    Column("item_id", Integer, nullable=False),
    Column("stack", Integer, nullable=False),
    Column("sold", Integer, nullable=False),
    Column("expired", Integer, nullable=False),
    PrimaryKeyConstraint("auction_house_id", "day", "item_id", "stack"),
)

# What sold, inferred from the units gone off the cheap end between two Alt Army scans
# (`book.sold_between`), per auction house, item and UTC day.
price_sales_daily = Table(
    "price_sales_daily",
    metadata,
    Column(
        "auction_house_id",
        Integer,
        ForeignKey("auction_houses.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("item_id", Integer, nullable=False),
    Column("day", Date, nullable=False),
    Column("units", Integer, nullable=False),  # bought
    Column("copper", BigInteger, nullable=False),  # what they were listed for, in all
    Column("cancelled", Integer, nullable=False),  # gone from behind cheaper listings
    # the pairs of scans units were seen bought in: one buyer's sweep is one pair, a market is several
    Column("pairs", Integer, nullable=False, default=0, server_default="0"),
    # Auctions, from the hourly snapshots (`snapshots.flows`; revision 0026): bought out, won by a bid,
    # run out, posted, taken down and posted again alike, and gone without telling how
    Column("auctions_sold", Integer, nullable=False, default=0, server_default="0"),
    Column("bid_sold", Integer, nullable=False, default=0, server_default="0"),
    Column("expired", Integer, nullable=False, default=0, server_default="0"),
    Column("posted", Integer, nullable=False, default=0, server_default="0"),
    Column("relisted", Integer, nullable=False, default=0, server_default="0"),
    Column("ambiguous", Integer, nullable=False, default=0, server_default="0"),
    PrimaryKeyConstraint("auction_house_id", "item_id", "day"),
    Index(None, "auction_house_id", "day"),  # a house's recent days (revision 0032)
)

# --- jobs ------------------------------------------------------------------------------------------
# Each run of a scheduled CLI job (`jobs.recording`), for the Admin page. ok is NULL while it runs.
job_runs = Table(
    "job_runs",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("job", String(16), nullable=False),
    Column("game_version", String(16), ForeignKey("game_versions.id")),  # NULL: every version
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("ok", Boolean),
    Column("summary", Text, nullable=False, default="", server_default=""),  # what it printed
    CheckConstraint(f"job IN ({_in(JOBS)})", name="job"),
    Index(None, "job", "started_at"),
)

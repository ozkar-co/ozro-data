"""Item Acquisition Analyzer — fixed derived layer over Master World reports.

Reads reports/*.jsonl. Writes acq_mobs / acq_maps / acq_routes / acq_items JSONL.

Closed formulas (no runtime config). Consumers read ozro_acq_* after sync.

Pricing policy (no invented utility, no external market dependency):
  - pricing_hours (H): min hours among reliable farm/box routes
    (box only if opener resolved and confidence ≥ 0.6)
  - replacement_zeny (R) = H × ZENY_PER_HOUR_REF  (no hour_weight; specialty lives in S)
  - scarcity_factor (S) = min(20, 1 / farmer_pool_share)
  - market/pawn estimate:
      P = min(PRICE_CAP, PRICE_SCALE × log1p(H) × S^α × (1 + BOOST×H/(H+HALFSAT)))
  - expected sell time:
      T = SELL_TIME_BASE + SELL_TIME_K × H^β × S^γ
      buckets: horas (<24h) / días / semanas / meses
  - no H → untasable (pawn cannot buy)
  - acquisition_value_zeny only for reliable NPC shop list prices
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from discovery.scan import _load_extractor_config

# ---------------------------------------------------------------------------
# Closed model constants
# ---------------------------------------------------------------------------

HUB_MAP = "prontera"
# Wage unit for linear replacement cost R (decision data; not the pawn payout).
ZENY_PER_HOUR_REF = 100_000
# Pawn/market estimate:
#   P = min(CAP, SCALE × log1p(H) × S^α × (1 + BOOST × H/(H+HALFSAT)))
# Small H ≈ SCALE×H (EV/h ≪ NPC farm). Large H gets a smooth boost toward CAP≈100M.
PRICE_SCALE = 100_000
PRICE_SCARCITY_ALPHA = 0.4
PRICE_CAP = 100_000_000
PRICE_HOURS_BOOST = 40.0
PRICE_HOURS_HALFSAT = 50.0
PRICE_BOX_MIN_CONFIDENCE = 0.6
# Expected sell time (simulador de mercado): T = BASE + K × H^β × S^γ
SELL_TIME_BASE = 6.0
SELL_TIME_K = 24.0
SELL_TIME_BETA = 0.55
SELL_TIME_GAMMA = 0.85
REFERENCE_DPS = 25_000.0
KILL_GAP_SECONDS = 1.5
DEFAULT_PERMANENT_RESPAWN_MS = 60_000
MAX_INDIRECT_DEPTH = 8
BOX_RESOLVE_PASSES = 6
PRICING_ROUTE_KINDS = frozenset({"mob_drop", "map_drop", "box_reward"})

# Specialty ladder. Shares ≈ discrete normal (few novices, many capable, few specialists).
# dps_mult scales REFERENCE_DPS; hour_weight scales effort index (specialist hour ≠ novice hour).
SPECIALTY = (
    {"id": "novice", "share": 0.12, "dps_mult": 0.35, "hour_weight": 0.5},
    {"id": "capable", "share": 0.50, "dps_mult": 1.0, "hour_weight": 1.0},
    {"id": "advanced", "share": 0.26, "dps_mult": 2.5, "hour_weight": 2.5},
    {"id": "specialist", "share": 0.12, "dps_mult": 5.0, "hour_weight": 5.0},
)
SPECIALTY_INDEX = {s["id"]: i for i, s in enumerate(SPECIALTY)}

# HP percentile cutoffs among permanent-farm mobs → max HP each tier can clear.
# novice ≤ p40, capable ≤ p70, advanced ≤ p92, specialist = rest
HP_TIER_PERCENTILES = (0.40, 0.70, 0.92)

ACCESS_WEIGHT = {
    "field": 1.0,
    "dungeon": 0.85,
    "quest": 0.40,
    "instance": 0.15,
    "guild": 0.10,
    "event": 0.0,
    "other": 0.50,
}

FARM_SPAWN_TYPES = frozenset({"permanent"})
FARM_SPAWN_KINDS = frozenset({"monster", "boss_monster", "areamonster"})
# Map oneshot / specialty use the "farm pack" (dense trash), not rare elites.
# Champions / mini-bosses on dungeon maps typically spawn with amount 1–3.
FARM_PACK_MIN_AMOUNT = 5

ABUNDANCE_BANDS = (
    (10.0, "rare"),
    (25.0, "scarce"),
    (50.0, "uncommon"),
    (75.0, "common"),
    (101.0, "abundant"),
)
DIFFICULTY_BANDS = (
    (25.0, "trivial"),
    (50.0, "easy"),
    (75.0, "medium"),
    (90.0, "hard"),
    (101.0, "extreme"),
)


def _eid(*parts: Any) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _iter_jsonl(path: Path):
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def _load_jsonl_map(path: Path, key: str) -> dict[Any, dict[str, Any]]:
    out: dict[Any, dict[str, Any]] = {}
    for row in _iter_jsonl(path):
        k = row.get(key)
        if k is not None:
            out[k] = row
    return out


def _as_int(value: Any, default: int | None = 0) -> int | None:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float | None = None) -> float | None:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _chance_to_p(chance: Any, unit: str | None) -> float | None:
    if chance is None:
        return None
    try:
        c = float(chance)
    except (TypeError, ValueError):
        return None
    if c < 0:
        return None
    u = (unit or "").lower()
    if u in {"per_10000", "1/10000", "rate_10000"}:
        return min(1.0, c / 10000.0)
    if u in {"per_100000", "1/100000", "rate_100000"}:
        return min(1.0, c / 100000.0)
    if u in {"percent", "pct", "%"}:
        return min(1.0, c / 100.0)
    if u in {"fraction", "unit", "probability"}:
        return min(1.0, c if c <= 1.0 else c / 10000.0)
    if c > 1.0:
        return min(1.0, c / 10000.0)
    return min(1.0, c)


def _percentile_rank(sorted_vals: list[float], value: float | None) -> float | None:
    if value is None or not sorted_vals:
        return None
    lo, hi = 0, len(sorted_vals)
    while lo < hi:
        mid = (lo + hi) // 2
        if sorted_vals[mid] < value:
            lo = mid + 1
        else:
            hi = mid
    less = lo
    eq = 0
    while lo < len(sorted_vals) and sorted_vals[lo] == value:
        eq += 1
        lo += 1
    return 100.0 * (less + 0.5 * eq) / len(sorted_vals)


def _tier(percentile: float | None, bands: tuple[tuple[float, str], ...], default: str) -> str:
    if percentile is None:
        return default
    for limit, name in bands:
        if percentile < limit:
            return name
    return bands[-1][1]


def _percentile_value(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = p * (len(sorted_vals) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return sorted_vals[lo]
    w = idx - lo
    return sorted_vals[lo] * (1 - w) + sorted_vals[hi] * w


def _map_channel(maps: dict[str, dict[str, Any]], map_id: str | None) -> str:
    if not map_id:
        return "other"
    m = maps.get(map_id) or {}
    if m.get("is_instance"):
        return "instance"
    if m.get("is_guild_map"):
        return "guild"
    if m.get("is_quest_map"):
        return "quest"
    if m.get("is_dungeon"):
        return "dungeon"
    return "field"


def _effective_sources(lambdas: list[float]) -> float | None:
    vals = [x for x in lambdas if x and x > 0]
    if not vals:
        return None
    s = sum(vals)
    s2 = sum(x * x for x in vals)
    if s2 <= 0:
        return None
    return (s * s) / s2


def _combat_threat(mob: dict[str, Any], skill_count: int, summon_count: int) -> float | None:
    hp = _as_float(mob.get("hp_effective"))
    if hp is None or hp < 0:
        if mob.get("hp_status") == "not_extractable":
            return None
        hp = _as_float(mob.get("hp_base"))
    if hp is None or hp < 0:
        return None
    defense = _as_float(mob.get("defense"), 0.0) or 0.0
    mdef = _as_float(mob.get("magic_defense"), 0.0) or 0.0
    level = _as_float(mob.get("level"), 1.0) or 1.0
    is_boss = bool(mob.get("is_mvp")) or str(mob.get("mob_class") or "") == "Boss"
    return (
        math.log1p(hp)
        * (1.0 + defense / 100.0 + mdef / 200.0)
        * (1.5 if is_boss else 1.0)
        * (1.0 + 0.2 * max(0.0, level - 100.0) / 50.0)
        * (1.0 + 0.05 * min(skill_count, 20) + 0.10 * min(summon_count, 5))
    )


def _kills_per_hour(hp: float | None, dps_mult: float = 1.0) -> float | None:
    if hp is None or hp < 0:
        return None
    dps = REFERENCE_DPS * dps_mult
    if dps <= 0:
        return None
    ttk = (hp / dps) + KILL_GAP_SECONDS
    if ttk <= 0:
        return None
    return 3600.0 / ttk


def _clamp_specialty(idx: int) -> int:
    return max(0, min(len(SPECIALTY) - 1, idx))


def _farmer_pool_share(required_idx: int) -> float:
    return sum(s["share"] for i, s in enumerate(SPECIALTY) if i >= required_idx)


def _scarcity_factor(pool: float | None) -> float | None:
    if pool is None or pool <= 0:
        return None
    return min(20.0, 1.0 / pool)


def _replacement_zeny(hours: float | None) -> int | None:
    """Linear reposición R = H × Zh (specialty not included — use S for that)."""
    if hours is None or hours < 0:
        return None
    return int(round(float(hours) * float(ZENY_PER_HOUR_REF)))


def _route_flags(row: dict[str, Any]) -> list[Any]:
    flags = row.get("flags") or []
    if isinstance(flags, str):
        try:
            flags = json.loads(flags)
        except json.JSONDecodeError:
            flags = []
    return flags if isinstance(flags, list) else []


def _pricing_hours_from_routes(
    item_routes: list[dict[str, Any]],
) -> tuple[float | None, str | None]:
    """Min hours among farm drops and resolved box rewards (opener known)."""
    best_h: float | None = None
    best_kind: str | None = None
    for r in item_routes:
        kind = r.get("route_kind")
        if kind not in PRICING_ROUTE_KINDS:
            continue
        h = r.get("hours_per_item")
        if h is None or float(h) <= 0:
            continue
        if kind == "box_reward":
            flags = _route_flags(r)
            if "unresolved_opener" in flags or "no_opener_link" in flags:
                continue
            if float(r.get("confidence") or 0.0) < PRICE_BOX_MIN_CONFIDENCE:
                continue
        hf = float(h)
        if best_h is None or hf < best_h:
            best_h = hf
            best_kind = str(kind)
    return best_h, best_kind


def estimate_market_zeny(
    hours: float | None,
    scarcity_factor: float | None,
    *,
    scale: float = PRICE_SCALE,
    alpha: float = PRICE_SCARCITY_ALPHA,
    cap: float = PRICE_CAP,
    boost: float = PRICE_HOURS_BOOST,
    halfsat: float = PRICE_HOURS_HALFSAT,
) -> int | None:
    """Pawn estimate: min(cap, scale×log1p(H)×S^α×(1+boost×H/(H+halfsat)))."""
    if hours is None or scarcity_factor is None:
        return None
    if hours < 0 or scarcity_factor <= 0:
        return None
    h = float(hours)
    tail = 1.0 + float(boost) * h / (h + float(halfsat))
    raw = (
        float(scale)
        * math.log1p(h)
        * (float(scarcity_factor) ** float(alpha))
        * tail
    )
    return int(round(min(float(cap), raw)))


def estimate_sell_time_hours(
    hours: float | None,
    scarcity_factor: float | None,
    *,
    base: float = SELL_TIME_BASE,
    k: float = SELL_TIME_K,
    beta: float = SELL_TIME_BETA,
    gamma: float = SELL_TIME_GAMMA,
) -> float | None:
    """Expected sell time T = base + k × H^β × S^γ (hours)."""
    if hours is None or scarcity_factor is None:
        return None
    if hours < 0 or scarcity_factor <= 0:
        return None
    raw = float(base) + float(k) * (float(hours) ** float(beta)) * (
        float(scarcity_factor) ** float(gamma)
    )
    return round(raw, 4)


def sell_time_bucket(sell_hours: float | None) -> str | None:
    """Map T hours → horas / días / semanas / meses."""
    if sell_hours is None or sell_hours < 0:
        return None
    if sell_hours < 24:
        return "horas"
    if sell_hours < 24 * 7:
        return "dias"
    if sell_hours < 24 * 30:
        return "semanas"
    return "meses"


def _utility_tags(
    item: dict[str, Any], fan_in_craft: int, fan_in_barter: int, fan_in_box: int
) -> list[str]:
    tags: list[str] = []
    t = str(item.get("type") or "")
    tl = t.lower()
    if item.get("is_costume"):
        tags.append("cosmetic")
    if tl == "card":
        tags.append("combat")
    elif tl in {"weapon", "armor", "shadowgear"}:
        tags.append("combat")
    elif tl in {"healing", "usable", "delayconsume"}:
        tags.append("consumable")
    elif tl == "ammo":
        tags.append("combat")
    elif tl == "cash":
        tags.append("cash")
    elif tl.startswith("pet"):
        tags.append("pet")
    elif tl == "etc":
        tags.append("material")
    else:
        tags.append("other")
    if fan_in_craft > 0:
        tags.append("crafting_input")
    if fan_in_barter > 0:
        tags.append("barter_input")
    if fan_in_box > 0:
        tags.append("box_content")
    if fan_in_craft + fan_in_barter >= 5:
        tags.append("strategic")
    seen: set[str] = set()
    out: list[str] = []
    for tag in tags:
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def analyze_acquisition_difficulty(project_root: Path | None = None) -> dict[str, Any]:
    root = project_root or Path(__file__).resolve().parents[1]
    cfg = _load_extractor_config(root)
    reports = root / cfg["output"]["reports_dir"]
    reports.mkdir(parents=True, exist_ok=True)

    required = [
        "items.jsonl",
        "mobs.jsonl",
        "spawns.jsonl",
        "drops.jsonl",
        "maps.jsonl",
        "map_distances.jsonl",
        "acquisition_outputs.jsonl",
        "item_dependencies.jsonl",
        "npc_shops.jsonl",
        "npc_shop_items.jsonl",
        "recipes.jsonl",
        "recipe_materials.jsonl",
        "boxes.jsonl",
        "box_rewards.jsonl",
        "box_item_links.jsonl",
        "barters.jsonl",
        "barter_items.jsonl",
        "barter_required_items.jsonl",
        "mob_skills.jsonl",
        "skill_summons.jsonl",
    ]
    missing = [name for name in required if not (reports / name).is_file()]
    if missing:
        raise FileNotFoundError(f"acquisition analyzer missing reports: {missing}")

    items = _load_jsonl_map(reports / "items.jsonl", "item_id")
    mobs = _load_jsonl_map(reports / "mobs.jsonl", "mob_id")
    maps = _load_jsonl_map(reports / "maps.jsonl", "map_id")

    friction_from_hub: dict[str, float] = {}
    hops_from_hub: dict[str, int] = {}
    for row in _iter_jsonl(reports / "map_distances.jsonl"):
        if row.get("from_map_id") != HUB_MAP:
            continue
        to_id = row.get("to_map_id")
        if to_id is None:
            continue
        friction_from_hub[str(to_id)] = float(row.get("friction") or 0.0)
        hops_from_hub[str(to_id)] = int(row.get("hop_count") or 0)
    friction_from_hub[HUB_MAP] = 0.0
    hops_from_hub[HUB_MAP] = 0

    skill_counts: dict[int, int] = defaultdict(int)
    for row in _iter_jsonl(reports / "mob_skills.jsonl"):
        mid = _as_int(row.get("mob_id"), None)
        if mid is not None:
            skill_counts[mid] += 1
    summon_counts: dict[int, int] = defaultdict(int)
    for row in _iter_jsonl(reports / "skill_summons.jsonl"):
        mid = _as_int(
            row.get("parent_mob_id") or row.get("mob_id") or row.get("source_mob_id"),
            None,
        )
        if mid is not None:
            summon_counts[mid] += 1

    # Spawn capacity first (needed for specialty rarity bumps + farm HP set)
    spawn_capacity: dict[tuple[int, str], dict[str, Any]] = {}
    mob_has_permanent: set[int] = set()
    mob_boss_permanent: set[int] = set()
    for row in _iter_jsonl(reports / "spawns.jsonl"):
        if row.get("spawn_type") not in FARM_SPAWN_TYPES:
            continue
        if row.get("spawn_kind") not in FARM_SPAWN_KINDS:
            continue
        mid = _as_int(row.get("mob_id"), None)
        map_id = row.get("map_id")
        if mid is None or not map_id:
            continue
        map_id = str(map_id)
        amount = max(1, _as_int(row.get("amount"), 1) or 1)
        rmin = _as_int(row.get("respawn_min"), None)
        rmax = _as_int(row.get("respawn_max"), None)
        if rmin is None:
            respawn_ms = float(DEFAULT_PERMANENT_RESPAWN_MS)
            respawn_assumed = 1
        else:
            respawn_ms = float((rmin + rmax) / 2.0) if rmax and rmax > 0 else float(rmin)
            respawn_assumed = 0
        encounters = amount * 3600.0 / max(respawn_ms / 1000.0, 0.001)
        channel = _map_channel(maps, map_id)
        key = (mid, map_id)
        cur = spawn_capacity.get(key)
        bossish = 1 if (row.get("spawn_kind") == "boss_monster" or row.get("boss_flag")) else 0
        if cur is None:
            spawn_capacity[key] = {
                "encounters_per_hour": encounters,
                "amount_total": amount,
                "channel": channel,
                "access_weight": ACCESS_WEIGHT.get(channel, 0.5),
                "respawn_assumed": respawn_assumed,
                "boss_spawn": bossish,
            }
        else:
            cur["encounters_per_hour"] += encounters
            cur["amount_total"] = int(cur.get("amount_total") or 0) + amount
            cur["respawn_assumed"] = max(cur["respawn_assumed"], respawn_assumed)
            if bossish:
                cur["boss_spawn"] = 1
        mob_has_permanent.add(mid)
        if bossish:
            mob_boss_permanent.add(mid)

    # HP thresholds from permanent-farm mobs
    farm_hps: list[float] = []
    for mid in mob_has_permanent:
        mob = mobs.get(mid) or {}
        hp = _as_float(mob.get("hp_effective"))
        if hp is None:
            hp = _as_float(mob.get("hp_base"))
        if hp is not None and hp >= 0:
            farm_hps.append(hp)
    farm_hps.sort()
    hp_cuts = [
        _percentile_value(farm_hps, p) or 0.0 for p in HP_TIER_PERCENTILES
    ]

    def _specialty_for_mob(mob: dict[str, Any], mid: int) -> tuple[str, int, float]:
        hp = _as_float(mob.get("hp_effective"))
        if hp is None:
            hp = _as_float(mob.get("hp_base"))
        is_boss = bool(mob.get("is_mvp")) or str(mob.get("mob_class") or "") == "Boss"
        # Base index from HP
        if hp is None:
            idx = 1  # capable default when HP unknown
        elif hp <= hp_cuts[0]:
            idx = 0
        elif hp <= hp_cuts[1]:
            idx = 1
        elif hp <= hp_cuts[2]:
            idx = 2
        else:
            idx = 3
        if is_boss or mid in mob_boss_permanent:
            idx += 1
        idx = _clamp_specialty(idx)
        share = _farmer_pool_share(idx)
        return SPECIALTY[idx]["id"], idx, share

    # --- acq_mobs ---
    acq_mobs: list[dict[str, Any]] = []
    mob_metrics: dict[int, dict[str, Any]] = {}
    for mob_id, mob in mobs.items():
        mid = int(mob_id)
        hp = _as_float(mob.get("hp_effective"))
        if hp is None:
            hp = _as_float(mob.get("hp_base"))
        threat = _combat_threat(mob, skill_counts.get(mid, 0), summon_counts.get(mid, 0))
        spec_id, spec_idx, pool = _specialty_for_mob(mob, mid)
        kph_by_tier = {
            s["id"]: _kills_per_hour(hp, s["dps_mult"]) for s in SPECIALTY
        }
        # Reference kills = minimum capable tier
        kph_ref = kph_by_tier.get(spec_id)
        # Forum "oneshot damage" ≈ HP to clear in one hit; expose explicitly for farm guides.
        oneshot = None if hp is None else int(round(hp))
        row = {
            "mob_id": mid,
            "aegis_name": mob.get("aegis_name"),
            "level": mob.get("level"),
            "hp_effective": hp,
            "hp_status": mob.get("hp_status"),
            "oneshot_dmg_proxy": oneshot,
            "has_permanent_spawn": 1 if mid in mob_has_permanent else 0,
            "is_boss": 1
            if (mob.get("is_mvp") or str(mob.get("mob_class") or "") == "Boss")
            else 0,
            "skill_count": skill_counts.get(mid, 0),
            "summon_count": summon_counts.get(mid, 0),
            "combat_threat": None if threat is None else round(threat, 6),
            "specialty_tier": spec_id,
            "specialty_index": spec_idx,
            "farmer_pool_share": round(pool, 6),
            "kills_per_hour": None if kph_ref is None else round(kph_ref, 6),
            "kills_per_hour_by_tier": {
                k: (None if v is None else round(v, 6)) for k, v in kph_by_tier.items()
            },
        }
        mob_metrics[mid] = row
        acq_mobs.append(row)

    # Dependencies / recipes / boxes / barters / shops
    fan_in: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    craft_mats: dict[str, list[dict[str, Any]]] = defaultdict(list)
    recipes_by_result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in _iter_jsonl(reports / "recipe_materials.jsonl"):
        rid = row.get("recipe_id")
        if rid:
            craft_mats[str(rid)].append(row)
    for row in _iter_jsonl(reports / "recipes.jsonl"):
        result = _as_int(row.get("result_item_id"), None)
        if result is not None:
            recipes_by_result[result].append(row)
    for row in _iter_jsonl(reports / "item_dependencies.jsonl"):
        kind = str(row.get("dependency_kind") or "")
        to_id = _as_int(row.get("to_item_id"), None)
        from_id = _as_int(row.get("from_item_id"), None)
        if kind == "craft_consume" and from_id is not None:
            fan_in[from_id]["craft"] += 1
        elif kind == "barter_consume" and from_id is not None:
            fan_in[from_id]["barter"] += 1
        elif kind == "box_contains" and to_id is not None:
            fan_in[to_id]["box"] += 1
        elif kind == "combo_member" and to_id is not None:
            fan_in[to_id]["combo"] += 1

    box_rewards_by_item: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in _iter_jsonl(reports / "box_rewards.jsonl"):
        iid = _as_int(row.get("item_id"), None)
        if iid is not None:
            box_rewards_by_item[iid].append(row)
    openers_by_box: dict[str, list[int]] = defaultdict(list)
    for row in _iter_jsonl(reports / "box_item_links.jsonl"):
        bid = row.get("box_id")
        oid = _as_int(row.get("item_id"), None)
        if bid and oid is not None:
            openers_by_box[str(bid)].append(oid)

    barter_offers: dict[int, list[dict[str, Any]]] = defaultdict(list)
    barter_reqs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    barter_meta = _load_jsonl_map(reports / "barters.jsonl", "barter_id")
    for row in _iter_jsonl(reports / "barter_required_items.jsonl"):
        bi = row.get("barter_item_id")
        if bi:
            barter_reqs[str(bi)].append(row)
    for row in _iter_jsonl(reports / "barter_items.jsonl"):
        iid = _as_int(row.get("item_id"), None)
        if iid is not None:
            barter_offers[iid].append(row)

    shops = _load_jsonl_map(reports / "npc_shops.jsonl", "shop_id")
    shop_items_by_item: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in _iter_jsonl(reports / "npc_shop_items.jsonl"):
        iid = _as_int(row.get("item_id"), None)
        if iid is not None:
            shop_items_by_item[iid].append(row)

    routes: list[dict[str, Any]] = []
    routes_by_item: dict[int, list[dict[str, Any]]] = defaultdict(list)

    def _add_route(row: dict[str, Any]) -> None:
        routes.append(row)
        routes_by_item[int(row["item_id"])].append(row)

    def _access_fields(map_id: str | None) -> dict[str, Any]:
        if not map_id:
            return {
                "map_id": None,
                "access_reachable": 0,
                "access_friction": None,
                "access_friction_effective": None,
                "access_hops": None,
                "access_channel": "other",
                "access_weight": 0.0,
                "quest_gated": 0,
            }
        mid = str(map_id)
        mrow = maps.get(mid) or {}
        reachable = 1 if mid in friction_from_hub else 0
        if mrow.get("is_accessible") is False:
            reachable = 0
        channel = _map_channel(maps, mid)
        raw = friction_from_hub.get(mid) if reachable else None
        ac = mrow.get("access_conditions") or {}
        if isinstance(ac, str):
            try:
                ac = json.loads(ac)
            except json.JSONDecodeError:
                ac = {}
        quest_gated = 1 if (
            mrow.get("is_quest_map")
            or ac.get("reason") == "quest_or_special_access"
            or ac.get("requires_special_access")
        ) else 0
        # Quest/special maps: Dijkstra already prices script_warp / gated edges
        # (≥ GATED_FRICTION_FLOOR in map_distances). Do not inflate to 2× continent max.
        eff = raw
        return {
            "map_id": mid,
            "access_reachable": reachable,
            "access_friction": raw,
            "access_friction_effective": eff,
            "access_hops": hops_from_hub.get(mid) if reachable else None,
            "access_channel": channel,
            "access_weight": ACCESS_WEIGHT.get(channel, 0.5) if reachable else 0.0,
            "quest_gated": quest_gated,
        }

    # --- acq_maps (farm difficulty / utility per map; no zeny aggregates) ---
    # Per map: all permanent mobs for counts/density; "farm pack" (amount ≥ N)
    # drives oneshot / specialty so champions & amount-1 elites do not dominate.
    map_spawn_mobs: dict[str, dict[int, dict[str, Any]]] = defaultdict(dict)
    map_mob_amount: dict[str, dict[int, int]] = defaultdict(dict)
    map_encounters: dict[str, float] = defaultdict(float)
    for (mid, map_id), cap in spawn_capacity.items():
        map_encounters[map_id] += float(cap["encounters_per_hour"])
        map_mob_amount[map_id][mid] = int(cap.get("amount_total") or 0)
        mm = mob_metrics.get(mid)
        if mm is not None:
            map_spawn_mobs[map_id][mid] = mm

    acq_maps: list[dict[str, Any]] = []
    oneshot_for_pct: list[float] = []
    map_rows_pending: list[dict[str, Any]] = []
    for map_id, mobs_on in map_spawn_mobs.items():
        if not mobs_on:
            continue
        access = _access_fields(map_id)
        mrow = maps.get(map_id) or {}
        width = _as_int(mrow.get("width"), None)
        height = _as_int(mrow.get("height"), None)
        area = None
        if width is not None and height is not None and width > 0 and height > 0:
            area = int(width * height)
        encounters = float(map_encounters.get(map_id) or 0.0)
        density = (encounters / area) if area else None

        amounts = map_mob_amount.get(map_id) or {}
        pack_ids = [
            mid
            for mid in mobs_on
            if int(amounts.get(mid) or 0) >= FARM_PACK_MIN_AMOUNT
        ]
        if not pack_ids:
            pack_ids = list(mobs_on.keys())
        pack = [mobs_on[mid] for mid in pack_ids]

        max_spec_idx = max(int(m["specialty_index"] or 0) for m in pack)
        max_spec_idx = _clamp_specialty(max_spec_idx)
        spec = SPECIALTY[max_spec_idx]
        pool = _farmer_pool_share(max_spec_idx)
        scarcity = min(20.0, 1.0 / pool) if pool > 0 else 20.0

        pack_hps = [
            float(m["hp_effective"]) for m in pack if m.get("hp_effective") is not None
        ]
        threats = [
            float(m["combat_threat"])
            for m in mobs_on.values()
            if m.get("combat_threat") is not None
        ]
        oneshot = int(round(max(pack_hps))) if pack_hps else None
        threat_max = max(threats) if threats else None
        # Cap: TTK against hardest farm-pack mob at the specialty that clears the pack.
        kph_cap = _kills_per_hour(float(oneshot), float(spec["dps_mult"])) if oneshot else None
        clear_kph = None
        if kph_cap is not None:
            clear_kph = min(encounters, kph_cap) if encounters > 0 else kph_cap

        row = {
            "map_id": map_id,
            "width": width,
            "height": height,
            "map_area": area,
            "mob_count": len(mobs_on),
            "farm_pack_mob_count": len(pack_ids),
            "spawn_encounters_per_hour": round(encounters, 6),
            "spawn_density": None if density is None else round(density, 10),
            "oneshot_dmg_proxy": oneshot,
            "combat_threat_max": None if threat_max is None else round(threat_max, 6),
            "specialty_tier": spec["id"],
            "specialty_index": max_spec_idx,
            "farmer_pool_share": round(pool, 6),
            "scarcity_factor": round(scarcity, 6),
            "kills_per_hour_cap": None if kph_cap is None else round(kph_cap, 6),
            "clear_kills_per_hour": None if clear_kph is None else round(clear_kph, 6),
            "hour_weight": float(spec["hour_weight"]),
            **access,
        }
        map_rows_pending.append(row)
        if oneshot is not None:
            oneshot_for_pct.append(float(oneshot))

    oneshot_for_pct.sort()
    for row in map_rows_pending:
        op = row.get("oneshot_dmg_proxy")
        pct = _percentile_rank(oneshot_for_pct, float(op)) if op is not None else None
        row["farm_difficulty_percentile"] = None if pct is None else round(pct, 3)
        row["farm_difficulty_tier"] = _tier(pct, DIFFICULTY_BANDS, "unknown")
        acq_maps.append(row)
    acq_maps.sort(key=lambda r: r["map_id"])

    # --- Farm drop routes ---
    for drop in _iter_jsonl(reports / "drops.jsonl"):
        item_id = _as_int(drop.get("item_id"), None)
        mob_id = _as_int(drop.get("mob_id"), None)
        if item_id is None or mob_id is None or item_id not in items:
            continue
        p = _chance_to_p(drop.get("chance_effective"), drop.get("rate_unit"))
        qty = 1.0
        is_map = bool(drop.get("is_map_bonus") or drop.get("drop_category") == "map_specific")
        map_filter = str(drop["map_id"]) if drop.get("map_id") else None
        sites: list[tuple[str, dict[str, Any]]] = []
        if is_map and map_filter:
            cap = spawn_capacity.get((mob_id, map_filter))
            if cap:
                sites.append((map_filter, cap))
        else:
            for (mid, map_id), cap in spawn_capacity.items():
                if mid == mob_id:
                    sites.append((map_id, cap))

        mm = mob_metrics.get(mob_id) or {}
        spec_id = mm.get("specialty_tier") or "capable"
        spec_idx = int(mm.get("specialty_index") or 1)
        pool = float(mm.get("farmer_pool_share") or _farmer_pool_share(spec_idx))
        scarcity = min(20.0, 1.0 / pool) if pool > 0 else 20.0
        kph_by = mm.get("kills_per_hour_by_tier") or {}
        kph_ref = mm.get("kills_per_hour")
        threat = mm.get("combat_threat")
        hour_weight = float(SPECIALTY[spec_idx]["hour_weight"])

        if not sites:
            access = _access_fields(map_filter)
            _add_route(
                {
                    "route_id": _eid("route", "mob_drop", drop.get("drop_id"), "nospawn"),
                    "item_id": item_id,
                    "route_kind": "map_drop" if is_map else "mob_drop",
                    "source_ref": str(drop.get("drop_id")),
                    "mob_id": mob_id,
                    "npc_id": None,
                    "box_id": None,
                    "recipe_id": None,
                    "barter_item_id": None,
                    "probability": None if p is None else round(p, 10),
                    "probability_status": "known" if p is not None else "unknown",
                    "quantity_expected": None if p is None else round(p * qty, 10),
                    "spawn_encounters_per_hour": None,
                    "combat_threat": threat,
                    "specialty_tier": spec_id,
                    "farmer_pool_share": round(pool, 6),
                    "scarcity_factor": round(scarcity, 6),
                    "kills_per_hour_cap": kph_ref,
                    "items_per_hour": None,
                    "items_per_hour_population": None,
                    "hours_per_item": None,
                    "shop_price": None,
                    "confidence": 0.35,
                    "flags": ["no_permanent_spawn"],
                    **access,
                }
            )
            continue

        for map_id, cap in sites:
            access = _access_fields(map_id)
            encounters = float(cap["encounters_per_hour"])
            w = float(access["access_weight"] or 0.0)
            flags: list[str] = []
            conf = 0.9
            if cap.get("respawn_assumed"):
                flags.append("respawn_assumed")
                conf -= 0.05
            if cap.get("boss_spawn"):
                flags.append("boss_spawn")
            if access.get("quest_gated"):
                flags.append("quest_gated")

            iph = None
            iph_pop = None
            hpi = None
            if not access["access_reachable"]:
                flags.append("unreachable_from_hub")
                conf = 0.4
            elif p is None:
                flags.append("unknown_probability")
                conf = 0.4
            else:
                # Personal throughput: minimum specialty that can kill
                if kph_ref is not None:
                    throughput = min(encounters, float(kph_ref))
                else:
                    throughput = encounters
                    flags.append("hp_unknown_no_kill_cap")
                    conf -= 0.1
                iph = w * throughput * p * qty
                hpi = (1.0 / iph) if iph > 0 else None
                # Population-weighted supply: each capable tier contributes share * λ_t
                pop = 0.0
                for i, s in enumerate(SPECIALTY):
                    if i < spec_idx:
                        continue
                    kph_t = kph_by.get(s["id"])
                    if kph_t is None:
                        thr_t = encounters
                    else:
                        thr_t = min(encounters, float(kph_t))
                    pop += float(s["share"]) * w * thr_t * p * qty
                iph_pop = pop

            _add_route(
                {
                    "route_id": _eid("route", "mob_drop", drop.get("drop_id"), map_id),
                    "item_id": item_id,
                    "route_kind": "map_drop" if is_map else "mob_drop",
                    "source_ref": str(drop.get("drop_id")),
                    "mob_id": mob_id,
                    "npc_id": None,
                    "box_id": None,
                    "recipe_id": None,
                    "barter_item_id": None,
                    "probability": None if p is None else round(p, 10),
                    "probability_status": "known" if p is not None else "unknown",
                    "quantity_expected": None if p is None else round(p * qty, 10),
                    "spawn_encounters_per_hour": round(encounters, 6),
                    "combat_threat": threat,
                    "specialty_tier": spec_id,
                    "farmer_pool_share": round(pool, 6),
                    "scarcity_factor": round(scarcity, 6),
                    "kills_per_hour_cap": None if kph_ref is None else round(float(kph_ref), 6),
                    "items_per_hour": None if iph is None else round(iph, 8),
                    "items_per_hour_population": None if iph_pop is None else round(iph_pop, 8),
                    "hours_per_item": None if hpi is None else round(hpi, 8),
                    "hour_weight": hour_weight,
                    "shop_price": None,
                    "confidence": round(max(0.05, conf), 3),
                    "flags": flags,
                    **access,
                }
            )

    # --- Shop routes (deduped) ---
    best_shops: dict[tuple[Any, int], dict[str, Any]] = {}
    for item_id, srows in shop_items_by_item.items():
        if item_id not in items:
            continue
        for srow in srows:
            shop_id = srow.get("shop_id")
            key = (shop_id, item_id)
            price = _as_int(srow.get("price_effective"), None)
            if price is None:
                price = _as_int(srow.get("price"), None)
            if price is not None and price < 0:
                price = None
            prev = best_shops.get(key)
            if prev is None:
                best_shops[key] = {**srow, "_price": price}
            else:
                prev_p = prev.get("_price")
                if price is not None and (prev_p is None or price < prev_p):
                    best_shops[key] = {**srow, "_price": price}

    for (shop_id, item_id), srow in best_shops.items():
        shop = shops.get(shop_id) or {}
        access = _access_fields(shop.get("map_id"))
        price = srow.get("_price")
        # Shop effort index only (not used as farm hours for specialty)
        hpi = None
        if price is not None and access["access_reachable"]:
            hpi = float(price) / float(ZENY_PER_HOUR_REF)
        row = {
            "route_id": _eid("route", "npc_shop", shop_id, item_id),
            "item_id": item_id,
            "route_kind": "npc_shop",
            "source_ref": f"{shop_id}:{item_id}",
            "mob_id": None,
            "npc_id": shop.get("npc_id") or srow.get("npc_id"),
            "box_id": None,
            "recipe_id": None,
            "barter_item_id": None,
            "probability": 1.0,
            "probability_status": "guaranteed",
            "quantity_expected": 1.0,
            "spawn_encounters_per_hour": None,
            "combat_threat": None,
            "specialty_tier": None,
            "farmer_pool_share": None,
            "scarcity_factor": None,
            "kills_per_hour_cap": None,
            "items_per_hour": None if hpi is None or hpi <= 0 else round(1.0 / hpi, 8),
            "items_per_hour_population": None,
            "hours_per_item": None if hpi is None else round(hpi, 8),
            "hour_weight": 1.0,
            "shop_price": price,
            "confidence": 0.95 if price is not None else 0.7,
            "flags": [] if price is not None else ["missing_price"],
            **access,
        }
        if not access["access_reachable"]:
            row["flags"] = list(row["flags"]) + ["unreachable_from_hub"]
            row["confidence"] = 0.5
        _add_route(row)

    # Quest / npc reward — availability only
    for acq in _iter_jsonl(reports / "acquisition_outputs.jsonl"):
        st = acq.get("source_type")
        if st not in {"quest_drop", "npc_reward"}:
            continue
        item_id = _as_int(acq.get("item_id"), None)
        if item_id is None or item_id not in items:
            continue
        access = _access_fields(acq.get("map_id"))
        p = _chance_to_p(acq.get("probability"), acq.get("probability_unit"))
        _add_route(
            {
                "route_id": _eid("route", st, acq.get("acquisition_output_id"), acq.get("list_index")),
                "item_id": item_id,
                "route_kind": st,
                "source_ref": str(acq.get("source_ref") or acq.get("acquisition_output_id")),
                "mob_id": _as_int(acq.get("mob_id"), None),
                "npc_id": acq.get("npc_id"),
                "box_id": None,
                "recipe_id": None,
                "barter_item_id": None,
                "probability": None if p is None else round(p, 10),
                "probability_status": "known" if p is not None else "unknown",
                "quantity_expected": None,
                "spawn_encounters_per_hour": None,
                "combat_threat": None,
                "specialty_tier": None,
                "farmer_pool_share": None,
                "scarcity_factor": None,
                "kills_per_hour_cap": None,
                "items_per_hour": None,
                "items_per_hour_population": None,
                "hours_per_item": None,
                "hour_weight": None,
                "shop_price": None,
                "confidence": 0.45 if p is not None else 0.3,
                "flags": ["no_throughput_model"],
                **access,
            }
        )

    hours_cache: dict[int, float | None] = {}
    visiting: set[int] = set()

    def _best_direct_farm_hours(item_id: int) -> float | None:
        best = None
        for r in routes_by_item.get(item_id, []):
            if r["route_kind"] not in {"mob_drop", "map_drop"}:
                continue
            h = r.get("hours_per_item")
            if h is None:
                continue
            if best is None or h < best:
                best = float(h)
        return best

    def _best_shop_eq_hours(item_id: int) -> float | None:
        best = None
        for r in routes_by_item.get(item_id, []):
            if r["route_kind"] != "npc_shop":
                continue
            price = r.get("shop_price")
            if price is None:
                continue
            eq = float(price) / float(ZENY_PER_HOUR_REF)
            if best is None or eq < best:
                best = eq
        return best

    def _resolve_hours(item_id: int, depth: int = 0) -> float | None:
        """Effort hours (farm/craft/box/barter). Shop contributes price/ref as fallback."""
        if item_id in hours_cache:
            return hours_cache[item_id]
        if item_id in visiting or depth > MAX_INDIRECT_DEPTH:
            return None
        visiting.add(item_id)
        candidates: list[float] = []

        h_farm = _best_direct_farm_hours(item_id)
        if h_farm is not None:
            candidates.append(h_farm)
        h_shop = _best_shop_eq_hours(item_id)
        if h_shop is not None:
            candidates.append(h_shop)

        for recipe in recipes_by_result.get(item_id, []):
            status = recipe.get("success_status")
            sp = _chance_to_p(recipe.get("success_chance"), recipe.get("success_chance_unit"))
            if status == "variable" or sp is None or sp <= 0:
                continue
            mats = craft_mats.get(str(recipe.get("recipe_id")), [])
            if not mats:
                continue
            mat_hours = 0.0
            ok = True
            for mat in mats:
                mid = _as_int(mat.get("item_id"), None)
                amt = _as_int(mat.get("amount"), 1) or 1
                if mid is None:
                    ok = False
                    break
                mh = _resolve_hours(mid, depth + 1)
                if mh is None:
                    ok = False
                    break
                mat_hours += mh * amt
            if ok:
                candidates.append(mat_hours / sp)

        for reward in box_rewards_by_item.get(item_id, []):
            bid = reward.get("box_id")
            if not bid:
                continue
            p = _chance_to_p(reward.get("chance_effective"), reward.get("chance_unit"))
            if p is None:
                if reward.get("chance_status") == "guaranteed_all" or reward.get("algorithm") == "All":
                    p = 1.0
                else:
                    continue
            if p <= 0:
                continue
            openers = openers_by_box.get(str(bid), [])
            if not openers:
                continue
            opener_h = None
            for oid in openers:
                oh = _resolve_hours(oid, depth + 1)
                if oh is None:
                    continue
                if opener_h is None or oh < opener_h:
                    opener_h = oh
            if opener_h is not None:
                amt = _as_float(reward.get("amount"), 1.0) or 1.0
                # hours(box) / p(item) / amount
                candidates.append((opener_h / p) / max(amt, 1.0))

        for offer in barter_offers.get(item_id, []):
            bi = str(offer.get("barter_item_id") or "")
            reqs = barter_reqs.get(bi, [])
            if not reqs:
                continue
            total = 0.0
            ok = True
            for req in reqs:
                rid = _as_int(req.get("item_id"), None)
                amt = _as_int(req.get("amount"), 1) or 1
                if rid is None:
                    ok = False
                    break
                rh = _resolve_hours(rid, depth + 1)
                if rh is None:
                    ok = False
                    break
                total += rh * amt
            if ok:
                zeny = _as_int(offer.get("zeny"), 0) or 0
                if zeny > 0:
                    total += float(zeny) / float(ZENY_PER_HOUR_REF)
                candidates.append(total)

        visiting.discard(item_id)
        best = min(candidates) if candidates else None
        # Do not cache None — openers may become resolvable after other chains fill in.
        if best is not None:
            hours_cache[item_id] = best
        return best

    # Seed cache from direct farm/shop before multi-pass boxes
    for iid in items:
        _resolve_hours(int(iid))

    # Craft routes
    for item_id, recipe_list in recipes_by_result.items():
        if item_id not in items:
            continue
        for recipe in recipe_list:
            rid = str(recipe.get("recipe_id"))
            status = recipe.get("success_status")
            sp = _chance_to_p(recipe.get("success_chance"), recipe.get("success_chance_unit"))
            flags: list[str] = []
            conf = 0.75
            hpi = None
            if status == "variable" or sp is None or sp <= 0:
                flags.append("unknown_success_chance")
                conf = 0.35
            else:
                mats = craft_mats.get(rid, [])
                mat_hours = 0.0
                ok = True
                for mat in mats:
                    mid = _as_int(mat.get("item_id"), None)
                    amt = _as_int(mat.get("amount"), 1) or 1
                    if mid is None:
                        ok = False
                        break
                    mh = _resolve_hours(mid)
                    if mh is None:
                        ok = False
                        break
                    mat_hours += mh * amt
                if ok:
                    hpi = mat_hours / sp
                else:
                    flags.append("unresolved_materials")
                    conf = 0.4
            _add_route(
                {
                    "route_id": _eid("route", "crafting", rid, item_id),
                    "item_id": item_id,
                    "route_kind": "crafting",
                    "source_ref": rid,
                    "mob_id": None,
                    "npc_id": None,
                    "box_id": None,
                    "recipe_id": rid,
                    "barter_item_id": None,
                    "probability": None if sp is None else round(sp, 10),
                    "probability_status": (
                        "known" if sp is not None and status != "variable" else "unknown"
                    ),
                    "quantity_expected": None
                    if sp is None
                    else round(sp * (_as_float(recipe.get("result_amount"), 1.0) or 1.0), 10),
                    "spawn_encounters_per_hour": None,
                    "combat_threat": None,
                    "specialty_tier": None,
                    "farmer_pool_share": None,
                    "scarcity_factor": None,
                    "kills_per_hour_cap": None,
                    "items_per_hour": None if hpi is None or hpi <= 0 else round(1.0 / hpi, 8),
                    "items_per_hour_population": None,
                    "hours_per_item": None if hpi is None else round(hpi, 8),
                    "hour_weight": 1.0,
                    "shop_price": None,
                    "confidence": conf,
                    "flags": flags,
                    **_access_fields(None),
                }
            )

    # Box routes — multi-pass: hours(opener) / p(reward)
    def _build_box_routes() -> int:
        """Create/update box routes; returns count with hours newly set."""
        # Remove previous box routes for rebuild of hours fields via replace
        nonlocal routes
        kept = [r for r in routes if r["route_kind"] != "box_reward"]
        for iid, lst in list(routes_by_item.items()):
            routes_by_item[iid] = [r for r in lst if r["route_kind"] != "box_reward"]
        routes = kept
        gained = 0
        for item_id, rewards in box_rewards_by_item.items():
            if item_id not in items:
                continue
            for reward in rewards:
                bid = reward.get("box_id")
                if not bid:
                    continue
                p = _chance_to_p(reward.get("chance_effective"), reward.get("chance_unit"))
                flags: list[str] = []
                conf = 0.7
                if p is None:
                    if reward.get("chance_status") == "guaranteed_all":
                        p = 1.0
                    else:
                        flags.append("unknown_probability")
                        conf = 0.35
                openers = openers_by_box.get(str(bid), [])
                hpi = None
                if p is not None and p > 0 and openers:
                    opener_h = None
                    for oid in openers:
                        # Invalidate opener cache so nested boxes can propagate across passes
                        if oid in hours_cache:
                            # keep cached if set; _resolve_hours uses cache
                            pass
                        oh = _resolve_hours(oid)
                        if oh is None:
                            continue
                        if opener_h is None or oh < opener_h:
                            opener_h = oh
                    if opener_h is not None:
                        amt = _as_float(reward.get("amount"), 1.0) or 1.0
                        hpi = (opener_h / p) / max(amt, 1.0)
                        gained += 1
                    else:
                        flags.append("unresolved_opener")
                        conf = min(conf, 0.4)
                elif not openers:
                    flags.append("no_opener_link")
                    conf = min(conf, 0.4)
                _add_route(
                    {
                        "route_id": _eid(
                            "route", "box_reward", bid, item_id, reward.get("reward_id")
                        ),
                        "item_id": item_id,
                        "route_kind": "box_reward",
                        "source_ref": str(reward.get("reward_id") or bid),
                        "mob_id": None,
                        "npc_id": None,
                        "box_id": str(bid),
                        "recipe_id": None,
                        "barter_item_id": None,
                        "probability": None if p is None else round(p, 10),
                        "probability_status": "known" if p is not None else "unknown",
                        "quantity_expected": None
                        if p is None
                        else round(p * (_as_float(reward.get("amount"), 1.0) or 1.0), 10),
                        "spawn_encounters_per_hour": None,
                        "combat_threat": None,
                        "specialty_tier": None,
                        "farmer_pool_share": None,
                        "scarcity_factor": None,
                        "kills_per_hour_cap": None,
                        "items_per_hour": None if hpi is None or hpi <= 0 else round(1.0 / hpi, 8),
                        "items_per_hour_population": None,
                        "hours_per_item": None if hpi is None else round(hpi, 8),
                        "hour_weight": 1.0,
                        "shop_price": None,
                        "confidence": conf,
                        "flags": flags,
                        **_access_fields(None),
                    }
                )
                # Refresh cache for this item from box route
                if hpi is not None:
                    prev = hours_cache.get(item_id)
                    if prev is None or hpi < prev:
                        hours_cache[item_id] = hpi
        return gained

    prev_gained = -1
    for _pass in range(BOX_RESOLVE_PASSES):
        # Allow nested box openers to pick up hours discovered last pass
        hours_cache.clear()
        gained = _build_box_routes()
        if gained == prev_gained:
            break
        prev_gained = gained

    # Barter routes
    for item_id, offers in barter_offers.items():
        if item_id not in items:
            continue
        for offer in offers:
            bi = str(offer.get("barter_item_id") or "")
            meta = barter_meta.get(offer.get("barter_id")) or {}
            access = _access_fields(
                meta.get("map_name") if meta.get("map_name") in maps else None
            )
            reqs = barter_reqs.get(bi, [])
            flags: list[str] = []
            conf = 0.7
            hpi = None
            if not reqs:
                flags.append("no_requirements")
                conf = 0.3
            else:
                total = 0.0
                ok = True
                for req in reqs:
                    rid = _as_int(req.get("item_id"), None)
                    amt = _as_int(req.get("amount"), 1) or 1
                    if rid is None:
                        ok = False
                        break
                    rh = _resolve_hours(rid)
                    if rh is None:
                        ok = False
                        break
                    total += rh * amt
                if ok:
                    zeny = _as_int(offer.get("zeny"), 0) or 0
                    if zeny > 0:
                        total += float(zeny) / float(ZENY_PER_HOUR_REF)
                    hpi = total
                else:
                    flags.append("unresolved_requirements")
                    conf = 0.4
            zeny = _as_int(offer.get("zeny"), 0) or 0
            _add_route(
                {
                    "route_id": _eid("route", "npc_barter", bi, item_id),
                    "item_id": item_id,
                    "route_kind": "npc_barter",
                    "source_ref": bi,
                    "mob_id": None,
                    "npc_id": meta.get("npc_id"),
                    "box_id": None,
                    "recipe_id": None,
                    "barter_item_id": bi,
                    "probability": 1.0,
                    "probability_status": "guaranteed",
                    "quantity_expected": 1.0,
                    "spawn_encounters_per_hour": None,
                    "combat_threat": None,
                    "specialty_tier": None,
                    "farmer_pool_share": None,
                    "scarcity_factor": None,
                    "kills_per_hour_cap": None,
                    "items_per_hour": None if hpi is None or hpi <= 0 else round(1.0 / hpi, 8),
                    "items_per_hour_population": None,
                    "hours_per_item": None if hpi is None else round(hpi, 8),
                    "hour_weight": 1.0,
                    "shop_price": zeny if zeny > 0 else None,
                    "confidence": conf,
                    "flags": flags,
                    **access,
                }
            )

    # Dedup routes
    uniq_routes: list[dict[str, Any]] = []
    seen_route_ids: set[str] = set()
    routes_by_item = defaultdict(list)
    for r in routes:
        rid = r["route_id"]
        if rid in seen_route_ids:
            continue
        seen_route_ids.add(rid)
        uniq_routes.append(r)
        routes_by_item[int(r["item_id"])].append(r)
    routes = uniq_routes

    # --- Item profiles ---
    acq_items: list[dict[str, Any]] = []
    supply_values: list[float] = []
    hour_values: list[float] = []
    profiles_raw: list[dict[str, Any]] = []

    for item_id, item in items.items():
        iid = int(item_id)
        item_routes = routes_by_item.get(iid, [])
        farm_personal: list[float] = []
        farm_population: list[float] = []
        all_hours: list[tuple[float, dict[str, Any]]] = []
        shop_prices: list[int] = []
        threats: list[float] = []
        frictions: list[float] = []
        pools: list[float] = []
        specialties: list[tuple[int, str]] = []
        kinds: set[str] = set()
        confs: list[float] = []
        best_farm: dict[str, Any] | None = None
        best_farm_iph: float | None = None

        for r in item_routes:
            kinds.add(r["route_kind"])
            confs.append(float(r.get("confidence") or 0.0))
            if r.get("combat_threat") is not None:
                threats.append(float(r["combat_threat"]))
            fr = r.get("access_friction_effective")
            if fr is None:
                fr = r.get("access_friction")
            if fr is not None and r.get("access_reachable"):
                frictions.append(float(fr))
            if r.get("farmer_pool_share") is not None:
                pools.append(float(r["farmer_pool_share"]))
            if r.get("specialty_tier"):
                specialties.append(
                    (
                        SPECIALTY_INDEX.get(r["specialty_tier"], 1),
                        r["specialty_tier"],
                    )
                )
            if r["route_kind"] in {"mob_drop", "map_drop"} and r.get("items_per_hour"):
                iph = float(r["items_per_hour"])
                farm_personal.append(iph)
                if r.get("items_per_hour_population") is not None:
                    farm_population.append(float(r["items_per_hour_population"]))
                if best_farm_iph is None or iph > best_farm_iph:
                    best_farm_iph = iph
                    best_farm = r
            # Effort hours: exclude pure shop from "farm effort" ranking but include in resolve
            if r.get("hours_per_item") is not None and r["route_kind"] != "npc_shop":
                all_hours.append((float(r["hours_per_item"]), r))
            if r["route_kind"] == "npc_shop" and r.get("shop_price") is not None:
                shop_prices.append(int(r["shop_price"]))

        resolved = _resolve_hours(iid)
        # Prefer non-shop resolved hours when listing effort
        h_farm_only = _best_direct_farm_hours(iid)
        best_h = None
        best_h_route = None
        for h, r in all_hours:
            if best_h is None or h < best_h:
                best_h = h
                best_h_route = r
        if resolved is not None and (best_h is None or resolved < best_h):
            # If resolved is only via shop, don't treat as farm effort
            shop_eq = _best_shop_eq_hours(iid)
            if shop_eq is None or abs(resolved - shop_eq) > 1e-12:
                best_h = resolved
                if best_h_route is None:
                    best_h_route = {"route_id": None, "route_kind": "resolved_best"}

        supply_open = sum(farm_population) if farm_population else sum(farm_personal)
        n_eff = _effective_sources(farm_personal)
        min_shop = min(shop_prices) if shop_prices else None

        rarity = None
        if best_farm and best_farm.get("probability") is not None:
            p = float(best_farm["probability"])
            if p > 0:
                rarity = round(max(0.0, -math.log10(p)), 6)

        # Specialty for the item = specialty of the best personal farm route (who actually farms it).
        # Hardest alternate sources remain visible on their routes.
        if best_farm and best_farm.get("specialty_tier"):
            spec_id = best_farm["specialty_tier"]
            spec_idx = SPECIALTY_INDEX.get(spec_id, 1)
            pool = best_farm.get("farmer_pool_share")
            if pool is not None:
                pool = float(pool)
            else:
                pool = _farmer_pool_share(spec_idx)
        elif specialties:
            spec_idx, spec_id = min(specialties, key=lambda x: x[0])
            pool = _farmer_pool_share(spec_idx)
        else:
            spec_id = None
            spec_idx = None
            pool = None
        scarcity = _scarcity_factor(pool)
        hour_weight = (
            float(SPECIALTY[spec_idx]["hour_weight"]) if spec_idx is not None else 1.0
        )

        fi = fan_in.get(iid, {})
        tags = _utility_tags(item, fi.get("craft", 0), fi.get("barter", 0), fi.get("box", 0))

        npc_buy = _as_int(item.get("buy_effective"), None)
        npc_sell = _as_int(item.get("sell_effective"), None)

        # Shop list price only when sold by NPC shops.
        if min_shop is not None:
            price_status = "shop"
            acq_zeny = min_shop
        else:
            price_status = "unpriced"
            acq_zeny = None

        pricing_hours, pricing_route_kind = _pricing_hours_from_routes(item_routes)
        replacement_zeny = _replacement_zeny(pricing_hours)
        # Alias: same linear R (no hour_weight).
        effort_zeny_index = replacement_zeny
        market_estimate_zeny = estimate_market_zeny(pricing_hours, scarcity)
        sell_time_hours = estimate_sell_time_hours(pricing_hours, scarcity)
        sell_time_label = sell_time_bucket(sell_time_hours)

        has_any = bool(item_routes)
        unreachable = 0 if (has_any or min_shop is not None or best_h is not None) else 1
        if not has_any and min_shop is None and best_h is None:
            unreachable = 1
        else:
            unreachable = 0 if has_any or min_shop is not None else 1

        explanation = {
            "best_route_kind": (best_h_route or {}).get("route_kind") if best_h_route else None,
            "best_route_id": (best_h_route or {}).get("route_id") if best_h_route else None,
            "best_farm_route_id": (best_farm or {}).get("route_id"),
            "best_farm_map_id": (best_farm or {}).get("map_id"),
            "best_farm_mob_id": (best_farm or {}).get("mob_id"),
            "route_kinds": sorted(kinds),
            "hub": HUB_MAP,
            "quest_friction_model": "dijkstra_gated_floor",
            "pricing_route_kind": pricing_route_kind,
            "price_model": (
                "P = min(cap, scale * log1p(H) * S^alpha * (1 + boost * H/(H+halfsat)))"
            ),
            "price_scale": PRICE_SCALE,
            "price_scarcity_alpha": PRICE_SCARCITY_ALPHA,
            "price_cap": PRICE_CAP,
            "price_hours_boost": PRICE_HOURS_BOOST,
            "price_hours_halfsat": PRICE_HOURS_HALFSAT,
            "price_policy": "pawn_liquidity_log_compressed",
            "sell_time_model": "T = base + k * H^beta * S^gamma",
            "sell_time_base": SELL_TIME_BASE,
            "sell_time_k": SELL_TIME_K,
            "sell_time_beta": SELL_TIME_BETA,
            "sell_time_gamma": SELL_TIME_GAMMA,
        }

        prof = {
            "item_id": iid,
            "aegis_name": item.get("aegis_name"),
            "route_count": len(item_routes),
            "effective_source_count": None if n_eff is None else round(n_eff, 4),
            "route_kinds": sorted(kinds),
            "has_shop": 1 if shop_prices else 0,
            "min_shop_price": min_shop,
            "npc_buy_effective": npc_buy,
            "npc_sell_effective": npc_sell,
            "supply_open_per_hour": round(supply_open, 8),
            "best_items_per_hour": None if best_farm_iph is None else round(best_farm_iph, 8),
            "best_hours_per_item": None if best_h is None else round(best_h, 8),
            "pricing_hours": None if pricing_hours is None else round(pricing_hours, 8),
            "pricing_route_kind": pricing_route_kind,
            "best_route_id": (best_h_route or {}).get("route_id") if best_h_route else None,
            "best_farm_route_id": (best_farm or {}).get("route_id"),
            "rarity_neglog10": rarity,
            "access_friction_best": round(min(frictions), 4) if frictions else None,
            "combat_threat_best": round(min(threats), 6) if threats else None,
            "specialty_tier": spec_id,
            "farmer_pool_share": None if pool is None else round(pool, 6),
            "scarcity_factor": None if scarcity is None else round(scarcity, 6),
            "hour_weight": hour_weight if spec_id else None,
            "replacement_zeny": replacement_zeny,
            "effort_zeny_index": effort_zeny_index,
            "market_estimate_zeny": market_estimate_zeny,
            "sell_time_hours": sell_time_hours,
            "sell_time_bucket": sell_time_label,
            "dependency_fan_in": int(sum(fi.values())),
            "utility_tags": tags,
            "price_status": price_status,
            "acquisition_value_zeny": acq_zeny,
            "unreachable": unreachable,
            "confidence": round(sum(confs) / len(confs), 3) if confs else 0.0,
            "explanation": explanation,
        }
        profiles_raw.append(prof)
        if supply_open > 0:
            supply_values.append(supply_open)
        if best_h is not None and best_h > 0:
            hour_values.append(best_h)

    supply_sorted = sorted(supply_values)
    hour_sorted = sorted(hour_values)
    for prof in profiles_raw:
        sp = prof["supply_open_per_hour"]
        abund_p = _percentile_rank(supply_sorted, sp) if sp and sp > 0 else None
        h = prof["best_hours_per_item"]
        diff_p = _percentile_rank(hour_sorted, h) if h is not None and h > 0 else None
        prof["supply_percentile"] = None if abund_p is None else round(abund_p, 3)
        prof["abundance_tier"] = _tier(abund_p, ABUNDANCE_BANDS, "none")
        if not sp:
            prof["abundance_tier"] = "none"
        prof["difficulty_percentile"] = None if diff_p is None else round(diff_p, 3)
        prof["difficulty_tier"] = _tier(diff_p, DIFFICULTY_BANDS, "unknown")
        if h is None:
            prof["difficulty_tier"] = "shop" if prof["has_shop"] else "unknown"
        acq_items.append(prof)

    def _write(name: str, rows: list[dict[str, Any]]) -> Path:
        path = reports / name
        with path.open("w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return path

    p_mobs = _write("acq_mobs.jsonl", acq_mobs)
    p_maps = _write("acq_maps.jsonl", acq_maps)
    p_routes = _write("acq_routes.jsonl", routes)
    p_items = _write("acq_items.jsonl", acq_items)
    pricing_model = {
        "price_model": (
            "P = min(cap, scale * log1p(H) * S^alpha * (1 + boost * H/(H+halfsat)))"
        ),
        "price_scale": PRICE_SCALE,
        "price_scarcity_alpha": PRICE_SCARCITY_ALPHA,
        "price_cap": PRICE_CAP,
        "price_hours_boost": PRICE_HOURS_BOOST,
        "price_hours_halfsat": PRICE_HOURS_HALFSAT,
        "price_box_min_confidence": PRICE_BOX_MIN_CONFIDENCE,
        "zeny_per_hour_ref": ZENY_PER_HOUR_REF,
        "pricing_hours": (
            "min hours among mob_drop/map_drop/box_reward with resolved opener"
        ),
        "replacement_zeny": "pricing_hours * zeny_per_hour_ref (no hour_weight)",
        "scarcity_factor": "min(20, 1 / farmer_pool_share)",
        "sell_time_model": "T = base + k * H^beta * S^gamma",
        "sell_time_base": SELL_TIME_BASE,
        "sell_time_k": SELL_TIME_K,
        "sell_time_beta": SELL_TIME_BETA,
        "sell_time_gamma": SELL_TIME_GAMMA,
        "sell_time_buckets": {
            "horas": "< 24h",
            "dias": "24h .. < 7d",
            "semanas": "7d .. < 30d",
            "meses": ">= 30d",
        },
        "notes": [
            "No utility term",
            "Pawn liquidity; NPC farm remains zeny engine (small-H EV/h ≈ scale)",
            "Tail boost lifts MVP/camp waits toward ~100M cap without inflating trash",
            "No pricing_hours → untasable",
            "effort_zeny_index aliases replacement_zeny",
            "sell_time_hours includes fixed base before scarcity/effort term",
        ],
    }
    p_pricing = reports / "acq_pricing_model.json"
    p_pricing.write_text(json.dumps(pricing_model, indent=2) + "\n", encoding="utf-8")

    kind_counts: dict[str, int] = defaultdict(int)
    for r in routes:
        kind_counts[r["route_kind"]] += 1

    box_with_h = sum(
        1
        for r in routes
        if r["route_kind"] == "box_reward" and r.get("hours_per_item") is not None
    )
    specialty_mobs: dict[str, int] = {s["id"]: 0 for s in SPECIALTY}
    for m in acq_mobs:
        sid = m.get("specialty_tier")
        if sid in specialty_mobs:
            specialty_mobs[sid] += 1
    specialty_maps: dict[str, int] = {s["id"]: 0 for s in SPECIALTY}
    for m in acq_maps:
        sid = m.get("specialty_tier")
        if sid in specialty_maps:
            specialty_maps[sid] += 1

    return {
        "command": "analyze_acquisition_difficulty",
        "constants": {
            "hub_map": HUB_MAP,
            "zeny_per_hour_ref": ZENY_PER_HOUR_REF,
            "price_scale": PRICE_SCALE,
            "price_scarcity_alpha": PRICE_SCARCITY_ALPHA,
            "price_cap": PRICE_CAP,
            "price_hours_boost": PRICE_HOURS_BOOST,
            "price_hours_halfsat": PRICE_HOURS_HALFSAT,
            "price_model": (
                "P = min(cap, scale * log1p(H) * S^alpha * (1 + boost * H/(H+halfsat)))"
            ),
            "sell_time_model": "T = base + k * H^beta * S^gamma",
            "sell_time_base": SELL_TIME_BASE,
            "sell_time_k": SELL_TIME_K,
            "sell_time_beta": SELL_TIME_BETA,
            "sell_time_gamma": SELL_TIME_GAMMA,
            "reference_dps": REFERENCE_DPS,
            "specialty": SPECIALTY,
            "hp_tier_percentiles": HP_TIER_PERCENTILES,
            "hp_cuts": hp_cuts,
            "quest_friction_model": "dijkstra_gated_floor",
            "farm_pack_min_amount": FARM_PACK_MIN_AMOUNT,
            "price_policy": "pawn_liquidity_log_compressed",
            "zeny_farm_aggregates": "omitted_compute_downstream",
        },
        "counts": {
            "acq_mobs": len(acq_mobs),
            "acq_maps": len(acq_maps),
            "acq_routes": len(routes),
            "acq_items": len(acq_items),
            "routes_by_kind": dict(sorted(kind_counts.items())),
            "items_with_hours": sum(
                1 for p in acq_items if p["best_hours_per_item"] is not None
            ),
            "items_with_pricing_hours": sum(
                1 for p in acq_items if p.get("pricing_hours") is not None
            ),
            "items_with_market_estimate": sum(
                1 for p in acq_items if p.get("market_estimate_zeny") is not None
            ),
            "items_with_sell_time": sum(
                1 for p in acq_items if p.get("sell_time_hours") is not None
            ),
            "sell_time_buckets": {
                b: sum(1 for p in acq_items if p.get("sell_time_bucket") == b)
                for b in ("horas", "dias", "semanas", "meses")
            },
            "items_with_farm_supply": sum(
                1 for p in acq_items if p["supply_open_per_hour"] > 0
            ),
            "items_priced_shop": sum(1 for p in acq_items if p["price_status"] == "shop"),
            "items_unpriced": sum(1 for p in acq_items if p["price_status"] == "unpriced"),
            "box_routes_with_hours": box_with_h,
            "specialty_mobs": specialty_mobs,
            "specialty_maps": specialty_maps,
        },
        "wrote": [str(p_mobs), str(p_maps), str(p_routes), str(p_items), str(p_pricing)],
    }

"""Item Acquisition Analyzer — fixed derived layer over Master World reports.

Reads reports/*.jsonl (already extracted facts). Writes:
  reports/acq_mobs.jsonl
  reports/acq_routes.jsonl
  reports/acq_items.jsonl

Formulas and constants are closed. There is no runtime configuration.
Consumers read ozro_acq_* after sync; they must not re-derive these scores.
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
# Closed model constants (not configurable)
# ---------------------------------------------------------------------------

HUB_MAP = "prontera"
ZENY_PER_HOUR = 100_000
REFERENCE_DPS = 25_000.0
KILL_GAP_SECONDS = 1.5
DEFAULT_PERMANENT_RESPAWN_MS = 60_000
MAX_INDIRECT_DEPTH = 8

# Map channel → supply weight for farm λ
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
    """Normalize stored chance to probability in [0, 1]."""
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
    # Heuristic: values > 1 look like per_10000 (common in this dataset)
    if c > 1.0:
        return min(1.0, c / 10000.0)
    return min(1.0, c)


def _percentile_rank(sorted_vals: list[float], value: float | None) -> float | None:
    if value is None or not sorted_vals:
        return None
    # fraction of values strictly less + half of equals
    lo = 0
    hi = len(sorted_vals)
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
    if m.get("is_town"):
        return "field"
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


def _combat_threat(
    mob: dict[str, Any],
    skill_count: int,
    summon_count: int,
) -> float | None:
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


def _kills_per_hour(hp: float | None) -> float | None:
    if hp is None or hp < 0:
        return None
    ttk = (hp / REFERENCE_DPS) + KILL_GAP_SECONDS
    if ttk <= 0:
        return None
    return 3600.0 / ttk


def _utility_tags(item: dict[str, Any], fan_in_craft: int, fan_in_barter: int, fan_in_box: int) -> list[str]:
    tags: list[str] = []
    t = str(item.get("type") or "")
    tl = t.lower()
    if item.get("is_costume"):
        tags.append("cosmetic")
    if tl == "card":
        tags.append("combat")
    elif tl in {"weapon", "armor", "shadowgear", "shadowgear"}:
        tags.append("combat")
    elif tl in {"healing", "usable", "delayconsume", "delayconsume"}:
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
    # unique preserve order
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

    # Distances from hub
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

    # Skill / summon counts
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

    # --- acq_mobs ---
    acq_mobs: list[dict[str, Any]] = []
    mob_metrics: dict[int, dict[str, Any]] = {}
    for mob_id, mob in mobs.items():
        mid = int(mob_id)
        hp = _as_float(mob.get("hp_effective"))
        if hp is None:
            hp = _as_float(mob.get("hp_base"))
        threat = _combat_threat(mob, skill_counts.get(mid, 0), summon_counts.get(mid, 0))
        kph = _kills_per_hour(hp)
        row = {
            "mob_id": mid,
            "aegis_name": mob.get("aegis_name"),
            "level": mob.get("level"),
            "hp_effective": hp,
            "hp_status": mob.get("hp_status"),
            "is_boss": 1
            if (mob.get("is_mvp") or str(mob.get("mob_class") or "") == "Boss")
            else 0,
            "skill_count": skill_counts.get(mid, 0),
            "summon_count": summon_counts.get(mid, 0),
            "combat_threat": None if threat is None else round(threat, 6),
            "kills_per_hour": None if kph is None else round(kph, 6),

        }
        mob_metrics[mid] = row
        acq_mobs.append(row)

    # Spawn capacity: (mob_id, map_id) → encounters/hour, channel, bossish
    spawn_capacity: dict[tuple[int, str], dict[str, Any]] = {}
    mob_total_encounters: dict[int, float] = defaultdict(float)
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
        unit = row.get("respawn_unit")
        if rmin is None:
            respawn_ms = DEFAULT_PERMANENT_RESPAWN_MS
            respawn_assumed = 1
        else:
            # Prefer average when max present
            if rmax is not None and rmax > 0:
                respawn_ms = (rmin + rmax) / 2.0
            else:
                respawn_ms = float(rmin)
            if unit and str(unit) != "ms":
                # unexpected; treat as ms anyway (dataset uses ms)
                pass
            respawn_assumed = 0
        respawn_s = max(respawn_ms / 1000.0, 0.001)
        encounters = amount * 3600.0 / respawn_s
        channel = _map_channel(maps, map_id)
        key = (mid, map_id)
        cur = spawn_capacity.get(key)
        if cur is None:
            spawn_capacity[key] = {
                "encounters_per_hour": encounters,
                "channel": channel,
                "access_weight": ACCESS_WEIGHT.get(channel, 0.5),
                "respawn_assumed": respawn_assumed,
                "boss_spawn": 1
                if (row.get("spawn_kind") == "boss_monster" or row.get("boss_flag"))
                else 0,
            }
        else:
            cur["encounters_per_hour"] += encounters
            cur["respawn_assumed"] = max(cur["respawn_assumed"], respawn_assumed)
            if row.get("spawn_kind") == "boss_monster" or row.get("boss_flag"):
                cur["boss_spawn"] = 1
        # open supply only weights non-zero access
        w = ACCESS_WEIGHT.get(channel, 0.5)
        mob_total_encounters[mid] += encounters * w

    # Dependency fan-in / craft edges
    fan_in: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    craft_mats: dict[str, list[dict[str, Any]]] = defaultdict(list)  # recipe_id → mats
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
        # craft/barter: from=material consumed, to=result/offer
        # box_contains: from=opener/box item, to=content
        if kind == "craft_consume" and from_id is not None:
            fan_in[from_id]["craft"] += 1
        elif kind == "barter_consume" and from_id is not None:
            fan_in[from_id]["barter"] += 1
        elif kind == "box_contains" and to_id is not None:
            fan_in[to_id]["box"] += 1
        elif kind == "combo_member" and to_id is not None:
            fan_in[to_id]["combo"] += 1

    # Boxes
    box_rewards_by_item: dict[int, list[dict[str, Any]]] = defaultdict(list)
    box_rewards_by_box: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in _iter_jsonl(reports / "box_rewards.jsonl"):
        iid = _as_int(row.get("item_id"), None)
        bid = row.get("box_id")
        if iid is not None:
            box_rewards_by_item[iid].append(row)
        if bid:
            box_rewards_by_box[str(bid)].append(row)
    openers_by_box: dict[str, list[int]] = defaultdict(list)
    for row in _iter_jsonl(reports / "box_item_links.jsonl"):
        bid = row.get("box_id")
        oid = _as_int(row.get("item_id"), None)
        if bid and oid is not None:
            openers_by_box[str(bid)].append(oid)

    # Barters: offer item ← required items
    barter_offers: dict[int, list[dict[str, Any]]] = defaultdict(list)
    barter_reqs: dict[str, list[dict[str, Any]]] = defaultdict(list)  # barter_item_id → reqs
    barter_meta = _load_jsonl_map(reports / "barters.jsonl", "barter_id")
    for row in _iter_jsonl(reports / "barter_required_items.jsonl"):
        bi = row.get("barter_item_id")
        if bi:
            barter_reqs[str(bi)].append(row)
    for row in _iter_jsonl(reports / "barter_items.jsonl"):
        iid = _as_int(row.get("item_id"), None)
        if iid is not None:
            barter_offers[iid].append(row)

    # Shops
    shops = _load_jsonl_map(reports / "npc_shops.jsonl", "shop_id")
    shop_items_by_item: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in _iter_jsonl(reports / "npc_shop_items.jsonl"):
        iid = _as_int(row.get("item_id"), None)
        if iid is not None:
            shop_items_by_item[iid].append(row)

    # --- Build farm routes from drops ---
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
                "access_hops": None,
                "access_channel": "other",
                "access_weight": 0.0,
            }
        mid = str(map_id)
        reachable = 1 if mid in friction_from_hub else 0
        # Maps marked inaccessible stay unreachable even if distance exists
        mrow = maps.get(mid) or {}
        if mrow.get("is_accessible") is False:
            reachable = 0
        channel = _map_channel(maps, mid)
        return {
            "map_id": mid,
            "access_reachable": reachable,
            "access_friction": friction_from_hub.get(mid) if reachable else None,
            "access_hops": hops_from_hub.get(mid) if reachable else None,
            "access_channel": channel,
            "access_weight": ACCESS_WEIGHT.get(channel, 0.5) if reachable else 0.0,
        }

    for drop in _iter_jsonl(reports / "drops.jsonl"):
        item_id = _as_int(drop.get("item_id"), None)
        mob_id = _as_int(drop.get("mob_id"), None)
        if item_id is None or mob_id is None:
            continue
        if item_id not in items:
            continue
        p = _chance_to_p(drop.get("chance_effective"), drop.get("rate_unit"))
        qty = 1.0
        is_map = bool(drop.get("is_map_bonus") or drop.get("drop_category") == "map_specific")
        map_filter = str(drop["map_id"]) if drop.get("map_id") else None

        # Candidate spawn sites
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
        kph = mm.get("kills_per_hour")
        threat = mm.get("combat_threat")

        if not sites:
            # Drop exists but no permanent farm spawn — still record unreachable farm route
            access = _access_fields(map_filter)
            rid = _eid("route", "mob_drop", drop.get("drop_id"), "nospawn")
            row = {
                "route_id": rid,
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
                "kills_per_hour_cap": kph,
                "items_per_hour": None,
                "hours_per_item": None,
                "shop_price": None,
                "confidence": 0.35,
                "flags": ["no_permanent_spawn"],

                **access,
            }
            _add_route(row)
            continue

        for map_id, cap in sites:
            access = _access_fields(map_id)
            encounters = float(cap["encounters_per_hour"])
            # Combat-limited throughput on this site
            if kph is not None:
                throughput = min(encounters, float(kph))
            else:
                throughput = encounters
            w = float(access["access_weight"] or 0.0)
            if not access["access_reachable"]:
                iph = None
                hpi = None
                conf = 0.4
                flags = ["unreachable_from_hub"]
            elif p is None:
                iph = None
                hpi = None
                conf = 0.4
                flags = ["unknown_probability"]
            else:
                iph = w * throughput * p * qty
                hpi = (1.0 / iph) if iph > 0 else None
                conf = 0.9
                flags = []
                if cap.get("respawn_assumed"):
                    flags.append("respawn_assumed")
                    conf -= 0.05
                if kph is None:
                    flags.append("hp_unknown_no_kill_cap")
                    conf -= 0.1
            if cap.get("boss_spawn"):
                flags.append("boss_spawn")
            rid = _eid("route", "mob_drop", drop.get("drop_id"), map_id)
            row = {
                "route_id": rid,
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
                "kills_per_hour_cap": None if kph is None else round(float(kph), 6),
                "items_per_hour": None if iph is None else round(iph, 8),
                "hours_per_item": None if hpi is None else round(hpi, 8),
                "shop_price": None,
                "confidence": round(max(0.05, conf), 3),
                "flags": flags,

                **access,
            }
            _add_route(row)

    # Shop routes — JSONL may repeat the same shop_id+item_id (list_index is sync-only).
    # Keep one route per (shop_id, item_id): lowest positive price_effective.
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
        map_id = shop.get("map_id")
        access = _access_fields(map_id if map_id else None)
        price = srow.get("_price")
        hpi = None
        if price is not None and access["access_reachable"]:
            hpi = float(price) / float(ZENY_PER_HOUR)
        rid = _eid("route", "npc_shop", shop_id, item_id)
        row = {
            "route_id": rid,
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
            "kills_per_hour_cap": None,
            "items_per_hour": None if hpi is None or hpi <= 0 else round(1.0 / hpi, 8),
            "hours_per_item": None if hpi is None else round(hpi, 8),
            "shop_price": price,
            "confidence": 0.95 if price is not None else 0.7,
            "flags": [] if price is not None else ["missing_price"],

            **access,
        }
        if not access["access_reachable"]:
            row["flags"] = list(row["flags"]) + ["unreachable_from_hub"]
            row["confidence"] = 0.5
        _add_route(row)

    # Quest / npc reward routes (availability only — no reliable rate)
    for acq in _iter_jsonl(reports / "acquisition_outputs.jsonl"):
        st = acq.get("source_type")
        if st not in {"quest_drop", "npc_reward"}:
            continue
        item_id = _as_int(acq.get("item_id"), None)
        if item_id is None or item_id not in items:
            continue
        access = _access_fields(acq.get("map_id"))
        p = _chance_to_p(acq.get("probability"), acq.get("probability_unit"))
        rid = _eid("route", st, acq.get("acquisition_output_id"), acq.get("list_index"))
        row = {
            "route_id": rid,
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
            "kills_per_hour_cap": None,
            "items_per_hour": None,
            "hours_per_item": None,
            "shop_price": None,
            "confidence": 0.45 if p is not None else 0.3,
            "flags": ["no_throughput_model"],

            **access,
        }
        _add_route(row)

    # Memoized best farm hours (direct farm routes only) for indirect resolution
    def _best_direct_farm_hours(item_id: int) -> tuple[float | None, dict[str, Any] | None]:
        best_h: float | None = None
        best_r: dict[str, Any] | None = None
        for r in routes_by_item.get(item_id, []):
            if r["route_kind"] not in {"mob_drop", "map_drop"}:
                continue
            h = r.get("hours_per_item")
            if h is None:
                continue
            if best_h is None or h < best_h:
                best_h = h
                best_r = r
        return best_h, best_r

    hours_cache: dict[int, float | None] = {}
    visiting: set[int] = set()

    def _resolve_hours(item_id: int, depth: int = 0) -> float | None:
        if item_id in hours_cache:
            return hours_cache[item_id]
        if item_id in visiting or depth > MAX_INDIRECT_DEPTH:
            return None
        visiting.add(item_id)
        candidates: list[float] = []

        # Direct farm
        h_farm, _ = _best_direct_farm_hours(item_id)
        if h_farm is not None:
            candidates.append(h_farm)

        # Shop: convert zeny price to equivalent hours (never 0 — keeps craft chains honest)
        shop_eq: float | None = None
        for r in routes_by_item.get(item_id, []):
            if r["route_kind"] != "npc_shop":
                continue
            price = r.get("shop_price")
            if price is None:
                continue
            eq = float(price) / float(ZENY_PER_HOUR)
            if shop_eq is None or eq < shop_eq:
                shop_eq = eq
        if shop_eq is not None:
            candidates.append(shop_eq)

        # Craft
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

        # Box: opener hours / p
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
            opener_h: float | None = None
            for oid in openers:
                oh = _resolve_hours(oid, depth + 1)
                if oh is None:
                    continue
                if opener_h is None or oh < opener_h:
                    opener_h = oh
            if opener_h is not None:
                amt = _as_float(reward.get("amount"), 1.0) or 1.0
                candidates.append((opener_h / p) / max(amt, 1.0))

        # Barter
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
                    total += float(zeny) / float(ZENY_PER_HOUR)
                candidates.append(total)

        visiting.discard(item_id)
        best = min(candidates) if candidates else None
        hours_cache[item_id] = best
        return best

    # Materialize craft / box / barter routes with resolved hours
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
            route = {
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
                    "known"
                    if sp is not None and status != "variable"
                    else "unknown"
                ),
                "quantity_expected": None if sp is None else round(sp * (_as_float(recipe.get("result_amount"), 1.0) or 1.0), 10),
                "spawn_encounters_per_hour": None,
                "combat_threat": None,
                "kills_per_hour_cap": None,
                "items_per_hour": None if hpi is None or hpi <= 0 else round(1.0 / hpi, 8),
                "hours_per_item": None if hpi is None else round(hpi, 8),
                "shop_price": None,
                "confidence": conf,
                "flags": flags,

                **_access_fields(None),
            }
            _add_route(route)

    for item_id, rewards in box_rewards_by_item.items():
        if item_id not in items:
            continue
        for reward in rewards:
            bid = reward.get("box_id")
            if not bid:
                continue
            p = _chance_to_p(reward.get("chance_effective"), reward.get("chance_unit"))
            flags = []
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
                    oh = _resolve_hours(oid)
                    if oh is None:
                        continue
                    if opener_h is None or oh < opener_h:
                        opener_h = oh
                if opener_h is not None:
                    amt = _as_float(reward.get("amount"), 1.0) or 1.0
                    hpi = (opener_h / p) / max(amt, 1.0)
                else:
                    flags.append("unresolved_opener")
                    conf = min(conf, 0.4)
            elif not openers:
                flags.append("no_opener_link")
                conf = min(conf, 0.4)
            route = {
                "route_id": _eid("route", "box_reward", bid, item_id, reward.get("reward_id")),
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
                "kills_per_hour_cap": None,
                "items_per_hour": None if hpi is None or hpi <= 0 else round(1.0 / hpi, 8),
                "hours_per_item": None if hpi is None else round(hpi, 8),
                "shop_price": None,
                "confidence": conf,
                "flags": flags,

                **_access_fields(None),
            }
            _add_route(route)

    for item_id, offers in barter_offers.items():
        if item_id not in items:
            continue
        for offer in offers:
            bi = str(offer.get("barter_item_id") or "")
            meta = barter_meta.get(offer.get("barter_id")) or {}
            # barters may lack map; leave access unknown
            access = _access_fields(meta.get("map_name") if meta.get("map_name") in maps else None)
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
                    hpi = total
                else:
                    flags.append("unresolved_requirements")
                    conf = 0.4
            zeny = _as_int(offer.get("zeny"), 0) or 0
            route = {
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
                "kills_per_hour_cap": None,
                "items_per_hour": None if hpi is None or hpi <= 0 else round(1.0 / hpi, 8),
                "hours_per_item": None if hpi is None else round(hpi, 8),
                "shop_price": zeny if zeny > 0 else None,
                "confidence": conf,
                "flags": flags,

                **access,
            }
            _add_route(route)

    # --- Item profiles ---
    acq_items: list[dict[str, Any]] = []
    supply_values: list[float] = []
    hour_values: list[float] = []
    threat_values: list[float] = []

    profiles_raw: list[dict[str, Any]] = []
    for item_id, item in items.items():
        iid = int(item_id)
        item_routes = routes_by_item.get(iid, [])
        farm_lambdas: list[float] = []
        all_hours: list[tuple[float, dict[str, Any]]] = []
        shop_prices: list[int] = []
        threats: list[float] = []
        frictions: list[float] = []
        kinds: set[str] = set()
        confs: list[float] = []
        best_farm: dict[str, Any] | None = None
        best_farm_iph: float | None = None

        for r in item_routes:
            kinds.add(r["route_kind"])
            confs.append(float(r.get("confidence") or 0.0))
            if r.get("combat_threat") is not None:
                threats.append(float(r["combat_threat"]))
            if r.get("access_friction") is not None and r.get("access_reachable"):
                frictions.append(float(r["access_friction"]))
            if r["route_kind"] in {"mob_drop", "map_drop"} and r.get("items_per_hour"):
                iph = float(r["items_per_hour"])
                farm_lambdas.append(iph)
                if best_farm_iph is None or iph > best_farm_iph:
                    best_farm_iph = iph
                    best_farm = r
            if r.get("hours_per_item") is not None:
                all_hours.append((float(r["hours_per_item"]), r))
            if r["route_kind"] == "npc_shop" and r.get("shop_price") is not None:
                shop_prices.append(int(r["shop_price"]))

        # Also include resolved recursive hours if better
        resolved = _resolve_hours(iid)
        if resolved is not None:
            # synthetic if not already present
            if not any(abs(h - resolved) < 1e-9 for h, _ in all_hours):
                all_hours.append((resolved, {"route_id": None, "route_kind": "resolved_best"}))

        supply_open = sum(farm_lambdas) if farm_lambdas else 0.0
        n_eff = _effective_sources(farm_lambdas)
        best_h = min((h for h, _ in all_hours), default=None)
        best_h_route = None
        if best_h is not None:
            for h, r in all_hours:
                if h == best_h:
                    best_h_route = r
                    break

        min_shop = min(shop_prices) if shop_prices else None
        rarity = None
        if best_farm and best_farm.get("probability") is not None:
            p = float(best_farm["probability"])
            if p > 0:
                rarity = round(max(0.0, -math.log10(p)), 6)

        fi = fan_in.get(iid, {})
        tags = _utility_tags(item, fi.get("craft", 0), fi.get("barter", 0), fi.get("box", 0))

        # Acquisition zeny: min(hours*Z_H, shop_price) among known
        zeny_candidates: list[float] = []
        if best_h is not None:
            zeny_candidates.append(best_h * ZENY_PER_HOUR)
        if min_shop is not None:
            zeny_candidates.append(float(min_shop))
        acq_zeny = min(zeny_candidates) if zeny_candidates else None

        has_any_source = bool(item_routes) or resolved is not None
        unreachable = 1 if (not has_any_source) else 0
        # Unreachable farm but shop exists is still reachable
        if min_shop is not None:
            unreachable = 0
        if best_h is not None:
            unreachable = 0

        explanation = {
            "best_route_kind": (best_h_route or {}).get("route_kind") if best_h_route else None,
            "best_route_id": (best_h_route or {}).get("route_id") if best_h_route else None,
            "best_farm_route_id": (best_farm or {}).get("route_id"),
            "best_farm_map_id": (best_farm or {}).get("map_id"),
            "best_farm_mob_id": (best_farm or {}).get("mob_id"),
            "route_kinds": sorted(kinds),
            "hub": HUB_MAP,
            "zeny_per_hour": ZENY_PER_HOUR,
        }

        prof = {
            "item_id": iid,
            "aegis_name": item.get("aegis_name"),
            "route_count": len(item_routes),
            "effective_source_count": None if n_eff is None else round(n_eff, 4),
            "route_kinds": sorted(kinds),
            "has_shop": 1 if shop_prices else 0,
            "min_shop_price": min_shop,
            "supply_open_per_hour": round(supply_open, 8),
            "best_items_per_hour": None if best_farm_iph is None else round(best_farm_iph, 8),
            "best_hours_per_item": None if best_h is None else round(best_h, 8),
            "best_route_id": (best_h_route or {}).get("route_id") if best_h_route else None,
            "best_farm_route_id": (best_farm or {}).get("route_id"),
            "rarity_neglog10": rarity,
            "access_friction_best": round(min(frictions), 4) if frictions else None,
            "combat_threat_best": round(min(threats), 6) if threats else None,
            "dependency_fan_in": int(sum(fi.values())),
            "utility_tags": tags,
            "acquisition_value_zeny": None if acq_zeny is None else int(round(acq_zeny)),
            "unreachable": unreachable,
            "confidence": round(sum(confs) / len(confs), 3) if confs else 0.0,
            "explanation": explanation,

        }
        profiles_raw.append(prof)
        if supply_open > 0:
            supply_values.append(supply_open)
        if best_h is not None and best_h > 0:
            hour_values.append(best_h)
        if prof["combat_threat_best"] is not None:
            threat_values.append(float(prof["combat_threat_best"]))

    supply_sorted = sorted(supply_values)
    hour_sorted = sorted(hour_values)
    # Difficulty percentile: higher hours → harder
    for prof in profiles_raw:
        sp = prof["supply_open_per_hour"]
        # abundance: higher supply → higher percentile
        if sp and sp > 0:
            abund_p = _percentile_rank(supply_sorted, sp)
        else:
            abund_p = None
        h = prof["best_hours_per_item"]
        if h is not None and h > 0:
            diff_p = _percentile_rank(hour_sorted, h)
        else:
            diff_p = None
        prof["supply_percentile"] = None if abund_p is None else round(abund_p, 3)
        prof["abundance_tier"] = _tier(abund_p, ABUNDANCE_BANDS, "none")
        if not sp:
            prof["abundance_tier"] = "none"
        prof["difficulty_percentile"] = None if diff_p is None else round(diff_p, 3)
        prof["difficulty_tier"] = _tier(diff_p, DIFFICULTY_BANDS, "unknown")
        if h is None:
            prof["difficulty_tier"] = "unknown" if not prof["has_shop"] else "shop"
        acq_items.append(prof)

    # Deduplicate routes by route_id (stable: first wins)
    uniq_routes: list[dict[str, Any]] = []
    seen_route_ids: set[str] = set()
    for r in routes:
        rid = r["route_id"]
        if rid in seen_route_ids:
            continue
        seen_route_ids.add(rid)
        uniq_routes.append(r)
    routes = uniq_routes

    # Write outputs
    def _write(name: str, rows: list[dict[str, Any]]) -> Path:
        path = reports / name
        with path.open("w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return path

    p_mobs = _write("acq_mobs.jsonl", acq_mobs)
    p_routes = _write("acq_routes.jsonl", routes)
    p_items = _write("acq_items.jsonl", acq_items)

    kind_counts: dict[str, int] = defaultdict(int)
    for r in routes:
        kind_counts[r["route_kind"]] += 1

    return {
        "command": "analyze_acquisition_difficulty",

        "constants": {
            "hub_map": HUB_MAP,
            "zeny_per_hour": ZENY_PER_HOUR,
            "reference_dps": REFERENCE_DPS,
            "kill_gap_seconds": KILL_GAP_SECONDS,
            "default_permanent_respawn_ms": DEFAULT_PERMANENT_RESPAWN_MS,
            "access_weight": ACCESS_WEIGHT,
        },
        "counts": {
            "acq_mobs": len(acq_mobs),
            "acq_routes": len(routes),
            "acq_items": len(acq_items),
            "routes_by_kind": dict(sorted(kind_counts.items())),
            "items_with_hours": sum(1 for p in acq_items if p["best_hours_per_item"] is not None),
            "items_with_farm_supply": sum(1 for p in acq_items if p["supply_open_per_hour"] > 0),
            "items_unreachable": sum(1 for p in acq_items if p["unreachable"]),
            "items_shop_only_or_shop": sum(1 for p in acq_items if p["has_shop"]),
        },
        "wrote": [str(p_mobs), str(p_routes), str(p_items)],
    }

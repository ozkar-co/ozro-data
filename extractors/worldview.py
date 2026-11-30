"""World map overlay — canvases, hitboxes, dungeon markers.

Source of truth for geometry lives in seeds/worldview/worldview.json
(migrated from ozro-site assets; originally client worldviewdata_* + OzRo overlays).
Binary world images stay on the site under /assets/world/images/.

Access depth is NOT extracted here — consumers use ozro_map_distances.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from discovery.scan import _load_extractor_config

_SEED_REL = Path("seeds/worldview/worldview.json")


def _provenance_id(domain: str, record_id: str, source_path: str) -> str:
    raw = f"{domain}|{record_id}|{source_path}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _image_asset(image: str | None) -> str | None:
    if not image:
        return None
    # Normalize site URLs to asset basename only.
    name = str(image).rstrip("/").split("/")[-1]
    return name or None


def extract_worldview(project_root: Path | None = None) -> dict[str, Any]:
    root = project_root or Path(__file__).resolve().parents[1]
    cfg = _load_extractor_config(root)
    reports_dir = root / cfg["output"]["reports_dir"]
    reports_dir.mkdir(parents=True, exist_ok=True)

    seed_path = root / _SEED_REL
    if not seed_path.is_file():
        raise FileNotFoundError(f"Missing worldview seed: {seed_path}")

    doc = json.loads(seed_path.read_text(encoding="utf-8"))
    source_rel = str(_SEED_REL).replace("\\", "/")
    generated_at = doc.get("generatedAt")
    schema_version = doc.get("schemaVersion")
    source_meta = doc.get("source") or {}

    known_maps: set[str] = set()
    maps_path = reports_dir / "maps.jsonl"
    if maps_path.is_file():
        for line in maps_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                known_maps.add(json.loads(line)["map_id"])

    worlds: list[dict[str, Any]] = []
    worldview_maps: list[dict[str, Any]] = []
    worldview_dungeons: list[dict[str, Any]] = []
    missing_catalog = 0

    for sort_order, world in enumerate(doc.get("worlds") or []):
        if not isinstance(world, dict):
            continue
        world_id = str(world.get("id") or "").strip()
        if not world_id:
            continue

        worlds.append(
            {
                "world_id": world_id,
                "name": world.get("name"),
                "table_name": world.get("table"),
                "dungeon_table": world.get("dungeonTable"),
                "image_asset": _image_asset(world.get("image")),
                "image_width": world.get("imageWidth"),
                "image_height": world.get("imageHeight"),
                "available": bool(world.get("available")),
                "sort_order": sort_order,
                "schema_version": schema_version,
                "generated_at": generated_at,
                "source": source_meta,
                "provenance_id": _provenance_id("worldview", world_id, source_rel),
            }
        )

        for entry in world.get("maps") or []:
            if not isinstance(entry, dict):
                continue
            map_id = str(entry.get("map") or "").strip()
            if not map_id:
                continue
            in_catalog = map_id in known_maps if known_maps else None
            if known_maps and not in_catalog:
                missing_catalog += 1
            worldview_maps.append(
                {
                    "world_id": world_id,
                    "map_id": map_id,
                    "region": entry.get("region"),
                    "msg_id": entry.get("msg"),
                    "x1": entry.get("x1"),
                    "y1": entry.get("y1"),
                    "x2": entry.get("x2"),
                    "y2": entry.get("y2"),
                    "level_text": entry.get("level") if entry.get("level") != "" else None,
                    "display_name": entry.get("name") or map_id,
                    "available": bool(entry.get("available", True)),
                    "in_maps_catalog": in_catalog,
                    "provenance_id": _provenance_id(
                        "worldview_map", f"{world_id}|{map_id}", source_rel
                    ),
                }
            )

        for dungeon in world.get("dungeons") or []:
            if not isinstance(dungeon, dict):
                continue
            dungeon_id = dungeon.get("id")
            if dungeon_id is None:
                continue
            marker_id = int(dungeon_id)
            worldview_dungeons.append(
                {
                    "world_id": world_id,
                    "dungeon_marker_id": marker_id,
                    "msg_id": dungeon.get("msg"),
                    "x1": dungeon.get("x1"),
                    "y1": dungeon.get("y1"),
                    "x2": dungeon.get("x2"),
                    "y2": dungeon.get("y2"),
                    "level_text": dungeon.get("level") if dungeon.get("level") != "" else None,
                    "display_name": dungeon.get("name"),
                    "provenance_id": _provenance_id(
                        "worldview_dungeon",
                        f"{world_id}|{marker_id}",
                        source_rel,
                    ),
                }
            )

    w_path = reports_dir / "worldviews.jsonl"
    with w_path.open("w", encoding="utf-8") as f:
        for row in worlds:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    m_path = reports_dir / "worldview_maps.jsonl"
    with m_path.open("w", encoding="utf-8") as f:
        for row in worldview_maps:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    d_path = reports_dir / "worldview_dungeons.jsonl"
    with d_path.open("w", encoding="utf-8") as f:
        for row in worldview_dungeons:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    summary = {
        "domain": "worldview",
        "world_count": len(worlds),
        "map_hitbox_rows": len(worldview_maps),
        "dungeon_marker_rows": len(worldview_dungeons),
        "maps_missing_catalog": missing_catalog,
        "seed": source_rel,
        "note": (
            "Hitboxes from seeds/worldview (OzRo overlay over client worldviewdata). "
            "Access depth → ozro_map_distances. Images stay on ozro-site assets."
        ),
        "wrote": [str(w_path), str(m_path), str(d_path)],
    }
    summary_path = reports_dir / "worldview_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    summary["summary_path"] = str(summary_path)
    return summary

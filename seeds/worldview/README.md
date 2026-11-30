# Worldview seed

Canonical hitbox overlay for the encyclopedia world map.

- **Source file:** `worldview.json` (migrated from ozro-site; originally client `worldviewdata_*` + OzRo overlays).
- **Extractor:** `python3 pipeline.py extract worldview`
- **Tables:** `ozro_worldviews`, `ozro_worldview_maps`, `ozro_worldview_dungeons`
- **Not here:** access depth (`ozro_map_distances`), binary canvas images (ozro-site `/assets/world/images/`).

After extract, apply schema (creates new tables) and sync:

```bash
.venv/bin/python pipeline.py schema   # CREATE IF NOT EXISTS
.venv/bin/python pipeline.py sync     # full-replace all ozro_* from reports/
```

A future GRF lub parse + OzRo overlay can replace this seed without changing the table contract.

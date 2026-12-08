# Worldview seed

Hitbox overlay for the encyclopedia world map.

- **Source:** `worldview.json`
- **Extract:** `python3 pipeline.py extract worldview`
- **Tables:** `ozro_worldviews`, `ozro_worldview_maps`, `ozro_worldview_dungeons`
- **Elsewhere:** access depth in `ozro_map_distances`; canvas images in ozro-site `/assets/world/images/`

After extract, `schema` + `sync` (or `./rebuild.sh`) load the tables.

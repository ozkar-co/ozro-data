# Extract coverage (source → JSONL → SQL)

SQL only persists what extractors write to `reports/*.jsonl`. A missing YAML field means it was never mapped into the extract — not a sync bug.

Client item descriptions / lore are not in SQL (translations).

---

## Items (`item_db_*.yml` → `items.jsonl` / `ozro_items`)

| YAML field | Status | Where |
|---|---|---|
| Id, AegisName, Name, Type, SubType, Buy/Sell, Weight, Attack, MagicAttack, Defense, Range, Slots, Weapon/ArmorLevel, EquipLevel*, Refineable, View, Flags, Jobs, Locations | OK | `ozro_items` |
| Script / EquipScript / UnEquipScript | OK | `ozro_item_scripts` |
| Trade.* | OK | `ozro_item_restrictions` |
| Classes, Gender, Gradable, Delay, NoUse, Stack | OK | `ozro_items` columns |
| Client item descriptions | Not in dataset | translations |

---

## Mobs (`mob_db.yml` → `mobs.jsonl`)

| Area | Status |
|---|---|
| Core stats, HP/EXP effective, element/race/size, modes + modes_effective, drops → `ozro_mob_drops` | OK |
| GroupId / Title | OK — in `stats.group_id` / `stats.title` |

---

## Skills (`skill_db.yml` → `skills.jsonl` / `ozro_skills`)

| Field / area | Status | Where |
|---|---|---|
| Id, Name (aegis), Description, MaxLevel, Type, TargetType | OK | `ozro_skills` |
| `aegis_prefix`, Flags, `is_quest`, `is_platinum` | OK | `ozro_skills` |
| Requires.ItemCost | OK | `ozro_skill_item_costs` |
| NPC teachers (platinum) | OK | `ozro_skill_teachers` |
| Sp/Hp/cast timings per level | Not extracted | — |

---

## Other domains

| Domain | Notes |
|---|---|
| Quests / instances | Top-level YAML keys covered; nested targets/drops in child tables |
| Quest groups | `script_transition` + `same_title_contig`; NPC `same_id` / `same_file` |
| Enchantments | Targets / options / perfect / upgrades / materials |
| Boxes / barters / recipes / random options | Child JSONL tables |
| NPC script rewards | Literal `getitem` / `getitem2` only (variables omitted) |

Extractors use explicit field maps. Anything not listed never reaches JSONL/SQL.

# ozro-data

Master World Dataset for OzRo. Closed as-is.

Extracts rAthena + client sources to `reports/*.jsonl`, then syncs into MySQL tables `ozro_*`.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
# config/database.yml → MySQL DSN (keep table_prefix: ozro_)
./rebuild.sh
```

`./rebuild.sh` runs discover → resolve → extracts → acquisition analyze → `schema --reset` → `sync`.

Master JSONL and `sync_summary.json` are build outputs (not versioned). Client inventory under `reports/client_*` is kept in git for extract inputs.

| | |
|---|---|
| Consumer reference | [`DATA.md`](DATA.md) |
| Source → JSONL coverage | [`database/EXTRACT_COVERAGE.md`](database/EXTRACT_COVERAGE.md) |
| Schema | `database/schema/001_master.sql` |
| Paths / order | `config/extractor.yml`, `config/extractor_deps.yml` |

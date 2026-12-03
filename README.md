# LA Plus

California unclaimed-property workspace. The freshness pipeline below keeps a local inventory current from the State Controller bulk download. It does not file claims, contact owners, or send outreach.

## CA unclaimed-property freshness

Official catalog, refreshed every Thursday: <https://sco.ca.gov/upd_download_property_records.html>

The job reads that page, downloads the All Records zip and the value-band zips linked there, checks size and sha256, and upserts rows by `property_id`. Value-band files are manifested every run. The default upsert uses the All Records file when it is present, so a single band cannot mark the rest of the inventory no-longer-listed. A `property_id` that disappears from that snapshot is marked `no_longer_listed`. It is not deleted.

The inventory database is separate from the app's `data.sqlite`. The default path is `data/ca-freshness/inventory.sqlite` in this checkout. `DATABASE_PATH` overrides it. The job refuses to open or create a database under:

- `/home/workspace/Archive/LostAssets`
- `/var/lib/lostassets`
- `/home/lostassets/LostAssets`
- `/home/quanta/QuantaCore`

Heir review uses the existing reclaim and probate tables (`reclaim_iq_cases`, `probate_underwriting_cases`, `probate_score_history`) when those rows are in the target database, plus `data/lite-heir-records.json`. Matches are flags for a person to review. The swarm step only writes a summary.

### Run the job

From this repository:

```bash
export DATABASE_PATH="$PWD/data/ca-freshness/inventory.sqlite"
export OLLAMA_API_KEY="the key from your secret store"
# optional: export OLLAMA_BASE_URL="https://ollama.com/v1"
# optional: export OLLAMA_MODEL="deepseek-v4.1-flash"
python3 -m ca_freshness.job --require-swarm
```

The swarm defaults to Ollama Cloud at `https://ollama.com/v1` with model `deepseek-v4.1-flash`. `OLLAMA_API_KEY` is sent only as a bearer token to `{base}/chat/completions`. The process does not print it. `deepseek-v4.1-flash:1017` and `deepseek-v4-pro:0813` are used only when `OLLAMA_MODEL` names one of them. Omit `--require-swarm` to refresh the inventory when the key is not set; the report then keeps the deterministic counts and heir flags and records the swarm as skipped.

A different OpenAI-compatible provider is used only when `CA_FRESHNESS_LLM_PROVIDER`, `CA_FRESHNESS_LLM_BASE_URL`, `CA_FRESHNESS_LLM_API_KEY_ENV`, and `CA_FRESHNESS_LLM_MODEL` are all set. Paid providers also need `CA_FRESHNESS_LLM_ALLOW_PAID=1`. The job does not fall back to another host or model.

Useful flags:

- `--input FILE` uses a local CSV or ZIP and does not touch the network. Repeat the flag for several fixtures.
- `--upsert-mode union` upserts every selected file. The default `all` prefers the All Records file.
- `--allow-shrink` lets a much smaller snapshot mark missing rows no-longer-listed. Without it, a drop below half of an inventory of at least four listed rows aborts the delist step.
- `--output-dir` and `--download-dir` override `out/ca-freshness` and `data/ca-freshness/downloads`.

Each run writes:

- `out/ca-freshness/runs/<run_id>/manifest.json` — file name, byte size, sha256, status
- `out/ca-freshness/runs/<run_id>/changes.jsonl` — new, no-longer-listed, balance, and claim-count changes
- `out/ca-freshness/reports/<run_id>/change-report.md` and `change-report.json`
- `out/ca-freshness/reports/latest.md` and `latest.json`

Downloads resume from `*.partial` files. A completed file is kept when its size and etag or sha256 match the last verified manifest entry.

### Tests

Tests use the CSV fixtures in `tests/fixtures/` and a mocked OpenAI-compatible client. They do not download the official All Records file and they do not call Ollama Cloud.

```bash
python3 -m unittest discover -s tests -t . -p 'test_*.py' -v
```

### Weekly schedule

Do not install this from the app, CI, or an agent. A person can add it later. The State Controller publishes on Thursday. Friday morning Pacific time leaves room for that publish to finish.

Crontab example (`docs/ca-freshness.cron.example`):

```cron
CRON_TZ=America/Los_Angeles
15 6 * * 5 cd /ABS/PATH/lostassets-freshness && /usr/bin/python3 -m ca_freshness.job --require-swarm >> /ABS/PATH/lostassets-freshness/out/ca-freshness/cron.log 2>&1
```

Zo is a scheduled command on the existing host, not a new service. Do not register a Zo service, restart one, or change a port. A person creates one scheduled task:

| Field | Value |
| --- | --- |
| Name | `ca-unclaimed-property-freshness` |
| Schedule | `15 6 * * 5` |
| Timezone | `America/Los_Angeles` |
| Working directory | this checkout |
| Command | `python3 -m ca_freshness.job --require-swarm` |
| `DATABASE_PATH` | a new sqlite file outside the live trees above |
| `OLLAMA_API_KEY` | injected from the Zo secret store. The command reads it and does not print it. |
| `OLLAMA_MODEL` | optional. Default `deepseek-v4.1-flash`. |

Details and the same cron text are in `docs/ca-freshness-schedule.md`.

## App

The desktop and API entry points are unchanged. `npm run dev` starts the local API. The freshness job does not bind a port.

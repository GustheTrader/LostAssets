# CA freshness schedule

This document is the install note for a person. Nothing in this repository installs cron, registers a Zo service, restarts a service, or changes a port.

The State Controller bulk files are published from <https://sco.ca.gov/upd_download_property_records.html> every Thursday. Run the job Friday morning Pacific time.

## Cron

Save the lines in `docs/ca-freshness.cron.example`, replace `/ABS/PATH/lostassets-freshness`, and install with `crontab -e` on the host that should own the inventory file.

```cron
CRON_TZ=America/Los_Angeles
15 6 * * 5 cd /ABS/PATH/lostassets-freshness && /usr/bin/python3 -m ca_freshness.job --require-swarm >> /ABS/PATH/lostassets-freshness/out/ca-freshness/cron.log 2>&1
```

Put `DATABASE_PATH` and `OLLAMA_API_KEY` in the environment of that crontab. Do not write the API key into the crontab file or into the log. The swarm calls Ollama Cloud (`https://ollama.com/v1`, model `deepseek-v4.1-flash`) and does not fall back to another provider.

## Zo scheduled command

Create one scheduled command on the existing Zo host. Do not create a service for it.

- Name: `ca-unclaimed-property-freshness`
- Schedule: `15 6 * * 5`
- Timezone: `America/Los_Angeles`
- Working directory: the checkout of this repository
- Command: `python3 -m ca_freshness.job --require-swarm`
- `DATABASE_PATH`: a new sqlite path, default `data/ca-freshness/inventory.sqlite` in the checkout. It must not be under `/home/workspace/Archive/LostAssets`, `/var/lib/lostassets`, `/home/lostassets/LostAssets`, or `/home/quanta/QuantaCore`.
- `OLLAMA_API_KEY`: reference the Zo secret store. The command reads the environment variable and does not print it.
- `OLLAMA_BASE_URL`: optional, default `https://ollama.com/v1`
- `OLLAMA_MODEL`: optional, default `deepseek-v4.1-flash`. Set `deepseek-v4.1-flash:1017` or `deepseek-v4-pro:0813` only to select that Ollama Cloud model.

The command writes reports under `out/ca-freshness/`. It does not listen on a port.

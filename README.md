# Job360 Crawler

This checkout restores the functional source captured from the running VPS on
2026-11-04. It includes the dashboard, harvester, extractor, error reporting,
market aggregation and automatic vectorization scripts. PostgreSQL remains on
Supabase. Production secrets, browser sessions, debug scripts, raw recovery
archives and the old local commits are excluded from this source baseline.

The web container's dashboard/routes are the source for the shared application.
Worker source agrees across all three captured containers. Existing crawler,
quota and data-handling behavior is preserved; this synchronization does not
fix the separate audit findings such as mock telemetry or CSRF exemptions.

## Runtime configuration

Copy `.env.example` to an ignored `.env` and configure actual runtime values.
Alternatively, keep the file outside this checkout and pass `--env-file PATH`;
set `SCRAPER_ENV_FILE=PATH` in that file so the same values reach the containers.
Compose parses the file; do not put credentials in Docker build arguments.

Required for the existing database: `DB_PROVIDER=supabase`,
`DJANGO_SECRET_KEY`, and the `SUPABASE_DB_*` connection settings. Optional
integrations require their own configuration: `DEEPSEEK_API_KEY`,
`TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`, LinkedIn credentials/sessions and proxy
configuration. The market script uses `SUPABASE_URL` with the configured DB or
REST credentials. Vectorization calls the existing Supabase `embed-job` Edge
Function through `EMBED_JOB_URL`; it does not run the embedding model locally.

`requirements.lock.txt` records the package versions observed in all three VPS
containers. The Dockerfile uses Python 3.11.15 and this lock. OS packages and
downloaded browser binaries still need validation during the local build.

## Initial local validation

Use the local override for the first startup. It skips automatic migrations and
keeps both workers behind the `workers` profile. Set `WEB_BIND_ADDRESS=127.0.0.1`
and local allowed hosts/origins in the runtime env file.

```sh
docker compose -f docker-compose.yml -f docker-compose.local.yml build
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d web
```

For an external protected env file, add `--env-file PATH` after `docker compose`
in each command. Do not print `docker compose config` publicly: resolved output
can include runtime secrets.

These commands are instructions for the later build; synchronization alone is
not a runtime or restore test. Use a read-only database role or an isolated test
project for the first checks against cloud data.

## Running the full workload later

Only enable local workers after the VPS workers have been stopped as part of an
explicit cutover. Worker startup includes a watchdog that updates stale job/run
states across the shared database; `--once` or a domain filter is not read-only.

```sh
docker compose -f docker-compose.yml -f docker-compose.local.yml --profile workers up -d --build
```

The base Compose file retains the VPS web command, including `migrate`, and starts
all three services when used without the local override. Do not run it casually
against the live database. Docker volumes and credentials must be restored or
configured separately; they are not part of Git.

Two host schedules are also required for operational equivalence. See
`deploy/cron.example`, and avoid running duplicate schedules on the VPS and local
machine. The observed host timezone was Europe/Berlin: aggregation runs at 08:00
in that timezone; vectorization runs every 30 minutes. Match that timezone or
make an explicit scheduling change. The aggregation script also contains table
and policy creation; review those effects before invoking it against Supabase.

No command in this README needs to be run on the VPS to prepare this checkout.
Check the Coolify application's auto-deploy setting before pushing `main` if
the VPS must stay untouched.

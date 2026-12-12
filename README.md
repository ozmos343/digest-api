# digest-api — daily tech digest editions, as an api

live: `https://api.casuconsulto.click/digest` — ec2 box, stdlib
python + sqlite, systemd `digest.service`, caddy `handle /digest*`
on `api.casuconsulto.click`, backend 127.0.0.1:8009. same host
pattern as cads (:8006), tasks (:8005), budget (:8008). built
dec 12, 2026.

## why

editions are built daily (~12:28 utc) by the daily-tech-digest
space into its app.db on the muse vm. the dashboard is vercel
serverless and cannot read that db, so its digest section was
snapshot-only — baked into the kv snapshot by a sync. oz, dec 12:
"the dashboard syncs shouldn't have to happen because that stuff
should come from the api." this is that api: editions are ingested
here once and read at request time by the dashboard route
(`_sections-live.js`, 15m cache, snapshot fallback marked stale).

## endpoints

reads are public — editions already render on the dashboard's
public /view, so public read changes no scope. writes need the
bearer token.

- `GET /digest` — manifest; html for browsers, json otherwise
- `GET /digest/health` — liveness + edition count + latest date
- `GET /digest/manifest.json` — machine-readable front door
- `GET /digest/latest.json` — dashboard shape:
  `{edition, previousEdition, archive}` where archive entries are
  `{date, overview, generatedAt, storyCount, projectCount}`,
  newest first
- `GET /digest/editions.json` — the archive list alone
- `GET /digest/editions/<YYYY-MM-DD>.json` — one edition
- `POST /digest/editions` — ingest one edition (bearer token).
  body is the edition object (or `{"edition": {...}}`) in the
  space's getDigest shape; upsert by date, idempotent, so
  re-publishing a rebuilt edition just replaces it. ingest is
  allowlist-validated: only known edition fields are stored, a
  stray token/secret field cannot persist or be served back.

## publishing (how editions get here)

`publish.py` reads the space db read-only (immutable uri, never
written) and posts editions to ingest:

    python3 publish.py            # every edition (seed/backfill)
    python3 publish.py --latest   # newest only (the daily step)
    python3 publish.py --dry-run  # show, send nothing

token: `$DIGEST_WRITE_TOKEN`, else `~/.config/digest/write-token`
on the vm (mode 600, minted by the deployment-driver manifest;
never in repo or chat).

**interim daily step (dec 12, 2026):** the space's refreshDigest
cron (~12:28 utc) builds the edition but does not publish it.
until that path publishes itself, a daily agent cron shortly after
the build runs `publish.py --latest` and verifies
`GET /digest/health` shows the new date. the proposed cron is
named in the dec 12 handoff; it is oz/parent's call to add, not
silently edited here. if a day is missed, the dashboard falls
back to its snapshot digest marked `snapshot-stale` — stale is
labeled, never silent — and the next publish backfills by date.

## deploy

through the deployment driver, manifest-only (registry entry
`digest-api` in deploy-budget, service channel):

    ~/workspace/deploy-budget/driver/deploy.py digest-api \
      --channel service --what "..." --why-prod "..." \
      --verified "..."

success means the driver-minted token is observed at
`https://api.casuconsulto.click/digest/.deploy-token`. the box db
(`data/digest.db`) is never in a sync set; redeploys cannot
overwrite ingested editions.

## tests

    python3 -m unittest discover -s tests

contract suite: ingest auth, allowlist scrub, upsert idempotence,
dashboard latest shape, publish read-only shaping. temp dbs only.

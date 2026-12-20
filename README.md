# reg-radar

Open-source regulatory intelligence tool for European (EU and UK) entities. It collects
news, warnings and publications from EEA financial regulators (plus the UK's FCA) on a
daily schedule, stores them in SQLite, and exposes the database via an MCP server so any
AI agent can query it. **Bring your own agent** — reg-radar ships clean structured data,
a web UI and deterministic classification; no model is called for you.

## Prerequisites

- **[Docker](https://www.docker.com/products/docker-desktop/)** (or Docker Engine + Compose on Linux).
- **Git**, to clone the repo.

## Quick start

```bash
git clone https://github.com/klinikal/reg-radar
cd reg-radar
cp .env.example .env
docker compose up -d
docker compose exec collector reg-radar setup       # choose what to collect
docker compose exec collector python -m collector.main --once   # first run
```

`docker compose up -d` starts `collector`, `mcp` (query server, `http://localhost:8000/mcp`),
`webui` (`http://localhost:8080`) and `flaresolverr`. `reg-radar setup` walks you through
jurisdictions and regulators, tells you roughly how much a selection will collect before
writing anything, and writes `config/modules.yaml`.

**Choose your jurisdictions.** Two separate settings, both about which countries you care
about:

1. *What is collected.* A fresh install collects **nothing** until you choose, and nothing
   picks a country for you. `reg-radar setup` asks which countries you operate in;
   `reg-radar modules list` shows the current selection and why each regulator is in it,
   `reg-radar modules list --jurisdictions` lists the country ids, and `reg-radar modules
   enable se gb` or `reg-radar modules disable <id>` changes it later. It is stored in
   `config/modules.yaml` (yours, gitignored; see `config/modules.example.yaml`).
2. *What is mirrored to Postgres* (only if you use the mirror). Everything that was collected
   by default, because that is your own data; to limit it, copy `config/mirror.example.yaml`
   to `config/mirror.yaml` and list the countries. See [Mirror to Postgres](#mirror-to-postgres).

**What a country means, everywhere** (collection, the mirror, the source-health issue scope;
search already works this way): a country id selects that country's own regulators **plus
those of its ancestors**, never siblings or descendants. `se` is Sweden's regulators and the
EU-wide bodies (ESMA, EBA, EIOPA, AMLA), because both apply in Sweden, but not Malta or
France. `eu` is the EU-wide bodies only. `gb` is the UK's regulators. Several countries: list
them (`se mt`). `*` is everything, and only ever by asking for it. A misspelt id stops the
run, names every bad value and suggests the nearest ids; nothing is applied.

The two settings are independent: the mirror can only copy what was collected, and limiting
the mirror does not stop collection.

Connect an agent (Claude Code shown; any MCP-compatible client works):

```bash
claude mcp add --transport http reg-radar http://localhost:8000/mcp
```

Then give it [`skills/reg-radar-onboarding/SKILL.md`](skills/reg-radar-onboarding/SKILL.md)
to build your private operator context, and
[`skills/reg-radar-operator/SKILL.md`](skills/reg-radar-operator/SKILL.md) for how to
navigate the data day to day.

## What you get

- **Canonical documents** — every item as Markdown + frontmatter, plus the original
  artefact. [wiki](wiki/content/concept-canonical-document-format.md)
- **Taxonomy and classification** — objective labels with full provenance (rule, LLM,
  human, source default). [wiki](wiki/content/concept-taxonomy-classification.md)
- **Profiles** — a saved filter (jurisdictions, activities, instruments) applied
  identically everywhere. [wiki](wiki/content/concept-profiles-activities.md)
- **Change stream** — "everything since cursor X", behind export, feeds, webhooks and
  digests. [wiki](wiki/content/concept-export-sync-contract.md)
- **Source adapters** — adding a regulator is one config file plus one test.
  [wiki](wiki/content/concept-source-adapter-framework.md)
- **Batch LLM classifier** — `reg-radar classify` works the backlog unattended.
  [wiki](wiki/content/cli-classify.md)
- **MCP server** — 17 query/write tools over the collected data.
  [wiki](wiki/content/component-mcpserver.md)
- **Web UI** — browse, search and reclassify at `http://localhost:8080`.
  [wiki](wiki/content/component-webui.md)
- **Postgres mirror** — `python -m regradar.mirror` copies the database to a Postgres
  schema so other services can read it. [wiki](wiki/content/cli-mirror.md)

## Mirror to Postgres

reg-radar stores everything in one SQLite file. To let another service read the same
data, mirror it to Postgres. Mirror a **copy**, never the live file (the collector
writes it in WAL mode, and reading it from another process can corrupt it):

```bash
pip install ".[mirror]"                      # the optional Postgres driver
docker exec <litestream container> litestream restore -o /tmp/copy.db /app/data/reg_radar.db
docker cp <litestream container>:/tmp/copy.db ./copy.db
export MIRROR_URL=postgresql://user:password@host:5432/dbname
python -m regradar.mirror --source ./copy.db --target-url-env MIRROR_URL --dry-run   # counts per table, writes nothing
python -m regradar.mirror --source ./copy.db --target-url-env MIRROR_URL             # copy (default schema: radar)
```

The first run copies everything; later runs write only what changed (items by the
change-stream cursor, the small tables when their content changed), so a run with
nothing new writes nothing. `--full` ignores the cursor. reg-radar never deletes items, so
a run that would delete more than 25 items and more than 1% of the mirror's items (or one
whose source has no items, or would empty `regulators` or `runs`) is refused with nothing
written, because the wrong or a damaged file was probably given; `--allow-delete` overrides. The URL is read from the
named environment variable and is never printed. Table shapes are in
[`regradar/mirror.sql`](regradar/mirror.sql), which another project can apply as its own
migration.

By default everything that was collected is mirrored (it is your own data). To mirror only some (for a small hosted database),
copy [`config/mirror.example.yaml`](config/mirror.example.yaml) to `config/mirror.yaml` and
list the `jurisdictions` (and extra `regulators`, or `exclude_regulators`) to enable, or pass
`--jurisdiction se --jurisdiction mt`, `--regulator <id>`, `--exclude-regulator <id>` for one
run (a flag replaces the file's list of the same kind). A country brings its ancestors (`se`
gives Sweden and the EU-wide bodies), exactly as for collection. Adding a country, or an
ancestor it newly brings, copies those items in full; switching one off or narrowing deletes its items from the mirror and needs
`--allow-delete`. An unknown jurisdiction or regulator id is an error that lists the known
ones. The `regulators` table always lists every regulator, with a `mirrored` flag, and
`--dry-run` shows items to add and remove per regulator. A real database of about 24,000 items is about 47 MB in Postgres.

## Run it without a server

To keep a hosted, always-current copy without a machine that is always on, the
`collect-and-mirror` GitHub Actions workflow does one collection pass a day on a GitHub-hosted
runner and mirrors it to Postgres. The collector's SQLite state is kept in an object store
(Supabase Storage or any HTTP object endpoint that accepts GET and PUT with a bearer token)
between runs. It is off until you set the repository variables `COLLECT_SCHEDULE_ENABLED=true`
and `COLLECT_JURISDICTIONS` (country ids, e.g. `gb se`, the same meaning as everywhere else) and
the secrets `MIRROR_DATABASE_URL`, `STATE_URL` and `STATE_TOKEN`; a fork does nothing. The
database host must be IPv4-reachable (GitHub-hosted runners have no IPv6; use Supabase's
session pooler). Some regulators block hosted runners: run the same command on any machine on
a weekly timer instead, against the same state and mirror:

```bash
python -m scripts.collect_and_mirror --jurisdictions "gb se" --dry-run   # no external write
python -m scripts.collect_and_mirror --jurisdictions "gb se"
```

Details, the state-protection rules and the exact storage calls:
[wiki](wiki/content/job-collect-and-mirror.md).

## Reference

Everything else — every module, config file, script, workflow and runbook — lives in
[`wiki/README.md`](wiki/README.md), a per-component reference kept current alongside the
code (see [`wiki/SKILL.md`](wiki/SKILL.md) for how it's maintained).

- [CONTRIBUTING.md](CONTRIBUTING.md) — adding or fixing a regulator source
- [CHANGELOG.md](CHANGELOG.md)
- [wiki/README.md](wiki/README.md) — the full technical reference

## Naming

The product is **reg-radar** (hyphenated). The Python package stays `regradar` (hyphens
aren't valid in a Python import name) — only the console script, Docker/compose names,
the MCP server name and other user-facing strings use the hyphenated form.

## Licence

MIT. See [LICENSE](LICENSE) and [NOTICE](NOTICE) (reg-radar bypasses Cloudflare-protected
sources using [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr), MIT licence).

## Copyright

(c) Klinikal Limited, 2026.

# Rebuild without starting producers

Use a new directory on a Linux filesystem with hard links. Nothing here enables services,
cron, deployment, collection or a paper book. Do not run the collector quick start.
The [full-size rehearsal](../history/handoff-rebuild-2026-12-30.md) explains why verified
table counts alone cannot authorize a restart.

## Install

Prerequisites: Git, [uv](https://docs.astral.sh/uv/getting-started/installation/), a C
runtime supported by the locked wheels, access to GitHub and the locked package sources.
The reference stack used CPython 3.12.13 and DuckDB 1.5.5. Use the native interpreter;
an arm64 cross-install on x86 is not a successful arm64 run.

Set `WORK` to a new absolute directory, `ENGINE_REMOTE` to the public Git URL,
and `ENGINE_COMMIT` to the independently recorded full
commit ID. Start a fresh shell with no active virtual environment or inherited engine,
Python, uv, provider or scheduler configuration. For a clean-HOME rehearsal put only trusted
system tools and the `uv` executable on `PATH`. Do not copy an existing `.venv`, shell profile,
credential file, package cache or store.

```sh
set -eu
umask 077
mkdir -m 700 -- "$WORK"
mkdir -m 700 -- "$WORK/home" "$WORK/tmp"
export HOME="$WORK/home" TMPDIR="$WORK/tmp"
git init -q "$WORK/engine"
cd "$WORK/engine"
git remote add origin "$ENGINE_REMOTE"
git fetch --quiet --no-tags --depth=1 origin "$ENGINE_COMMIT"
test "$(git rev-parse FETCH_HEAD)" = "$ENGINE_COMMIT"
git checkout -q --detach FETCH_HEAD
test "$(git rev-parse HEAD)" = "$ENGINE_COMMIT"
uv python install 3.12.13
uv venv --python 3.12.13 .venv
uv sync --extra dev --frozen
py="$PWD/.venv/bin/python"
"$py" -c 'import duckdb; print(duckdb.__version__); assert duckdb.__version__ == "1.5.5"'
```

## Restore a fixture

The private export and restore programs are not vendored here. Set `BACKUP_REMOTE` to the
approved private Git URL, `BACKUP_COMMIT` to its full trusted commit ID, and arrange read
access through your usual Git transport. The following fetches the four source files needed
for the compact-format rehearsal, not private market or research data:

```sh
backup="$WORK/backup-code"
git clone --no-checkout --single-branch --depth=1 --filter=blob:none "$BACKUP_REMOTE" "$backup"
git -C "$backup" fetch --quiet --no-tags --depth=1 --filter=blob:none origin "$BACKUP_COMMIT"
test "$(git -C "$backup" rev-parse FETCH_HEAD)" = "$BACKUP_COMMIT"
git -C "$backup" checkout "$BACKUP_COMMIT" -- README.md restore.py store_export.py test_store_export.py
```

For the December export, verify the separately retained `COMPACT_PATCH` against the digest
in the [handoff](../history/handoff-rebuild-2026-12-30.md) before applying it in this copy.
Without the reviewed patch or an identified commit incorporating it, stop. Do not switch
silently to the old storage format.

```sh
printf '%s  %s\n' 05eae84de6b9a6d79d43b57647c6954535bf2927e5e6c5ce478504e6d1996aa2 \
  "$COMPACT_PATCH" | sha256sum -c -
git -C "$backup" apply --check "$COMPACT_PATCH"
git -C "$backup" apply "$COMPACT_PATCH"
mkdir -m 700 -- "$WORK/fixture-store"
"$py" -m tools.rebuild_fixture --exporter "$backup/store_export.py" \
  --output "$WORK/fixture-export" --apply
"$py" "$backup/restore.py" "$WORK/fixture-export" "$WORK/fixture-store/market.duckdb"
```

Expected: three table checksums match. The fixture has one completed test job, no portfolios
or orders, and no market data. Use an absent target; an occupied name is not an instruction
to delete it. The private restore CLI only *warns* about a different DuckDB version. Require
the locked version explicitly.

## Smoke checks

Use the isolated loopback smoke command on an explicit scratch primary path. It binds an
ephemeral port, runs requests, then exits. It does not launch the normal service or its
background tasks. `/health` is process liveness; a successful data response requires a
verified generation alongside the primary. Do not point the smoke command at a live store.
The API opens the database read-only; its normal generation reader can create a pin lock
in the scratch snapshot directory. A 200 proves routing, not catalog completeness.

```sh
if "$py" -m tools.rebuild_smoke "$WORK/fixture-store/market.duckdb" > "$WORK/fixture-http.json"; then
  echo "Unexpected success on an unpublished fixture" >&2
  exit 1
fi
"$py" -c 'import json, sys; r=json.load(open(sys.argv[1]))
assert r == dict(ok=False, health=200, mutation=405, orders=503, generation=None)' "$WORK/fixture-http.json"
```

On the table-only fixture expect health to succeed, a mutation to be refused, `/orders` to
be unavailable, and a **nonzero** exit. For a positive check the public test fixture can
also exercise the engine's native generation restore, independently of the private format.
It uses the publisher suite's synthetic sample, materializes its database and cohort, removes
the source generation, then publishes again. It needs the normal publisher disk reserve.

```sh
sample="$WORK/complete-fixture"
generation=$("$py" -c 'import sys; from pathlib import Path
from tests.rebuild_test_helpers import restored_sample
print(restored_sample(Path(sys.argv[1])))' "$sample")
"$py" -m tools.rebuild_smoke "$sample/recovered/store/market.duckdb" \
  --expect-generation "$generation"
```

Require health 200, mutation 405 and `/orders` 200 from the expected generation. Neither
probe authorizes activation. A synthetic native round trip is not a successful publication
from the real private table-only export.

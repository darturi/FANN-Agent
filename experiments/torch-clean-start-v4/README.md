# Clean-start stopping-policy experiments

The research code implements development-only model access, budgeted search,
immutable policy freezing, and separate held-out evaluation. The
[November results](../../docs/clean-start-results.md) describe the successful
guided run and the discovery-goal pilot.

Run the synthetic protocol and clean-start tests from the repository root:

```sh
uv sync --frozen --extra dev
PYTHONPATH=experiments/filtered-ann-protocol-v3 \
  uv run --frozen pytest -q \
  experiments/filtered-ann-protocol-v3/tests \
  experiments/torch-clean-start-v4/tests
```

These tests exercise the controller, policy interpreter and compiler,
interleaved timing, result quality checks, and deployment package validation
with fixtures. They run offline after dependency installation.

Live evaluation uses a separately qualified PostgreSQL and pgvector runtime,
a sealed source graph and query panels, an execution budget, and an authorized
provider configuration. The published source and tests can be inspected
independently of those research assets.

## Qdrant arXiv titles preflight

The [held-out results](../../docs/arxiv-clean-start-results.md) include the
original clean-start evaluation and the frozen-policy repeat on a second Torch
node.

The arXiv workload uses Qdrant's 384-dimensional filtered ANN benchmark release.
Preparation checks the archive SHA-256 and selects 247,286 source rows by
default. It ranks rows by a seeded hash of their zero-based positions and
ingests the selected rows in source order. The six inclusive
`update_date_ts` windows are centered on the sample's
median rank and target passing fractions of 1%, 2%, 5%, 10%, 20%, and 50%. The
manifest records actual passing counts because dates can tie at a boundary.
The seventh condition is unfiltered. Each published date-range query vector is
deduplicated before the deterministic 450/150/275 grouped split. The release
supplies the query vectors. This experiment supplies the date windows and scores
recall against sequential exact search on the sampled corpus.

Use the [filtered ANN release](https://github.com/qdrant/ann-filtering-benchmark-datasets#data)
and save the filtered `arxiv.tar.gz` under `source/`. From the repo root, include
`experiments/torch-clean-start-v4`, `experiments/filtered-ann-protocol-v3`, and
`src` on `PYTHONPATH` for the following commands.

```sh
python -m fannclean.arxiv prepare-data source inputs
python -m fannclean.arxiv build-snapshot inputs /database-snapshot
```

Pass `--rows 1000000` to `prepare-data` to extend the sample to 1M rows with the
same ranking and query split. The larger manifest records the original sample's
row hash, and the date windows are recomputed for the same target selectivities.
Use the manifest row count as `fannclean prepare --rows` when preparing the
larger snapshot for evaluation.

Run snapshot construction as an unprivileged user inside the Linux benchmark
runtime with PostgreSQL 17.11 and pgvector 0.8.6 available. It writes a stopped
PGDATA directory. The HNSW settings are `m=16` and `ef_construction=64`. Retain
that snapshot and its package seal to rerun on the same graph.

In a disposable worker with the snapshot mounted read-only, prepare and compile
against the qualified v4 engine source. The local Docker workflow uses a file
containing the pinned Docker image ID as the runtime marker.

```sh
python -m fannclean.arxiv_preflight prepare stage inputs engine /database-snapshot \
  runtime-marker --research-image "${RESEARCH_IMAGE_ID}"
```

Install `stage/probe/vector.so` at the worker's `/opt/postgresql/lib/vector.so`
before running `python -m fannclean.arxiv_preflight execute stage` as the worker
user. The report is `stage/probe/preflight.json`. Qualification compares native
membership with SQL, verifies exact plans and native VM decisions, checks matched
continuation and independently forced prefixes, and runs the v4 interleaved
clone and empty-program controls. The preflight packages only the 64 development
vectors in `preflight-cases.json` by default and calls no model. Specify
`--groups` during preflight preparation for a larger development panel.

For a later clean-start study, pass `inputs/cases.json` to `fannclean prepare`
with `--date-ranges inputs/date-ranges.json` and the corresponding static
runtime and snapshot pins. Date programs are named `date1` through `date6`,
with their inclusive bounds in the sealed task. Preparation starts no worker.

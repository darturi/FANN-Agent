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

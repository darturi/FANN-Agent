# Clean-start stopping-policy experiments

The research code implements development-only model access, budgeted search,
immutable policy freezing, and separate held-out evaluation. The
[November results](../../docs/clean-start-results.md) cover the November 20
abstention, the later guided run, and the discovery-goal pilot.

## Revise a policy after a measured bad stop

To let the agent choose its follow-up measurements, use a comparison plan
with `arm` set to `agent`, `mode` set to `agent_revision`, and
`followup_groups` set to `0`. In the synthetic revision test, a policy stops
at checkpoint 2 and loses recall. The agent tests whether waiting until
checkpoint 4 fixes the failure. [Worked example](tests/test_revision.py)

1. Screen the parent policy with `screen_quality`. Choose a case where it
   stopped early and returned fewer results or had lower recall than native
   search. Keep the candidate ID and the query's development handle.
2. Call `investigate_stop` with that ID, handle, later checkpoints, and features
   to collect. It measures the failed stop and the later checkpoints the search
   reaches. When available, it also measures up to two successful stops from
   other vectors under the same filter. Compare the recall, result counts, and
   observed features before choosing a change.
3. Save the revised policy and call `evaluate_revision` with
   `parent_candidate_id`, `policy_path`, and a `hypothesis` describing the
   change. The controller runs both policies on the original failures and on
   previously unmeasured development vectors. Read `paired_quality_changes`
   for each panel to see which failures were fixed and which the change
   introduced. Passing `blocks` also measures latency on the fresh panel.

A successful repair can proceed to development confirmation. Held-out scoring
starts after the run freezes its outcome and closes the model.

## Compare agent-guided and scripted discovery

For a paired comparison, prepare two fresh runs with
`prepare --comparison-plan`. Give both plans the same seed, group counts,
static inputs, and resource limits. Set `arm` to `agent` in one and `scripted`
in the other. Omit `mode` for this design (`agent_revision` is an agent-only
experiment). Each arm measures the same initial sample independently.

Use `run-scripted` for the baseline. It collects a predetermined follow-up
sample, fits candidates, and screens them. Use `run-agent` for the other arm.
The model chooses its follow-up measurements and can fit or author a policy.
When comparing the outcomes, account for the recall rules. The agent arm
allows up to 5% relative loss in mean recall@10. The scripted arm requires
per-case recall preservation.

After each arm closes, run `finalize` for its own package and worker. From
the repository root, compare the two saved reports (replace the example paths
with your run directories).

```sh
PYTHONPATH=experiments/torch-clean-start-v4 uv run --frozen python -m fannclean compare \
  runs/scripted/host/final-report.json runs/agent/host/final-report.json
```

For each seed, the report shows held-out quality and timing, whether timing
controls passed, discovery queries, and model spend. It checks that both arms
used matching inputs, software, initial samples, and limits.
[Paired comparison test](tests/test_comparison.py)

## Run the offline tests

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

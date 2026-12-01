# FANNAgent

[![CI](https://github.com/darturi/FANN-Agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/darturi/FANN-Agent/actions/workflows/ci.yml)

FANNAgent studies when filtered approximate nearest-neighbor search can stop
early and how that changes query latency and recall. A language model proposes
stopping rules under a budget. The host records evidence, freezes the selected
policy, and evaluates it against native search on held-out queries. A frozen
policy can run without a model in the query path.

Built by [Daniel Aarao Reis Arturi](https://github.com/darturi). See
[contributions and upstream credit](docs/CONTRIBUTIONS.md) for the project’s
relationship to mini-swe-agent, LiteLLM, PostgreSQL, and pgvector.

## Current research results

In the November 2026 guided clean-start experiment, the controller automatically
froze the model’s nominated policy. Across **1,925 held-out Reviews cases**, mean
latency fell from **12.314 ms to 6.572 ms**, a **46.63% reduction** against native
search, with **3.33% relative mean recall@10 loss**. Both paired intervals cleared
the experiment’s registered thresholds. All timing controls passed and result
counts were preserved.

A separate pilot tested whether discovery benefits from a fixed 40% latency
target. The target-free arm qualified at seed 19 with 50.14% lower mean latency
against native search and 3.99% relative mean recall@10 loss. The fixed-target arm
won at seed 7. The completed pairs leave the comparison inconclusive.

See the [November results](docs/clean-start-results.md) for intervals, protocol
details, and reproduction requirements. The
[earlier portfolio study](docs/results.md) records a different policy that
lowered latency and fell short of its held-out recall criterion.

## Explore the project

| Component | What it provides |
| --- | --- |
| [Core agent](docs/agent-design.md) | A CLI and extension API with budgeted tool calls, durable runs, and evaluator-controlled acceptance |
| [Clean-start research workflow](experiments/torch-clean-start-v4/) | Development-only discovery, policy freezing, and paired held-out measurements |
| [pgvector extension](https://github.com/darturi/FANN-Agent-pgvector/tree/portfolio-v1) | A separate backend for native search instrumentation and stopping-policy execution |
| [Annotated portfolio run](docs/showcase/agent-run.md) | A recorded model conversation with tool feedback, candidate revisions, and measured outcomes |

## Run the synthetic demo

Install [uv](https://docs.astral.sh/uv/) and clone `main`. The demo uses a scripted
model and a synthetic backend. Installing dependencies needs network access.
Running the demo needs no API key, database, Docker daemon, or GPU.

```sh
git clone --branch main --single-branch https://github.com/darturi/FANN-Agent.git
cd FANN-Agent
uv sync --frozen --python 3.12

demo_dir="$(mktemp -d)"
export MSWEA_GLOBAL_CONFIG_DIR="$demo_dir/mini-config"
export MSWEA_SILENT_STARTUP=1
export LITELLM_LOCAL_MODEL_COST_MAP=True

uv run --frozen fannagent init --backend fake --output "$demo_dir/fake.yaml"
uv run --frozen fannagent doctor "$demo_dir/fake.yaml"
uv run --frozen fannagent prepare "$demo_dir/fake.yaml" --run "$demo_dir/run"
uv run --frozen fannagent run "$demo_dir/fake.yaml" --run "$demo_dir/run" --steps 2
uv run --frozen fannagent resume --run "$demo_dir/run"
uv run --frozen fannagent evaluate --run "$demo_dir/run"
uv run --frozen fannagent experiments --run "$demo_dir/run"
uv run --frozen fannagent report --run "$demo_dir/run"
uv run --frozen fannagent status --run "$demo_dir/run"
uv run --frozen fannagent clean --run "$demo_dir/run"
```

Expect `interrupted` after the two-step run, `frozen` after resume, and
`accepted` with `simulated: true` after evaluation. The run records three
completed experiments and zero provider calls. Cleanup retains
`$demo_dir/run/REPORT.md`. The [demo guide](docs/showcase/local-demo.md) describes
the expected output and how to use the historical `portfolio-v1` snapshot.

## Development

```sh
uv sync --frozen --extra dev --python 3.12
uv run --frozen ruff check src tests
uv run --frozen mypy src/fannagent/api --check-untyped-defs --follow-imports=silent --ignore-missing-imports
uv run --frozen pytest -m 'not integration' -q
uv build
```

CI also runs the [clean-start synthetic tests](experiments/torch-clean-start-v4/)
and exercises the installed wheel on Python 3.12 and 3.13. Reproducing the
recorded November database measurements requires the sealed benchmark inputs,
qualified native runtime, and research records held outside this checkout.

See [CLI usage](docs/USAGE.md), the [extension API](docs/EXTENSIONS.md), and the
[verification record](docs/showcase/validation.md). FANNAgent is licensed under
[MIT](LICENSE), with [third-party notices](NOTICE.md).

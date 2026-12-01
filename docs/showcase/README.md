# FANNAgent: engineering an experimental research agent

FANNAgent connects an LLM's investigation to a real vector-search experimental
system. Daniel Aarao Reis Arturi designed the project-specific agent infrastructure,
tooling, evaluation workflow, and pgvector integration.

The research question is whether the agent can discover when search can stop
earlier and express that decision as a small executable policy. The November
guided run automatically froze the model’s nominated policy and cleared the
registered latency and recall thresholds on a sealed Reviews panel.

## A reading path

| Topic | Engineering decisions to look for |
|---|---|
| [November clean-start results](../clean-start-results.md) | Automatic policy freeze, paired held-out latency and recall, and the limits of the discovery-goal pilot |
| [Clean-start experiment code](../../experiments/torch-clean-start-v4/) | The discovery controller, resource accounting, separate evaluation, and synthetic tests |
| [Architecture](../agent-design.md) | Where the model has freedom, where the host has authority, and how tools, state, budgets, and recovery fit together |
| [Oracle](oracle.md) | How actual stopped executions reveal search headroom and produce evidence the agent can analyze |
| [Evaluation](evaluation.md) | How candidate freeze, matched controls, paired execution, and grouped statistics distinguish promising ideas from measured effects |
| [Data and queries](workload.md) | What was searched, what the filters mean, how vector groups are split, and which information reaches the model |
| [Annotated portfolio run](agent-run.md) | Agent-written analysis, policy construction, correction after validation feedback, and source attribution |
| [Earlier portfolio result](../results.md) | The exported policy, paired timings, and the held-out recall shortfall |

## The method behind the system

The project follows a sequence of explicit experimental questions:

1. **Is there headroom?** Observe native execution and test real early stops.
2. **Can the agent use the evidence?** Give it qualified features and a bounded
   tool interface, then preserve its analysis and proposals.
3. **Does the complete policy save time?** Measure native and policy executions
   with activation and runtime overhead included.
4. **Does the behavior carry to different queries?** Freeze one selection before
   opening the separate held-out groups and assess quality alongside latency.

The earlier portfolio study used a specialized proposal runner around the core
model adapter and offline evaluator. The [run walkthrough](agent-run.md) follows
that execution path. The November experiment uses its own controller and
worker code to measure new proposals and evaluate a frozen candidate.

The [contributions page](../CONTRIBUTIONS.md) identifies Daniel's engineering and
credits mini-swe-agent, LiteLLM, PostgreSQL, pgvector, and the data sources.

## Inspect or run it

- [Curated agent trace](agent-trace.json): selected original commands, assessments,
  policy tree, receipts, and source hashes.
- [Study evidence](study-evidence.json): workload, oracle definition, candidate
  lineage, and timing-contract projections checked against the saved packages.
- [Local simulation](local-demo.md): a free scripted lifecycle using the synthetic
  backend, with no API key or database required.
- [Validation](validation.md): release checks and documentation verification.

The simulation illustrates the lifecycle with predetermined actions. The real
run and database measurements are recorded research evidence. Full database
reproduction requires the original external index, campaign archives, and runtime.

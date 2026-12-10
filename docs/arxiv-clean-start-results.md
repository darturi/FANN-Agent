# Clean-start results on Qdrant arXiv Titles

FANNAgent's clean-start workflow discovered a frozen early-stopping policy for
the Qdrant arXiv Titles workload. The policy reduced mean query latency by
46.08% in the original held-out evaluation and 45.26% on a second Torch node.
Relative mean recall@10 loss was 1.78% in both evaluations, within the
prespecified 5% limit.

## Workload

The workload uses a reproducible 247,286-row sample with 384-dimensional cosine
embeddings. Each query vector is evaluated under six inclusive timestamp
windows and one unfiltered condition. The development split has 450 vectors
and 3,150 query–filter cases. The validation split reserves 150 vectors and
1,050 cases. The discovery and held-out runs left validation sealed. The
held-out split has 275 vectors and 1,925 cases.

Discovery used development data and selected a policy before held-out
evaluation. The controller closed the model session after 49 calls costing
$2.56. The original evaluator and the repeat tested that exact policy with six
interleaved timing blocks on the same index snapshot and held-out cases. The
repeat used the original query order and made zero model calls. Recall@10 was
scored against exact search on the sampled corpus.

## Held-out results

| Torch allocation | Native mean latency | Policy mean latency | Latency reduction (95% interval) | Relative mean recall@10 loss (95% interval) |
| --- | ---: | ---: | ---: | ---: |
| Original, `26170078` on `cs612` | 9.94 ms | 5.36 ms | 46.08% (45.08–47.03%) | 1.78% (1.45–2.13%) |
| Repeat, `26177899` on `cs622` | 5.84 ms | 3.20 ms | 45.26% (44.30–46.16%) | 1.78% (1.45–2.13%) |

All timing controls passed in both evaluations. Mean recall@10 was 92.59% for
native search and 90.94% for the policy on both nodes. Every case reproduced its
original quality outcome on the repeat, with zero result-count losses and zero
runtime faults in either evaluation.

The closest [Reviews experiment](clean-start-results.md#pilot-comparison-of-discovery-goals)
used the same clean-start workflow with a workload-specific policy. The
target-free seed-19 Reviews policy reduced mean query latency by 50.14% with
3.99% relative recall loss. Each reduction is measured against that workload's
native search. The arXiv repeat verifies one frozen policy across two
allocations on the same case panel.

## Evidence

The [verified comparison](../experiments/torch-clean-start-v4/evidence/arxiv-titles-384-v1/verified-comparison.json)
records both evaluations and identifies the frozen policy, held-out panel, and
timing schedule by hash. The [frozen policy](../experiments/torch-clean-start-v4/evidence/arxiv-titles-384-v1/policy.json)
and [input manifest](../experiments/torch-clean-start-v4/evidence/arxiv-titles-384-v1/inputs-manifest.json)
accompany the [dataset preparation and preflight instructions](../experiments/torch-clean-start-v4/README.md#qdrant-arxiv-titles-preflight).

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

## Frozen-policy transfer to 1M rows

Torch job `26190607` on `cs614` evaluated the same frozen policy on a nested
1,000,000-row sample. The larger corpus retained the original 247,286 rows.
The experiment kept the 1,925 held-out query–filter cases, interleaved timing
order, and 5% relative recall-loss limit. It kept the original date-filter
selectivity targets and recomputed exact neighbors against the larger corpus.

| Corpus rows | Native mean latency | Policy mean latency | Latency reduction (95% interval) | Relative mean recall@10 loss (95% interval) |
| ---: | ---: | ---: | ---: | ---: |
| 247,286 (repeat) | 5.84 ms | 3.20 ms | 45.26% (44.30–46.16%) | 1.78% (1.45–2.13%) |
| 1,000,000 | 8.07 ms | 4.63 ms | 42.62% (41.50–43.72%) | 1.61% (1.27–1.99%) |

At 1M rows, mean recall@10 was 91.92% for native search and 90.44% for the
policy. All timing controls passed. The run recorded zero result-count losses,
zero runtime faults, and zero model calls. Each latency reduction uses the
native baseline on its own allocation.

The first 1M preflight stopped at a native membership guard that expected
247,286 rows. After binding the guard to the sealed corpus size, the corrected
preflight reused the verified stopped snapshot and passed before held-out
evaluation began. The [verified scale comparison](../experiments/torch-clean-start-v4/evidence/arxiv-titles-1m-v1/verified-comparison.json)
and [1M input manifest](../experiments/torch-clean-start-v4/evidence/arxiv-titles-1m-v1/inputs-manifest.json)
record the result and the nested corpus.

## Unguided discovery at 1M rows

Torch job `26219350` on `cs601` gave Claude the workload and tool interface
with an empty policy directory and observation log. The run used the same
development queries and the 5% relative recall-loss limit. Its sealed test
panel contained 275 query vectors drawn from outside the entire earlier split.

The agent screened three policies and ran full confirmation on 3,150
development cases for two candidates. Both preserved native result counts and
recorded zero runtime faults. Each confirmation timed 96 development vectors
under all seven conditions across two blocks. The latency estimates are
provisional because both confirmations failed the execution-order timing control.

| Candidate | Measured mean latency reduction | Relative mean recall@10 loss | Second versus first timing difference (90% interval) |
| --- | ---: | ---: | ---: |
| c2 | 26.21% | 1.15% | −1.48% to −0.95% |
| c3 | 26.73% | 1.09% | −1.24% to −0.74% |

The required execution-order interval is within ±1%. The agent abstained after
seven development evaluation rounds and 45,467 database operations. The model
closed after 93 calls costing $5.38, and the fresh held-out panel stayed sealed.
[Verified discovery outcome](../experiments/torch-clean-start-v4/evidence/arxiv-titles-1m-v1/clean-start-verified-result.json)

### Fixed c3 retest

Torch job `26223475` on `cs659` retested the exact c3 policy from the
discovery job on `cs601` with zero model calls. Development confirmation
covered 3,150 quality cases and reproduced the original interleaved timing
schedule over 96 vectors and two blocks. The retest sorted the timing panel
before applying the original shuffle seed to reproduce the pair order on
the fresh allocation. A preliminary job stopped during the intermediate
quality check before any timing measurements.

c3 passed the development gate with 27.13% lower mean latency than native
search and 1.09% relative mean recall@10 loss. The second-versus-first
execution-order difference had a 90% interval of −0.53% to +0.13%, within
the required ±1% margin.

The one sealed holdout evaluation covered 1,925 cases from 275 vectors
over six timing blocks. Mean latency fell from 11.05 ms to 7.78 ms, a
29.56% reduction versus native search (95% CI 27.83% to 31.20%). Latency
was 34.21% lower than matched continuation. Mean recall@10 moved from
92.38% to 91.08%, a 1.42% relative loss (95% CI 1.06% to 1.84%) under the
5% limit. All required timing controls passed, with zero result-count
losses and zero runtime faults.
[Verified retest](../experiments/torch-clean-start-v4/evidence/arxiv-titles-1m-v1/c3-retest-verified-result.json) ·
[Frozen c3 policy](../experiments/torch-clean-start-v4/evidence/arxiv-titles-1m-v1/c3-policy.json)

## Evidence

The [verified comparison](../experiments/torch-clean-start-v4/evidence/arxiv-titles-384-v1/verified-comparison.json)
records both evaluations and identifies the frozen policy, held-out panel, and
timing schedule by hash. The [frozen policy](../experiments/torch-clean-start-v4/evidence/arxiv-titles-384-v1/policy.json)
and [input manifest](../experiments/torch-clean-start-v4/evidence/arxiv-titles-384-v1/inputs-manifest.json)
accompany the [dataset preparation and preflight instructions](../experiments/torch-clean-start-v4/README.md#qdrant-arxiv-titles-preflight).

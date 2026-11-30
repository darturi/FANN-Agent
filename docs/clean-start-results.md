# November 2026 clean-start results

FANNAgent investigates whether a language model can find an early stopping
policy for filtered vector search. In the guided clean-start experiment, the
model nominated a policy and the controller froze it automatically. On the
sealed Reviews test panel, the frozen policy reduced mean latency by **46.63%**
with **3.33% relative mean recall@10 loss** against native search.

## Guided discovery

The evaluator ran after model closure on 275 vectors under six scalar filters
and an unfiltered condition, for 1,925 held-out cases. It timed original ANN
outputs and used exact search for offline recall scoring.

| Measure | Native search | Frozen policy | Change with paired 95% interval |
| --- | ---: | ---: | --- |
| Mean latency | 12.314 ms | 6.572 ms | 46.63% lower (45.41% to 47.82%) |
| Mean recall@10 | 88.55% | 85.61% | 3.33% relative loss (2.81% to 3.87%) |

Both intervals cleared the registered thresholds of at least 40% lower mean
latency and at most 5% relative recall loss. All timing controls passed, result
counts were preserved, and no runtime or fuel faults occurred. Recall decreased
on 362 cases. The intervals describe this query panel and allocation.

The guided frozen policy has canonical SHA-256
`7e301d4f3e5013ac3a1b13c32a7377ae74034faaebea8fb05ff4d2ce768a3493`.

## Pilot comparison of discovery goals

A later campaign compared a fixed 40% latency target with a discovery arm
without a fixed latency target. Both arms required a credible latency gain,
at most 5% relative mean recall loss, preserved result counts, and passing
timing and execution checks. The campaign used a new sealed Reviews panel.

| Reviews seed | Fixed 40% arm | Target-free arm |
| --- | --- | --- |
| 7 | Qualified at 42.29% lower latency and 3.07% relative recall loss | One held-out resource fault disqualified the observed 43.79% latency gain |
| 19 | Abstained before held-out evaluation | Qualified at 50.14% lower latency and 3.99% relative recall loss |

For target-free seed 19, the paired 95% intervals were 48.58% to 51.69% lower
latency and 3.51% to 4.52% relative recall loss. This policy had 6.44% lower
latency than the incumbent on the same cases (paired interval 3.85% to 9.04%).
The two scored Reviews pairs favored different arms. Their results support
workload-specific feasibility and leave the arm-level comparison inconclusive.

Two repaired target-free runs on the modeled traffic mix reduced overall
latency by 4.71% and 4.72%. Their measured advantages over the incumbent were
inconclusive. The mix assigned 10% of baseline latency to eligible Reviews
queries. Its percentage changes apply to that modeled mix.

## Evidence and reproduction

The earlier v3 run inherited development measurements from oracle experiments
and belongs to the seeded-development record. The clean-start results above
come from the later protocol.

The [research source and synthetic tests](../experiments/torch-clean-start-v4/)
cover policy validation, independent discovery, freezing, resource accounting,
evaluation, and paired timing. Reproducing the recorded Torch measurements
also requires the sealed benchmark inputs, native runtime, and private
execution records held with the research artifacts.

Historical verification records use generic paths for local and cluster files.

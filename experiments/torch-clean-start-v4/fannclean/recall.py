"""Paired, equally weighted recall@10 for a measured panel."""

from math import fsum, isclose


def recall_metrics(pairs, max_loss):
    """Include continuations and recall gains. A zero native mean sets a zero floor."""
    if not pairs:
        return dict(
            native_mean_recall=None,
            policy_mean_recall=None,
            relative_mean_recall_loss=None,
            recall_pass=False,
        )
    native = fsum(n for n, _ in pairs) / len(pairs)
    policy = fsum(p for _, p in pairs) / len(pairs)
    if max_loss is None:  # Historical per-case preservation rule.
        passed = all(p + 1e-12 >= n for n, p in pairs)
    else:
        floor = native * (1 - max_loss)
        passed = policy >= floor or isclose(policy, floor, rel_tol=1e-12, abs_tol=0)
    return dict(
        native_mean_recall=native,
        policy_mean_recall=policy,
        relative_mean_recall_loss=(native - policy) / native if native else None,
        recall_pass=passed,
    )

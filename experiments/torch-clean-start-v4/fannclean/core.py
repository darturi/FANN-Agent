"""Strict static task inputs, empty initial workspaces and durable query budgets."""

import errno
import hashlib
import json
import math
import os
import secrets
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

FILTERS = (-1, 743, 527, 310, 192, 108, 32)
ARXIV_FILTERS = (-1, 1, 2, 3, 4, 5, 6)
MIXED_TIMING = "interleaved_vectors_v2"
AGENT_RECALL_LOSS_BUDGET = 0.05
ROLES = {"development", "validation", "test", "excluded_historical"}


def validate_date_ranges(ranges):
    if type(ranges) is not dict or set(ranges) != {str(i) for i in ARXIV_FILTERS[1:]}:
        raise ValueError("six arXiv timestamp windows are required")
    for bounds in ranges.values():
        if (
            type(bounds) is not list
            or len(bounds) != 2
            or any(type(value) is not int or not -(2**63) <= value < 2**63 for value in bounds)
            or bounds[0] > bounds[1]
        ):
            raise ValueError("timestamp windows require ordered inclusive bigint bounds")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for part in iter(lambda: stream.read(1048576), b""):
            h.update(part)
    return h.hexdigest()


def read(path):
    # Atomic replacement on a shared filesystem can invalidate an already-open
    # inode. Reopen only this idempotent read; never retry a native/API operation.
    delays = (0.01, 0.03, 0.1, 0.3, 1.0)
    for attempt in range(len(delays) + 1):
        try:
            return json.loads(Path(path).read_text())
        except OSError as error:
            if error.errno != errno.ESTALE or attempt == len(delays):
                raise
            time.sleep(delays[attempt])


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("wb") as stream:
        stream.write(canonical(value) + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def read_published(path, *, timeout=30):
    """Read a known published object across nodes with temporarily stale directory entries."""
    deadline = time.monotonic() + timeout
    delay = 0.1
    while True:
        try:
            return read(path)
        except FileNotFoundError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(2.0, delay * 2)


def publish_freeze(root, manifest):
    """Make one immutable freeze/comparison visible together, including to concurrent admissions."""
    path = Path(root) / "private/final-manifest.json"
    with tempfile.NamedTemporaryFile(dir=path.parent) as f:
        f.write(canonical(manifest) + b"\n")
        f.flush()
        os.fsync(f.fileno())
        try:
            os.link(f.name, path)
        except FileExistsError as error:
            raise ValueError("comparison/freeze already attached") from error


def frozen(root):
    private = Path(root) / "private"
    return (private / "final-manifest.json").is_file() or (private / "final-freeze.json").is_file()


def final_inputs(root, policy=None, manifest=None):
    """Validate the admitted manifest. Legacy packages stored its two records separately."""
    root = Path(root)
    if manifest is None:
        try:
            manifest = read(root / "private/final-manifest.json")
        except FileNotFoundError:
            try:
                manifest = {
                    "freeze": read(root / "private/final-freeze.json"),
                    "comparison": read(root / "private/comparison.json"),
                }
            except FileNotFoundError as error:
                raise ValueError(
                    "final request requires an independently frozen manifest"
                ) from error
    freeze, refs = manifest["freeze"], manifest["comparison"]
    cfg = read(root / "config.json")
    fixed_hash = (cfg.get("comparison") or {}).get("reference_policy_sha256")
    if fixed_hash and (
        freeze["disposition"]["status"] != "policy_frozen"
        or digest(refs.get("oracle_test")) != fixed_hash
    ):
        raise ValueError("held-out testing requires a finalist and the predeclared fixed reference")
    if (
        freeze["run_id"] != cfg["run_id"]
        or refs["agent_freeze_sha256"] != digest(freeze)
        or (policy is not None and policy != freeze["policy"])
    ):
        raise ValueError("final request must match the independently frozen policy and run")
    return manifest


@dataclass(frozen=True)
class Limits:
    query_cap: int = 300000
    final_reserve: int = 195000
    model_usd: str = "15"
    wall_seconds: int = 21600
    discovery_seconds: int = 14400
    output_tokens: int = 16000
    research_seconds: int = 240
    research_memory_mib: int = 2048
    minimum_rounds: int = 2
    minimum_structures: int = 2
    bootstrap_draws: int = 10000
    control_tolerance: float = 0.02

    def __post_init__(self):
        from decimal import Decimal

        if any(
            type(v) is not int or v <= 0
            for k, v in asdict(self).items()
            if k not in ("model_usd", "control_tolerance")
        ):
            raise ValueError("positive integer resource limits required")
        if not Decimal(self.model_usd).is_finite() or Decimal(self.model_usd) <= 0:
            raise ValueError("positive finite dollar budget required")
        if not 0 < self.control_tolerance < 1 or not 2048 <= self.output_tokens <= 16000:
            raise ValueError("invalid equivalence margin or output budget")
        if not 0 < self.final_reserve < self.query_cap:
            raise ValueError("final reservation must leave an acquisition/search budget")
        if not 0 < self.discovery_seconds < self.wall_seconds:
            raise ValueError("discovery must leave independent final evaluation time")
        if self.minimum_rounds < 2 or self.minimum_structures < 2:
            raise ValueError("normal stopping requires multiple rounds and program structures")


def validate_cases(cases, *, date_ranges=None):
    filters = FILTERS if date_ranges is None else ARXIV_FILTERS
    if date_ranges is not None:
        validate_date_ranges(date_ranges)
    seen, groups = set(), {}
    for case in cases:
        if set(case) != {"handle", "group", "role", "filter", "vector"}:
            raise ValueError("task inputs may contain only static query/split fields")
        h, g, role, t, vector = (case[k] for k in ("handle", "group", "role", "filter", "vector"))
        if not isinstance(h, str) or not h or h in seen or not isinstance(g, str) or not g:
            raise ValueError("unique nonempty query handles and groups required")
        if role not in ROLES or type(t) is not int or t not in filters:
            raise ValueError("invalid split or filter")
        if (
            not isinstance(vector, list)
            or not vector
            or not all(type(v) in (int, float) and math.isfinite(v) for v in vector)
            or (date_ranges is not None and len(vector) != 384)
        ):
            raise ValueError("finite static vectors required")
        previous = groups.setdefault(g, (role, vector, set()))
        if previous[:2] != (role, vector) or t in previous[2]:
            raise ValueError("one vector/split and one case per condition per group required")
        previous[2].add(t)
        seen.add(h)
    if not groups or any(v[2] != set(filters) for v in groups.values()):
        raise ValueError("each query group must include all seven conditions")


def prepare(root, cases, limits=None, *, comparison=None, date_ranges=None):
    """Creates no observations, baseline results, labels, cache, journal or candidate."""
    root = Path(root)
    validate_cases(cases, date_ranges=date_ranges)
    filters = FILTERS if date_ranges is None else ARXIV_FILTERS
    limits = limits or Limits()
    run_id = uuid.uuid4().hex
    paired = None
    if comparison is not None:
        from .comparison import prepare_design

        paired = prepare_design(comparison, cases)
    # Handles are regenerated so past source IDs cannot be used as empirical side channels.
    groups = sorted({r["group"] for r in cases})
    if paired is None:
        secrets.SystemRandom().shuffle(groups)
    else:
        groups.sort(key=lambda group: digest([paired["seed"], group]))
    aliases = {g: f"q{i:04d}" for i, g in enumerate(groups)}
    private = []
    prefix = "v" if date_ranges is None else "d"
    for r in cases:
        group = aliases[r["group"]]
        private.append(
            {
                **r,
                "group": group,
                "handle": group + ("-all" if r["filter"] < 0 else f"-{prefix}{r['filter']}"),
            }
        )
    n, nt = len(private), sum(r["role"] == "test" for r in private)
    # Two randomized-pair blocks; test oracle only on test cases.
    # Full-cohort quality and VM audit, with 16-group independent output panels.
    final_worst = 26 * n + 5 * nt + 512
    if paired:
        # Four quality/reference calls per case, then nine calls per case
        # and five filter/arm warmups per filter in each timing block.
        final_worst = 4 * nt + paired.get("final_blocks", 2) * (9 * nt + 5 * len(filters))
        if "reference_policy_sha256" in paired:
            # Both frozen policies receive quality audits and up to 16 forced-prefix vectors each.
            final_worst = (
                4 * nt
                + 2 * min(nt, 16 * len(filters))
                + paired.get("final_blocks", 2) * (11 * nt + 6 * len(filters))
            )
    if final_worst > limits.final_reserve:
        raise ValueError(f"final schedule needs {final_worst} reserved queries")
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    workspace = root / "agent"
    for name in ("api", "evidence", "policies", "scratch"):
        (workspace / name).mkdir(parents=True)
    # Omission retains the original per-case gate in archived and scripted stages.
    objective = (
        {"max_relative_mean_recall_loss": AGENT_RECALL_LOSS_BUDGET}
        if paired is None or paired["arm"] == "agent"
        else {}
    )
    task_limits = asdict(limits)
    from .comparison import target_free_discovery

    if (paired or {}).get("freeze_on_development_target") or target_free_discovery(paired or {}):
        task_limits.pop("minimum_structures")
    task = {
        **objective,
        "schema": "fannagent.clean-task.v1",
        "run_id": run_id,
        "conditions": list(filters),
        **({"update_date_ts_inclusive_ranges": date_ranges} if date_ranges is not None else {}),
        "limits": task_limits,
        "queries": [
            {k: r[k] for k in ("handle", "group", "filter")}
            for r in private
            if r["role"] == "development"
        ],
    }
    write(workspace / "task.json", task)
    (workspace / "evidence/observations.jsonl").write_bytes(b"")
    write(root / "private/cases.json", private)
    write(
        root / "config.json",
        {
            "run_id": run_id,
            "limits": asdict(limits),
            "final_worst": final_worst,
            **({"conditions": list(filters)} if date_ranges is not None else {}),
            **objective,
            **({"comparison": paired} if paired else {}),
        },
    )
    return task


def seal_initial(root):
    root = Path(root)
    workspace = root / "agent"
    if any((workspace / "policies").iterdir()) or any((workspace / "scratch").iterdir()):
        raise ValueError("initial policy and scratch directories must be empty")
    if (workspace / "evidence/observations.jsonl").read_bytes():
        raise ValueError("initial empirical evidence must be empty")
    allowed = {"task.json", "evidence/observations.jsonl"}
    for p in workspace.rglob("*"):
        if p.is_symlink():
            raise ValueError("initial workspace cannot contain links")
        if (
            p.is_file()
            and p.relative_to(workspace).as_posix() not in allowed
            and p.parent != workspace / "api"
        ):
            raise ValueError("unexpected initial file/history")
    files = {
        p.relative_to(workspace).as_posix(): sha(p) for p in workspace.rglob("*") if p.is_file()
    }
    inputs = {p: sha(root / p) for p in ("config.json", "private/cases.json")}
    manifest = {
        "run_id": read(root / "config.json")["run_id"],
        "initial_empirical_records": 0,
        "files": files,
        "static_inputs": inputs,
    }
    write(root / "initial-seal.json", manifest)
    return manifest


def verify_initial(root):
    root = Path(root)
    seal = read(root / "initial-seal.json")
    if any(p.is_symlink() for p in (root / "agent").rglob("*")):
        raise ValueError("initial workspace links rejected")
    files = {
        p.relative_to(root / "agent").as_posix(): sha(p)
        for p in (root / "agent").rglob("*")
        if p.is_file()
    }
    if (
        seal["run_id"] != read(root / "config.json")["run_id"]
        or seal["initial_empirical_records"] != 0
        or seal["files"] != files
    ):
        raise ValueError("initial workspace changed or inherited evidence/history is present")
    if any(sha(root / p) != h for p, h in seal["static_inputs"].items()):
        raise ValueError("sealed static query inputs changed")


class Ledger:
    """Serialized worker: persist reservation before work and a debit before each query."""

    def __init__(self, path, limits, run_id, checkpoint_every=1):
        self.path, self.limits = Path(path), limits
        if type(checkpoint_every) is not int or checkpoint_every < 1:
            raise ValueError("positive progress checkpoint interval required")
        self.checkpoint_every, self.pending = checkpoint_every, None
        if not self.path.exists():
            write(self.path, {"run_id": run_id, "charged": 0, "requests": {}})
        if read(self.path).get("run_id") != run_id:
            raise ValueError("cross-run query ledger rejected")

    def check_available(self, worst, final=False):
        s = read(self.path)
        if any(r["status"] == "open" for r in s["requests"].values()):
            raise ValueError("uncertain native request; do not redispatch")
        ceiling = (
            self.limits.query_cap if final else self.limits.query_cap - self.limits.final_reserve
        )
        if type(worst) is not int or worst <= 0 or s["charged"] + worst > ceiling:
            raise ValueError("query budget would invade the frozen final reservation")

    def reserve(self, identity, worst, final=False, *, kind=None):
        s = read(self.path)
        if identity in s["requests"] or any(r["status"] == "open" for r in s["requests"].values()):
            raise ValueError("duplicate or uncertain native request; recover without redispatch")
        ceiling = (
            self.limits.query_cap if final else self.limits.query_cap - self.limits.final_reserve
        )
        if type(worst) is not int or worst <= 0 or s["charged"] + worst > ceiling:
            raise ValueError("query budget would invade the frozen final reservation")
        s["charged"] += worst
        s["requests"][identity] = {
            "status": "open",
            "reserved": worst,
            "actual": 0,
            "kind": kind,
            "operations": {},
        }
        write(self.path, s)

    def tick(self, identity, operation):
        s = self.pending if self.pending is not None else read(self.path)
        r = s["requests"][identity]
        if r["status"] != "open" or r["actual"] >= r["reserved"]:
            raise ValueError("request query envelope exhausted")
        r["actual"] += 1
        r["operations"][operation] = r["operations"].get(operation, 0) + 1
        self.pending = s
        if r["actual"] % self.checkpoint_every == 0:
            self.flush()
        return r["actual"]

    def flush(self):
        if self.pending is not None:
            write(self.path, self.pending)
            self.pending = None

    @contextmanager
    def checkpoint_on_exit(self):
        # The entire request remains charged at its durable worst case until
        # verified cleanup. A hard kill loses at most a progress checkpoint,
        # never its reservation or the protection of the total query ceiling.
        try:
            yield
        finally:
            self.flush()

    def settle(self, identity, cleanup_verified):
        if not cleanup_verified:
            raise ValueError("do not release uncertain queries before verified cleanup")
        self.flush()
        s = read(self.path)
        r = s["requests"][identity]
        if r["status"] != "open":
            raise ValueError("request already settled")
        s["charged"] -= r["reserved"] - r["actual"]
        r["status"] = "settled"
        write(self.path, s)


def append_evidence(workspace, run_id, response):
    """Only successful, bound worker responses may enter the read-only evidence mount."""
    if response.get("run_id") != run_id or response.get("status") != "complete":
        raise ValueError("cross-run/unsettled evidence rejected")
    records = response.get("evidence", [])
    for r in records:
        if (
            r.get("run_id") != run_id
            or r.get("request_id") != response["request_id"]
            or r.get("query_ordinal", 0) <= 0
        ):
            raise ValueError("evidence lacks same-run executed-query provenance")
    path = Path(workspace) / "evidence/observations.jsonl"
    with path.open("ab") as out:
        for record in records:
            out.write(canonical(record) + b"\n")
        out.flush()
        os.fsync(out.fileno())

"""Run development-only native probes and the interleaved timing controls."""

import argparse
import os
from collections import Counter
from pathlib import Path

from fannagent.api.broad_policy import condition_name

from .core import ARXIV_FILTERS, MIXED_TIMING, read, sha, write
from .deploy import compile_request, package, verify_package, verify_running_code
from .engine import bindings, empty, score
from .postgres import Postgres
from .timing import measure, summarize


def probe():
    return {
        "kind": "screen",
        "handles": [],
        "blocks": 2,
        "policies": [
            {
                **empty(),
                "name": "arxiv-preflight-probe",
                "rationale": "Exercise native checkpoints and forced prefix parity.",
                "programs": {
                    condition_name(t): {
                        "checkpoints": [1, 3, 9, 16, 32, 64],
                        "root": ["ge", ["feature", "qualifying_count"], 1],
                        "updates": {},
                    }
                    for t in ARXIV_FILTERS
                },
            }
        ],
    }


def prepare_stage(root, inputs, engine, snapshot, runtime, research_image, groups=64):
    manifest = read(inputs / "manifest.json")
    panel = "preflight-cases.json" if groups == 64 else "cases.json"
    for name in (panel, "date-ranges.json"):
        if sha(inputs / name) != manifest["sha256"][name]:
            raise ValueError(f"arXiv {name} does not match the input manifest")
    cases = [r for r in read(inputs / panel) if r["role"] == "development"]
    cases = cases[: groups * len(ARXIV_FILTERS)]
    if not 2 <= groups <= manifest["query_groups"]["development"] or len(cases) != groups * len(
        ARXIV_FILTERS
    ):
        raise ValueError("preflight needs the requested number of complete development groups")
    package(
        root,
        cases,
        engine,
        snapshot,
        runtime,
        research_image,
        database_user="arxiv",
        date_ranges=read(inputs / "date-ranges.json"),
        rows=manifest["rows"],
    )
    verify_package(root)
    directory = root / "probe"
    directory.mkdir()
    compile_request(root, directory, probe())


def execute(root, blocks):
    verify_package(root)
    verify_running_code(root)
    cases = read(root / "private/cases.json")
    if {r["role"] for r in cases} != {"development"}:
        raise ValueError("refusing to open any non-development query during preflight")
    directory = root / "probe"
    module = read(directory / "module.json")
    if sha("/opt/postgresql/lib/vector.so") != module["sha256"]:
        raise ValueError("preflight runtime does not have the compiled workload module")
    calls = Counter()
    stops = Counter()
    probe_records = []
    with Postgres(root, bindings(probe(), ARXIV_FILTERS), directory) as worker:
        versions = worker.keeper.execute(
            "SELECT current_setting('server_version'), extversion "
            "FROM pg_extension WHERE extname='vector'"
        ).fetchone()
        for t, eligible in worker.eligible.items():
            predicate = "" if t == -1 else " WHERE update_date_ts BETWEEN %s AND %s"
            params = () if t == -1 else worker.date_ranges[str(t)]
            sql_ids = {
                row[0]
                for row in worker.keeper.execute(
                    "SELECT id FROM public.arxiv_titles" + predicate, params
                )
            }
            if sql_ids != eligible:
                raise ValueError(f"native map membership differs from SQL in condition {t}")
        print("SQL membership agrees with native maps for all seven conditions", flush=True)

        def query(case, family, reader=0, **kwargs):
            result = worker.execute(case, family, reader=reader, **kwargs)
            calls[family] += 1
            result["query_ordinal"] = calls.total()
            return result

        for case in cases[: 8 * len(ARXIV_FILTERS)]:
            native = query(case, "native", audit=True)
            truth = query(case, "exact")["output"]
            candidate = query(case, "candidate:0", audit=True)
            matched = query(case, "matched:0", audit=True)
            if len(truth) < 10 or any(a[1] > b[1] for a, b in zip(truth, truth[1:])):
                raise ValueError("invalid ordered exact top-10 output")
            if (
                matched["checkpoint"]
                or matched["output"] != native["output"]
                or matched["layer0_work"] != native["layer0_work"]
            ):
                raise ValueError("matched continuation changed native execution")
            if any(result["fault"] or result["exhausted"] for result in (candidate, matched)):
                raise ValueError("unexpected probe VM fault or fuel exhaustion")
            checkpoint = candidate["checkpoint"]
            if checkpoint:
                forced = query(case, "forced", checkpoint=checkpoint)
                if forced["checkpoint"] != checkpoint or forced["output"] != candidate["output"]:
                    raise ValueError(
                        "compiled stop output differs from the independently forced prefix"
                    )
                stops[case["filter"]] += 1
            elif candidate["output"] != native["output"]:
                raise ValueError("continued candidate changed native output")
            probe_records.append(
                {
                    "handle": case["handle"],
                    "condition": case["filter"],
                    "checkpoint": checkpoint,
                    "native_count": len(native["output"]),
                    "native_recall_at_10": score(native["output"], truth),
                    "native_layer0_work": native["layer0_work"],
                    "candidate_layer0_work": candidate["layer0_work"],
                }
            )
        write(directory / "native-probes.json", probe_records)
        if set(stops) != set(ARXIV_FILTERS):
            raise ValueError("preflight did not exercise a native stop for every condition")
        print(
            f"Scoring, VM audit, and forced-prefix parity passed on {len(probe_records)} cases",
            flush=True,
        )
        expected = {}

        def timed_query(case, family, reader):
            result = query(case, family, reader)
            prior = expected.setdefault(case["handle"], result["output"])
            if result["output"] != prior:
                raise ValueError("native clone or empty program changed the timed result")
            if calls.total() % (len(cases) * 5) == 0:
                print(f"{calls.total()} PostgreSQL queries executed", flush=True)
            return result

        samples = measure(
            cases,
            lambda case: ["clone", "empty"],
            timed_query,
            seed=721831,
            blocks=blocks,
            design=MIXED_TIMING,
        )

    write(directory / "timing-samples.json", samples)
    timing = summarize(samples, seed=721831, per_filter_margin=0.02)
    write(
        directory / "preflight.json",
        {
            "status": "passed" if timing["controls_pass"] else "timing_inconclusive",
            "native_semantics_passed": True,
            "held_out_queries_executed": 0,
            "model_calls": 0,
            "postgres_queries": calls.total(),
            "postgres_queries_by_family": dict(calls),
            "versions": {"postgresql": versions[0], "pgvector": versions[1]},
            "native_module_sha256": module["sha256"],
            "reader_cpus": sorted(os.sched_getaffinity(0))[:4],
            "date_condition_counts": {str(t): len(ids) for t, ids in worker.eligible.items()},
            "development_timing_cases": len(cases),
            "probe_stops_by_condition": {str(t): stops[t] for t in ARXIV_FILTERS},
            "timing": timing,
        },
    )
    print(f"Timing controls {'passed' if timing['controls_pass'] else 'inconclusive'}", flush=True)
    return timing["controls_pass"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    prepare = commands.add_parser("prepare")
    for name in ("root", "inputs", "engine", "snapshot", "runtime"):
        prepare.add_argument(name, type=Path)
    prepare.add_argument("--research-image", required=True)
    prepare.add_argument("--groups", type=int, default=64)
    run = commands.add_parser("execute")
    run.add_argument("root", type=Path)
    run.add_argument("--blocks", type=int, default=6, choices=range(2, 7))
    args = parser.parse_args()
    if args.operation == "prepare":
        prepare_stage(
            args.root,
            args.inputs,
            args.engine,
            args.snapshot,
            args.runtime,
            args.research_image,
            args.groups,
        )
    elif not execute(args.root, args.blocks):
        raise SystemExit(2)


if __name__ == "__main__":
    main()

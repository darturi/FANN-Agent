"""Prepare a nested arXiv corpus and its stopped PostgreSQL snapshot."""

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import tarfile
import tempfile
from pathlib import Path

import numpy as np

from .core import ARXIV_FILTERS, read, sha, validate_cases, write

SOURCE_ROWS = 2_138_591
ROWS = 247_286
DIMENSION = 384
FRACTIONS = (0.01, 0.02, 0.05, 0.10, 0.20, 0.50)
SPLIT = (("development", 450), ("validation", 150), ("test", 275))
ARCHIVE_SHA256 = "a3b074b259017205f7d5459be78329c9762576bc606a7c811593af73a7e7cb45"


def rank(value, purpose):
    return hashlib.sha256(f"fannagent/arxiv-titles-384/v1/{purpose}/{value}".encode()).digest()


def validate_row_count(rows):
    if type(rows) is not int or not 1_000 <= rows <= SOURCE_ROWS:
        raise ValueError("arXiv corpus size must be between 1,000 and the source row count")


def corpus_digest(ordinals):
    return hashlib.sha256(np.asarray(ordinals, dtype="<i8").tobytes()).hexdigest()


def prepare_data(source, output, *, rows=ROWS):
    validate_row_count(rows)
    archive_path = source / "arxiv.tar.gz"
    if sha(archive_path) != ARCHIVE_SHA256:
        raise ValueError("unexpected Qdrant benchmark archive SHA-256")
    # Read only the three regular files by their exact member names.
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="source-", dir=output) as directory:
        directory = Path(directory)
        members = {"vectors.npy", "payloads.jsonl", "tests.jsonl"}
        with tarfile.open(archive_path, "r|gz") as archive:
            for member in archive:
                if member.name in members and member.isfile():
                    with (
                        archive.extractfile(member) as stream,
                        (directory / member.name).open("xb") as out,
                    ):
                        shutil.copyfileobj(stream, out, 4 * 1024 * 1024)
                    members.remove(member.name)
        prepare_members(directory, output, rows=rows)


def prepare_members(source, output, *, rows=ROWS):
    validate_row_count(rows)
    vectors = np.load(source / "vectors.npy", mmap_mode="r", allow_pickle=False)
    if vectors.shape != (SOURCE_ROWS, DIMENSION) or vectors.dtype != np.dtype("<f4"):
        raise ValueError("unexpected Qdrant vector matrix")
    ranked_ordinals = sorted(range(SOURCE_ROWS), key=lambda i: rank(i, "corpus"))[:rows]
    base = (
        {"rows": ROWS, "corpus_row_ids_sha256": corpus_digest(sorted(ranked_ordinals[:ROWS]))}
        if rows > ROWS
        else None
    )
    ordinals = sorted(ranked_ordinals)
    selected = set(ordinals)
    dates = []
    rows_read = 0
    with (source / "payloads.jsonl").open() as payloads, (output / "rows.copy").open("xb") as out:
        out.write(b"PGCOPY\n\xff\r\n\0" + struct.pack("!ii", 0, 0))
        for ordinal, line in enumerate(payloads):
            rows_read = ordinal + 1
            if ordinal not in selected:
                continue
            row = json.loads(line, parse_float=str)
            source_id = str(row["id"]).encode()
            timestamp = row["update_date_ts"]
            vector = vectors[ordinal]
            if type(timestamp) is not int or not np.isfinite(vector).all() or not np.any(vector):
                raise ValueError(f"invalid selected payload or vector at source row {ordinal}")
            dates.append(timestamp)
            out.write(struct.pack("!hiqiqi", 4, 8, ordinal, 8, timestamp, len(source_id)))
            out.write(source_id)
            out.write(struct.pack("!ihh", 4 + DIMENSION * 4, DIMENSION, 0))
            out.write(vector.astype(">f4").tobytes())
        if rows_read != SOURCE_ROWS or len(dates) != rows:
            raise ValueError("Qdrant vector and payload rows do not align")
        out.write(struct.pack("!h", -1))

    dates = np.sort(dates)
    ranges, counts = {}, {}
    for condition, fraction in zip(ARXIV_FILTERS[1:], FRACTIONS, strict=True):
        size = round(fraction * rows)
        first = (rows - size) // 2
        lo, hi = int(dates[first]), int(dates[first + size - 1])
        ranges[str(condition)] = [lo, hi]
        counts[str(condition)] = int(np.count_nonzero((lo <= dates) & (dates <= hi)))

    queries = {}
    with (source / "tests.jsonl").open() as stream:
        for line in stream:
            row = json.loads(line)
            conditions = row["conditions"].get("and", [])
            if len(conditions) != 1 or "range" not in conditions[0].get("update_date_ts", {}):
                continue
            vector = np.asarray(row["query"], dtype="<f4")
            if vector.shape != (DIMENSION,) or not np.isfinite(vector).all() or not np.any(vector):
                raise ValueError("invalid published query embedding")
            queries[hashlib.sha256(vector.tobytes()).hexdigest()] = vector.tolist()
    ranked = sorted(queries, key=lambda key: rank(key, "query"))
    if len(ranked) < sum(count for _, count in SPLIT):
        raise ValueError("not enough unique date-range query vectors for the declared split")
    cases, offset = [], 0
    for role, count in SPLIT:
        for key in ranked[offset : offset + count]:
            cases.extend(
                {
                    "handle": f"{key}-{t}",
                    "group": key,
                    "role": role,
                    "filter": t,
                    "vector": queries[key],
                }
                for t in ARXIV_FILTERS
            )
        offset += count
    validate_cases(cases, date_ranges=ranges)
    write(output / "date-ranges.json", ranges)
    write(output / "cases.json", cases)
    write(output / "preflight-cases.json", cases[: 64 * len(ARXIV_FILTERS)])
    write(
        output / "manifest.json",
        {
            "source_archive_sha256": ARCHIVE_SHA256,
            "source_rows": SOURCE_ROWS,
            "rows": rows,
            "dimension": DIMENSION,
            "corpus_row_ids_sha256": corpus_digest(ordinals),
            **({"nested_base": base} if base is not None else {}),
            "date_condition_counts": counts,
            "unique_published_date_query_vectors": len(queries),
            "query_groups": dict(SPLIT),
            "sha256": {p.name: sha(p) for p in sorted(output.iterdir()) if p.is_file()},
        },
    )


def build_snapshot(inputs, snapshot, pg_bin):
    if os.getuid() == 0:
        raise ValueError("PostgreSQL snapshot construction needs an unprivileged user")
    manifest = read(inputs / "manifest.json")
    expected_rows = manifest["rows"]
    validate_row_count(expected_rows)
    copy_file = inputs / "rows.copy"
    if sha(copy_file) != manifest["sha256"][copy_file.name]:
        raise ValueError("COPY input changed since arXiv preparation")
    snapshot.mkdir(parents=True, exist_ok=False)

    def run(*args, **kwargs):
        subprocess.run(args, check=True, **kwargs)

    run(
        pg_bin / "initdb",
        "-D",
        snapshot,
        "-A",
        "trust",
        "-U",
        "arxiv",
        "--no-locale",
        "--encoding=UTF8",
    )
    ctl = (pg_bin / "pg_ctl", "-D", snapshot)
    with tempfile.TemporaryDirectory(prefix="arxiv-pg-") as socket:
        run(
            *ctl,
            "-l",
            snapshot.parent / "build-postgres.log",
            "-o",
            f"-k {socket} -c listen_addresses='' -c max_parallel_maintenance_workers=0 "
            "-c maintenance_work_mem=512MB -c autovacuum=off",
            "-w",
            "start",
        )
        try:
            psql = (pg_bin / "psql", "-X", "-v", "ON_ERROR_STOP=1", "-h", socket, "-U", "arxiv")
            run(*psql, "-d", "postgres", "-c", "CREATE DATABASE arxiv_titles")
            ddl = """CREATE EXTENSION vector;
CREATE TABLE arxiv_titles (id bigint PRIMARY KEY, update_date_ts bigint NOT NULL,
    source_id text NOT NULL, embedding vector(384) NOT NULL);
"""
            run(*psql, "-d", "arxiv_titles", "-c", ddl)
            with copy_file.open("rb") as stream:
                run(
                    *psql,
                    "-d",
                    "arxiv_titles",
                    "-c",
                    "COPY arxiv_titles FROM STDIN WITH (FORMAT binary)",
                    stdin=stream,
                )
            loaded_rows = subprocess.check_output(
                [*psql, "-d", "arxiv_titles", "-At", "-c", "SELECT count(*) FROM arxiv_titles"],
                text=True,
            ).strip()
            if int(loaded_rows) != expected_rows:
                raise ValueError(f"arXiv snapshot has {loaded_rows} rows, expected {expected_rows}")
            run(
                *psql,
                "-d",
                "arxiv_titles",
                "-c",
                """CREATE INDEX arxiv_titles_hnsw
ON arxiv_titles USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64);
ANALYZE arxiv_titles;
""",
            )
        finally:
            run(*ctl, "-m", "fast", "-w", "stop")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    data = commands.add_parser("prepare-data")
    data.add_argument("source", type=Path)
    data.add_argument("output", type=Path)
    data.add_argument("--rows", type=int, default=ROWS)
    snapshot = commands.add_parser("build-snapshot")
    snapshot.add_argument("inputs", type=Path)
    snapshot.add_argument("snapshot", type=Path)
    snapshot.add_argument("--pg-bin", type=Path, default=Path("/opt/postgresql/bin"))
    args = parser.parse_args()
    if args.operation == "prepare-data":
        prepare_data(args.source, args.output, rows=args.rows)
    else:
        build_snapshot(args.inputs, args.snapshot, args.pg_bin)


if __name__ == "__main__":
    main()

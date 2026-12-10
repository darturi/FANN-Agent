"""Explicit static-asset packaging and trusted compile/container execution."""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from fannagent.api.broad_policy import condition_name

from . import EXPERIMENT, PROJECT
from .core import (
    ARXIV_FILTERS,
    FILTERS,
    digest,
    final_inputs,
    prepare,
    read,
    seal_initial,
    sha,
    write,
)
from .engine import bindings, empty

NEUTRAL_STUDY = (
    "static bool CompiledStudyRule(int arm,int filter,int cp,int count,"
    "double gap,double tenth,int turnover) { return false; }\n"
)
NEUTRAL_V2 = """static bool V2ArmDeclared(int arm) { return false; }
static int V2Mask(int arm,int filter,int cp) { return 0; }
static bool V2ForceContinue(int arm) { return false; }
static bool V2Decision(int arm,int filter,int cp,int count,double tenth,double gap,
 int turnover,bool full,bool hasgap,bool hasturn) { return false; }
"""
PREWARM = """
/* Trusted benchmark setup only; no policy can invoke this function. */
#include "storage/bufmgr.h"
PG_FUNCTION_INFO_V1(fannclean_prewarm_index);
Datum fannclean_prewarm_index(PG_FUNCTION_ARGS) {
 Relation rel=index_open(PG_GETARG_OID(0),AccessShareLock);
 BlockNumber count=RelationGetNumberOfBlocks(rel);
 for(BlockNumber block=0;block<count;block++) {
  Buffer buffer;
  CHECK_FOR_INTERRUPTS();
  buffer=ReadBufferExtended(rel,MAIN_FORKNUM,block,RBM_NORMAL,NULL);
  ReleaseBuffer(buffer);
 }
 index_close(rel,AccessShareLock);
 PG_RETURN_INT64((int64)count);
}
"""


def native_attach_rows(text, rows):
    start = "PG_FUNCTION_INFO_V1(fannbench_confirm_attach);"
    end = "PG_FUNCTION_INFO_V1(fannbench_confirm_last);"
    before, first, rest = text.partition(start)
    attach, last, after = rest.partition(end)
    if not (first and last):
        raise ValueError("missing native shared membership attach function")
    for pattern in (
        "{heap, index, 247286, expectedPassing}",
        "expectedPassing > 247286",
        "PG_RETURN_INT32(247286);",
    ):
        if attach.count(pattern) != 1:
            raise ValueError("native shared membership row count did not match exactly")
        attach = attach.replace(pattern, pattern.replace("247286", str(rows)))
    return before + first + attach + last + after


def software_tree(source, target, *, date_filters=False, rows=247_286):
    """Copy software, replacing every fitted policy header with data-free stubs."""
    source, target = Path(source), Path(target)
    if any(p.is_symlink() for p in source.rglob("*")):
        raise ValueError("engine software must not contain links")
    allowed = {".c", ".h", ".inc", ".sql", ".control", ".mk"}
    for p in source.rglob("*"):
        if not p.is_file() or not (p.suffix in allowed or p.name in ("Makefile", "LICENSE")):
            continue
        if p.name.startswith("compiled_"):
            continue
        dest = target / p.relative_to(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, dest)
    if (
        not (target / "src/hnswutils.c").exists()
        or "broad_runtime.inc" not in (target / "src/hnswutils.c").read_text()
    ):
        raise ValueError("a qualified v3 software engine template is required")
    (target / "src/compiled_study_policies.inc").write_text(NEUTRAL_STUDY)
    (target / "src/compiled_v2.inc").write_text(NEUTRAL_V2)
    from fannproto3.compiler import compile_programs

    code, _ = compile_programs([{"arm": 89, "policy": empty(), "force_continue": False}])
    (target / "src/compiled_v3.inc").write_text(code)
    # Disable every legacy policy arm. Arm 10 remains a private forced-prefix primitive.
    p = target / "src/fannbench.c"
    text = p.read_text()
    pattern = (
        r"arm < 0 \|\| \(arm > 11 && !FannbenchV2ArmDeclared\(arm\)"
        r" && !FannbenchV3ArmDeclared\(arm\)\)"
    )
    text, n = re.subn(pattern, "(arm != 10 && !FannbenchV3ArmDeclared(arm))", text)
    if n != 1 and text.count("(arm != 10 && !FannbenchV3ArmDeclared(arm))") != 1:
        raise ValueError("legacy-arm isolation patch did not match exactly")
    if date_filters:
        old = (
            r"\(threshold != -1 && threshold != 743 && threshold != 527 && threshold != 310 &&\s+"
            r"threshold != 192 && threshold != 108 && threshold != 32\)"
        )
        allowed = "(" + " && ".join(f"threshold != {i}" for i in ARXIV_FILTERS) + ")"
        text, matches = re.subn(old, allowed, text)
        if matches != 1:
            raise ValueError("native arXiv condition binding did not match the qualified engine")
    if rows != 247_286:
        text = native_attach_rows(text, rows)
    p.write_text(text)
    if "PG_FUNCTION_INFO_V1(fannclean_prewarm_index);" not in text:
        p.write_text(text + PREWARM)
    elif not text.endswith(PREWARM):
        raise ValueError("unexpected benchmark prewarm implementation")
    # Reuse the scan's existing neighborhood counter. It counts the single
    # entry even when that distance was computed in an upper layer.
    runtime = target / "src/broad_runtime.inc"
    utils = target / "src/hnswutils.c"
    edits = [
        (
            runtime,
            " int cp,mask,remaining,countUnits; bool exhausted,fault,decision;",
            """ int cp,mask,remaining,countUnits,collectionUnits,rejectedCollectionCharge;
 bool exhausted,fault,decision;""",
        ),
        (
            runtime,
            "static int v3Remaining,v3PreviousCheckpoint,v3CurrentArm,v3FrameCount;",
            """static int v3Remaining,v3PreviousCheckpoint,v3CurrentArm,v3FrameCount;
static int v3RejectedCharge;""",
        ),
        (
            runtime,
            " if(units<0||v3Remaining<units) {v3Exhausted=true;return false;}",
            """ if(units<0||v3Remaining<units) {
  v3Exhausted=true;
  if(v3AuditEnabled) v3RejectedCharge=units;
  return false;
 }""",
        ),
        (
            runtime,
            " const V3Step *step;int mask,count=0,total=0,countUnits=0,turnover=0;",
            """ const V3Step *step;int mask,count=0,total=0,countUnits=0,turnover=0;
 int auditFuelAtEntry=0,collectionUnits=0,rejectedCollectionCharge=0;""",
        ),
        (
            runtime,
            " if(!mask) return false;",
            """ if(!mask) return false;
 if(v3AuditEnabled) {auditFuelAtEntry=v3Remaining;v3RejectedCharge=0;}""",
        ),
        (
            runtime,
            " if((mask&V3_DECIDE)&&!v3Exhausted&&!v3Fault) {",
            """ if(v3AuditEnabled) {
  collectionUnits=auditFuelAtEntry-v3Remaining;
  rejectedCollectionCharge=v3RejectedCharge;
 }
 if((mask&V3_DECIDE)&&!v3Exhausted&&!v3Fault) {""",
        ),
        (
            runtime,
            "  memcpy(frame->features,values,sizeof(values));",
            """  frame->collectionUnits=collectionUnits;
  frame->rejectedCollectionCharge=rejectedCollectionCharge;
  memcpy(frame->features,values,sizeof(values));""",
        ),
        (
            runtime,
            '  appendStringInfoString(&out,"]}");',
            r"""  appendStringInfo(&out,
   "],\"collection_units\":%d,\"rejected_collection_charge\":%d}",
   f->collectionUnits,f->rejectedCollectionCharge);""",
        ),
        (
            runtime,
            "PG_FUNCTION_INFO_V1(fannbench_v3_audit_enable);",
            """static int64 v3TerminalWork = -1;
PG_FUNCTION_INFO_V1(fannclean_terminal_work);
Datum fannclean_terminal_work(PG_FUNCTION_ARGS) {
 if (v3TerminalWork < 0) elog(ERROR, "missing layer-zero scan audit");
 PG_RETURN_INT64(v3TerminalWork);
}
PG_FUNCTION_INFO_V1(fannbench_v3_audit_enable);""",
        ),
        (
            runtime,
            "v3AuditEnabled=PG_GETARG_BOOL(0);",
            "v3TerminalWork=-1;v3AuditEnabled=PG_GETARG_BOOL(0);",
        ),
        (
            utils,
            "/* Add each element of W to w */",
            """if (v3AuditEnabled && lc == 0 && !inserting && index != NULL)
	{
		if (tuples == NULL || !initVisited || discarded != NULL || list_length(ep) != 1 ||
			DatumGetPointer(q->value) == NULL || v3TerminalWork >= 0)
			elog(ERROR, "expected one non-iterative layer-zero scan");
		v3TerminalWork = *tuples -
			(HnswPtrAccess(base, ((HnswSearchCandidate *) linitial(ep))->element)->level != 0);
	}

	/* Add each element of W to w */""",
        ),
    ]
    for path, original, patched in edits:
        source_text = path.read_text()
        if source_text.count(patched) == 1:
            continue
        if source_text.count(original) != 1:
            raise ValueError("native audit instrumentation anchor changed: " + path.name)
        path.write_text(source_text.replace(original, patched))


def recorded_assets(stage):
    """Load only the pinned static asset bindings from a previously prepared package."""
    stage = Path(stage).resolve()
    seal = read(stage / "package-seal.json")
    fields = ("deployment.json", "private/snapshot-seal.json", "private/backend.json")
    engine = stage / "private/engine"
    files = {p.relative_to(stage).as_posix() for p in engine.rglob("*") if p.is_file()}
    expected = {rel for rel in seal if rel.startswith("private/engine/")}
    if not files or files != expected:
        raise ValueError("recorded engine source differs from its static package seal")
    for rel in (*fields, *sorted(files)):
        path = stage / rel
        if path.is_symlink() or sha(path) != seal.get(rel):
            raise ValueError("recorded static asset differs from package seal: " + rel)
    deployment, snapshot_seal, backend = (read(stage / rel) for rel in fields)
    if (
        not Path(deployment["image"]).is_absolute()
        or not Path(deployment["snapshot"]).is_absolute()
    ):
        raise ValueError("recorded runtime and snapshot paths must be absolute")
    if not re.fullmatch(r"[0-9a-f]{64}", deployment["image_sha256"]) or not snapshot_seal:
        raise ValueError("recorded worker assets require content identities")
    return deployment, snapshot_seal, backend.get("database_user"), engine


def package(
    root,
    cases,
    engine_source,
    snapshot,
    image,
    research_image,
    limits=None,
    *,
    database_user=None,
    comparison=None,
    asset_stage=None,
    date_ranges=None,
    rows=None,
):
    """Offline preparation only. No Docker, database, provider or scheduler invocation."""
    root = Path(root).resolve()
    if asset_stage is not None:
        if any(
            v is not None
            for v in (
                engine_source,
                snapshot,
                image,
                research_image,
                database_user,
                date_ranges,
                rows,
            )
        ):
            raise ValueError("choose a recorded static asset stage or provide explicit assets")
        deployment, snapshot_seal, database_user, engine_source = recorded_assets(asset_stage)
        research_image = deployment["research_image"]
        snapshot = Path(deployment["snapshot"])
    else:
        if any(v is None for v in (engine_source, snapshot, image, research_image)):
            raise ValueError("engine source, snapshot and both runtime images are required")
        snapshot, image = Path(snapshot).resolve(), Path(image).resolve()
        if not (snapshot / "PG_VERSION").is_file() or (snapshot / "postmaster.pid").exists():
            raise ValueError("a stopped static PostgreSQL snapshot directory is required")
        if any(p.is_symlink() for p in snapshot.rglob("*")):
            raise ValueError("snapshot links are not allowed")
        deployment = {
            "image": str(image),
            "image_sha256": sha(image),
            "snapshot": str(snapshot),
            "research_image": research_image,
        }
        snapshot_seal = {
            str(p.relative_to(snapshot)): sha(p) for p in snapshot.rglob("*") if p.is_file()
        }
    if any(
        root.is_relative_to(Path(p).resolve()) or Path(p).resolve().is_relative_to(root)
        for p in (engine_source, snapshot, EXPERIMENT, PROJECT / "src")
    ):
        raise ValueError("output must be separate from static source/input trees")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", research_image):
        raise ValueError("offline research image must be pinned by digest")
    rows = 247_286 if rows is None else rows
    if type(rows) is not int or not 0 < rows < 2**31:
        raise ValueError("the static corpus row count must be a positive 32-bit integer")
    task = prepare(root, cases, limits, comparison=comparison, date_ranges=date_ranges)
    code = root / "code"
    if (PROJECT / "host-vendor").is_dir():
        shutil.copytree(
            PROJECT / "host-vendor",
            code / "host-vendor",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    shutil.copytree(
        EXPERIMENT / "fannclean",
        code / "experiments/torch-clean-start-v4/fannclean",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(
        PROJECT / "src/fannagent",
        code / "src/fannagent",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(
        PROJECT / "experiments/filtered-ann-protocol-v3/fannproto3",
        code / "experiments/filtered-ann-protocol-v3/fannproto3",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    software_tree(
        engine_source, root / "private/engine", date_filters=date_ranges is not None, rows=rows
    )
    api = root / "agent/api"
    shutil.copyfile(PROJECT / "src/fannagent/api/broad_policy.py", api / "broad_contract.py")
    from .comparison import INDEPENDENT_MODE

    if (comparison or {}).get("mode") != INDEPENDENT_MODE:
        shutil.copyfile(EXPERIMENT / "fannclean/fit.py", api / "fit.py")
    shutil.copyfile(EXPERIMENT / "fannclean/recall.py", api / "recall.py")
    backend = {
        "snapshot": "/database-snapshot",
        "rows": rows,
        "database": "torch_reviews",
        "pg_ctl": "/opt/postgresql/bin/pg_ctl",
    }
    if database_user:
        backend["database_user"] = database_user
    if date_ranges is not None:
        backend.update(database="arxiv_titles", date_ranges=date_ranges)
    write(root / "private/backend.json", backend)
    write(root / "deployment.json", deployment)
    # Snapshot identity covers every byte, not a past measurement-derived summary.
    write(root / "private/snapshot-seal.json", snapshot_seal)
    seal_initial(root)
    inputs = [p for p in root.rglob("*") if p.is_file() and p.name != "package-seal.json"]
    write(root / "package-seal.json", {p.relative_to(root).as_posix(): sha(p) for p in inputs})
    return task


def verify_package(root):
    root = Path(root)
    for rel, expected in read(root / "package-seal.json").items():
        path = root / rel
        if path.is_symlink() or sha(path) != expected:
            raise ValueError("sealed software/static input changed: " + rel)


def verify_running_code(root):
    """Reject a controller/worker checkout that differs from its sealed software."""
    sources = list((EXPERIMENT / "fannclean").glob("*.py"))
    sources += [PROJECT / "src/fannagent/api/broad_policy.py"]
    sources += list((PROJECT / "experiments/filtered-ann-protocol-v3/fannproto3").glob("*.py"))
    for source in sources:
        target = Path(root) / "code" / source.relative_to(PROJECT)
        if not target.is_file() or sha(source) != sha(target):
            raise ValueError("executing software differs from sealed package: " + source.name)


def compile_request(root, directory, payload, final_manifest=None):
    from fannproto3.compiler import compile_programs

    root, directory = Path(root), Path(directory)
    conditions = read(root / "config.json").get("conditions", FILTERS)
    assigned = bindings(payload, conditions)
    if payload["kind"] == "final":
        refs = final_inputs(root, payload["policies"][0], final_manifest)["comparison"]
        allowed = {condition_name(t) for t in conditions}
        for name in ("oracle_full", "oracle_test"):
            if name in refs:
                if not set(refs[name]["programs"]) <= allowed:
                    raise ValueError("reference policy has a condition outside the sealed workload")
                assigned[name] = (refs[name], False)
    arms = {name: 60 + i for i, name in enumerate(assigned)}
    entries = [
        {"arm": arms[name], "policy": p, "force_continue": f} for name, (p, f) in assigned.items()
    ]
    code, manifest = compile_programs(entries)
    engine = directory / "engine"
    shutil.copytree(root / "private/engine", engine)
    (engine / "src/compiled_v3.inc").write_text(code)
    result = subprocess.run(
        ["make", "-j1", "OPTFLAGS=", "PG_CONFIG=/opt/postgresql/bin/pg_config"],
        cwd=engine,
        capture_output=True,
        timeout=600,
    )
    (directory / "build.log").write_bytes(result.stdout + result.stderr)
    if result.returncode:
        raise ValueError("trusted native compiler/build failed")
    shutil.copyfile(engine / "vector.so", directory / "vector.so")
    write(
        directory / "module.json",
        {"sha256": sha(directory / "vector.so"), "arms": arms, "manifest_hash": digest(manifest)},
    )


def verify_runtime_assets(root):
    root = Path(root)
    config = read(root / "deployment.json")
    if sha(config["image"]) != config["image_sha256"]:
        raise ValueError("runtime image changed")
    snapshot = Path(config["snapshot"])
    if not (snapshot / "PG_VERSION").is_file() or (snapshot / "postmaster.pid").exists():
        raise ValueError("the bound snapshot must be stopped")
    expected = read(root / "private/snapshot-seal.json")
    observed = {}
    for path in snapshot.rglob("*"):
        if path.is_symlink():
            raise ValueError("snapshot links are not allowed")
        if path.is_file():
            name = path.relative_to(snapshot).as_posix()
            if name not in expected or sha(path) != expected[name]:
                raise ValueError("static snapshot changed: " + name)
            observed[name] = expected[name]
    if observed != expected:
        raise ValueError("static snapshot is missing sealed files")


class ContainerExecutor:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def __call__(self, identity, payload, timeout, final_manifest=None):
        begun = time.monotonic()
        root = self.root
        config = read(root / "deployment.json")
        verify_runtime_assets(root)
        directory = root / "private/builds" / identity
        directory.mkdir(parents=True, exist_ok=False)
        action_input = payload
        if payload["kind"] == "final":
            action_input = {
                "payload": payload,
                "final_manifest": final_inputs(root, payload["policies"][0], final_manifest),
            }
        write(directory / "payload.json", action_input)
        prefix = [
            "/share/apps/apptainer/bin/apptainer",
            "exec",
            "--cleanenv",
            "--containall",
            "--no-home",
            "--bind",
            f"{root}:/stage:rw",
            "--bind",
            f"{root / 'code'}:/code:ro",
            "--env",
            "PYTHONPATH=/code/experiments/torch-clean-start-v4:/code/src:"
            "/code/experiments/filtered-ann-protocol-v3:/opt/torch-reviews/vendor",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "OPENBLAS_NUM_THREADS=1",
            "--env",
            "OMP_NUM_THREADS=1",
        ]
        relative = directory.relative_to(root).as_posix()
        subprocess.run(
            prefix
            + [
                config["image"],
                "python",
                "-B",
                "-m",
                "fannclean.driver",
                "compile",
                "--root",
                "/stage",
                "--directory",
                "/stage/" + relative,
            ],
            check=True,
            timeout=min(timeout, 900),
        )
        remaining = timeout - (time.monotonic() - begun)
        if remaining <= 0:
            raise TimeoutError("compilation exhausted the action time envelope")
        command = prefix + [
            "--bind",
            f"{directory / 'vector.so'}:/opt/postgresql/lib/vector.so:ro",
            "--bind",
            f"{config['snapshot']}:/database-snapshot:ro",
            config["image"],
            "python",
            "-B",
            "-m",
            "fannclean.driver",
            "execute",
            "--root",
            "/stage",
            "--directory",
            "/stage/" + relative,
            "--identity",
            identity,
        ]
        with (directory / "execute.log").open("wb") as out:
            process = subprocess.Popen(
                command, stdout=out, stderr=subprocess.STDOUT, start_new_session=True
            )
            try:
                rc = process.wait(timeout=remaining)
            except BaseException:
                import signal

                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                raise
        if rc:
            raise ValueError("native action failed; preserve uncertain reservation and logs")
        return read(root / "private/requests" / identity / "response.json")

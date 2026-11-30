"""One serial, finite-clock worker. No scheduler or model-provider client."""

import argparse
import fcntl
import json
import sys
import time
from pathlib import Path

from .comparison import target_free_discovery
from .core import (
    Limits,
    digest,
    final_inputs,
    frozen,
    publish_freeze,
    read,
    read_published,
    verify_initial,
    write,
)
from .deploy import ContainerExecutor, verify_package, verify_running_code, verify_runtime_assets
from .engine import Engine
from .transport import require_authorization


def status(root):
    root = Path(root)
    p = root / "private/worker.json"
    if not p.exists():
        return {"status": "not_started"}
    s = read(p)
    limits = Limits(**read(root / "config.json")["limits"])
    elapsed = max(0, time.time() - s["started_epoch"])
    ledger = (
        read(root / "private/query-ledger.json")
        if (root / "private/query-ledger.json").exists()
        else {"charged": 0}
    )
    development = read(root / "agent/task.json")["queries"]
    cached = {p.name for p in (root / "private/cache").glob("*.json")}
    missing = sum(digest(c["handle"]) + ".json" not in cached for c in development)
    minimum_confirmation = 2 * missing + 2 * len(development) + 18 * min(len(development), 672) + 70
    return {
        **s,
        "discovery_seconds_remaining": max(0, limits.discovery_seconds - elapsed),
        "wall_seconds_remaining": max(0, limits.wall_seconds - elapsed),
        "discovery_queries_remaining": max(
            0, limits.query_cap - limits.final_reserve - ledger["charged"]
        ),
        "minimum_action_queries": 50,
        "minimum_confirmation_queries": minimum_confirmation,
        "queries_charged": ledger["charged"],
        "final_reserved": limits.final_reserve,
    }


def dispatch(root, operation, identity=None, payload=None):
    root = Path(root)
    if operation == "status":
        return status(root)
    s = status(root)
    if operation == "freeze":
        from fannagent.api.broad_policy import validate

        freeze, closed = payload["freeze"], payload["model_closed"]
        if (
            s["status"] != "running"
            or s["wall_seconds_remaining"] <= 60
            or freeze["run_id"] != s["run_id"]
            or freeze.get("test_feedback_seen") is not False
        ):
            raise ValueError("invalid/late policy freeze")
        if (
            closed.get("run_id") != s["run_id"]
            or closed.get("model_closed") is not True
            or closed.get("freeze_sha256") != digest(freeze)
        ):
            raise ValueError("close the matching model conversation before attaching any oracle")
        if frozen(root) or (root / "private/comparison.json").exists():
            raise ValueError("comparison/freeze already attached; no replacement")
        if any((root / "private/queue").glob("*/ready")):
            raise ValueError("discovery requests still queued")
        ledger = root / "private/query-ledger.json"
        if ledger.exists() and any(
            r["status"] == "open" for r in read(ledger)["requests"].values()
        ):
            raise ValueError("discovery request uncertain; cannot finalize")
        validate(freeze["policy"])
        paired = read(root / "config.json").get("comparison") or {}
        target_free = target_free_discovery(paired)
        selectors = {"agent", "controller_budget_fallback"} if target_free else {"agent"}
        if (paired.get("freeze_on_development_target") or target_free) and (
            freeze["disposition"]["status"] != "policy_frozen"
            or freeze["disposition"].get("selected_by") not in selectors
            or not freeze["disposition"].get("candidate_id")
            or target_free
            and freeze["disposition"].get("policy_sha256") != digest(freeze["policy"])
        ):
            raise ValueError("held-out testing requires a qualified agent nomination")
        oracles = {}
        if not paired:
            for key in ("oracle_full", "oracle_test"):
                oracles[key] = validate(payload[key])
        elif (
            paired.get("reference_policy_sha256")
            and freeze["disposition"]["status"] == "policy_frozen"
        ):
            if (
                "oracle_full" in payload
                or digest(payload.get("oracle_test")) != paired["reference_policy_sha256"]
            ):
                raise ValueError("fixed reference differs from its predeclared hash")
            oracles["oracle_test"] = validate(payload["oracle_test"])
        elif {"oracle_full", "oracle_test"} & payload.keys():
            raise ValueError("paired benchmark accepts only the frozen candidate")
        publish_freeze(
            root,
            {"freeze": freeze, "comparison": {"agent_freeze_sha256": digest(freeze), **oracles}},
        )
        return {"status": "frozen", "run_id": s["run_id"], "freeze_sha256": digest(freeze)}
    if operation == "report":
        if s["status"] != "completed_frozen_comparison":
            raise ValueError("no complete frozen comparison available")
        if read(root / "config.json").get("comparison"):
            return read_published(root / "private/final-report.json")
        from .report import analyze

        return analyze(root)
    if operation == "heartbeat":
        if s["status"] != "running":
            raise ValueError("heartbeat cannot revive a closed worker")
        write(root / "private/heartbeat.json", {"epoch": time.time(), "run_id": s["run_id"]})
        return {"status": "active"}
    if (
        not isinstance(identity, str)
        or len(identity) != 32
        or any(c not in "0123456789abcdef" for c in identity)
    ):
        raise ValueError("request identity required")
    directory = root / "private/queue" / identity
    if operation == "result":
        if (directory / "response.json").exists():
            return read(directory / "response.json")
        if s["status"] in ("completed_frozen_comparison", "stopped_action_failure"):
            try:
                return read_published(directory / "response.json")
            except FileNotFoundError:
                pass
        return {
            "status": "pending" if s["status"] == "running" else "worker_stopped",
            "request_id": identity,
            "payload_sha256": read(directory / "request.json")["payload_sha256"],
        }
    if operation != "submit" or s["status"] != "running" or s["wall_seconds_remaining"] <= 60:
        raise ValueError("worker is not admitting actions")
    if directory.exists():
        if read(directory / "request.json")["payload_sha256"] != digest(payload):
            raise ValueError("identity already belongs to a different action")
        return {"status": "already_registered"}
    if payload["kind"] != "final" and s["discovery_seconds_remaining"] <= 60:
        raise ValueError("discovery deadline; time reserved for final comparison")
    engine = Engine(root, None)
    _, worst = engine.validate_request(payload)
    engine.ledger.check_available(worst, payload["kind"] == "final")
    final_binding = {}
    if payload["kind"] == "final":
        if not frozen(root):
            raise ValueError("final request must match the frozen policy")
        manifest = final_inputs(root, payload["policies"][0])
        final_binding = {"final_manifest": manifest, "manifest_sha256": digest(manifest)}
    if payload["kind"] == "final" and (
        (root / "private/final-started.json").exists()
        or any(
            read(p).get("payload", {}).get("kind") == "final"
            for p in (root / "private/queue").glob("*/request.json")
        )
    ):
        raise ValueError("one final attempt only")
    if frozen(root) and payload["kind"] != "final":
        raise ValueError("final artifact frozen; no more discovery")
    write(
        directory / "request.json",
        {
            "run_id": s["run_id"],
            "request_id": identity,
            "payload": payload,
            "payload_sha256": digest(payload),
            **final_binding,
        },
    )
    (directory / "ready").touch()
    return {"status": "registered", "request_id": identity}


def serve(root, *, executor=None, clock=time.time, sleep=time.sleep):
    root = Path(root)
    require_authorization(root)
    verify_package(root)
    verify_initial(root)
    if executor is None:
        verify_runtime_assets(root)
    # Never adopt an earlier worker/cache, including a cache with edited run-id fields.
    for name in ("worker.json", "query-ledger.json", "cache", "requests", "builds"):
        if (root / "private" / name).exists():
            raise ValueError("fresh worker required; existing empirical state cannot be imported")
    lock = (root / "private/worker.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    config = read(root / "config.json")
    limits = Limits(**config["limits"])
    state = {"status": "running", "run_id": config["run_id"], "started_epoch": clock()}
    write(root / "private/worker.json", state)
    executor = executor or ContainerExecutor(root)
    last = clock()
    try:
        while clock() - state["started_epoch"] < limits.wall_seconds - 60:
            waiting = sorted((root / "private/queue").glob("*/ready"))
            if not waiting:
                heartbeat = root / "private/heartbeat.json"
                try:
                    current_heartbeat = read(heartbeat)
                except FileNotFoundError:
                    current_heartbeat = {}
                active = current_heartbeat.get("run_id") == state["run_id"] and (
                    clock() - current_heartbeat["epoch"] < 900
                )
                if clock() - last > 900 and not active:
                    state["status"] = "stopped_idle"
                    break
                sleep(2)
                continue
            directory = waiting[0].parent
            waiting[0].rename(directory / "claimed")
            request = read_published(directory / "request.json")
            payload, identity = request["payload"], request["request_id"]
            try:
                if request["run_id"] != state["run_id"] or request["payload_sha256"] != digest(
                    payload
                ):
                    raise ValueError("request binding changed")
                remaining = limits.wall_seconds - (clock() - state["started_epoch"]) - 60
                if payload["kind"] != "final":
                    remaining = min(
                        remaining, limits.discovery_seconds - (clock() - state["started_epoch"])
                    )
                if remaining <= 60:
                    raise ValueError("request no longer fits its time envelope")
                if payload["kind"] == "final":
                    manifest = request["final_manifest"]
                    if digest(manifest) != request["manifest_sha256"]:
                        raise ValueError("admitted final manifest changed")
                    result = executor(identity, payload, remaining, manifest)
                else:
                    result = executor(identity, payload, remaining)
                if not result.get("private_cleanup_verified"):
                    raise ValueError("native cleanup did not verify")
                write(directory / "response.json", result)
                if payload["kind"] == "final":
                    state["status"] = "completed_frozen_comparison"
                    break
            except BaseException as error:
                write(
                    directory / "response.json",
                    {
                        "status": "failed",
                        "run_id": state["run_id"],
                        "request_id": identity,
                        "payload_sha256": digest(payload),
                        "error": str(error),
                        "automatic_retry": False,
                    },
                )
                state["status"] = "stopped_action_failure"
                break
            last = clock()
    except BaseException as error:
        state.update(
            status="stopped_worker_error",
            error_type=type(error).__name__,
            error=str(error),
            native_or_api_retry=False,
        )
        raise
    finally:
        if state["status"] == "running":
            state["status"] = "stopped_deadline"
        write(root / "private/worker.json", state)
        lock.close()
    return state


def main():
    p = argparse.ArgumentParser()
    p.add_argument(
        "operation",
        choices=("serve", "status", "heartbeat", "submit", "result", "freeze", "report"),
    )
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--identity")
    a = p.parse_args()
    payload = None
    if a.operation in ("submit", "freeze"):
        raw = sys.stdin.buffer.read(40 * 1024**2 + 1)
        if len(raw) > 40 * 1024**2:
            raise ValueError("request exceeds wire bound")
        payload = json.loads(raw)
    try:
        if a.operation == "serve":
            verify_running_code(a.root)
        answer = (
            serve(a.root)
            if a.operation == "serve"
            else dispatch(a.root, a.operation, a.identity, payload)
        )
    except (ValueError, KeyError, TypeError) as error:
        if a.operation != "submit":
            raise
        directory = a.root / "private/queue" / str(a.identity)
        if (directory / "ready").exists() or (directory / "claimed").exists():
            raise
        answer = {
            "status": "rejected",
            "error": str(error),
            "request_id": a.identity,
            "run_id": read(a.root / "config.json")["run_id"],
            "payload_sha256": digest(payload),
        }
    print(json.dumps(answer))
    if a.operation == "serve" and answer["status"] == "stopped_action_failure":
        raise SystemExit(1)


if __name__ == "__main__":
    main()

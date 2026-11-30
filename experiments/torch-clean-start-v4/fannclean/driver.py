"""Container entrypoints. No provider, prior-run data, or scheduler client."""

import argparse
import shutil
from pathlib import Path

from .core import read_published
from .deploy import compile_request
from .engine import Engine
from .postgres import Postgres


def main():
    p = argparse.ArgumentParser()
    p.add_argument("operation", choices=("compile", "execute"))
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--directory", type=Path, required=True)
    p.add_argument("--identity")
    a = p.parse_args()
    action_input = read_published(a.directory / "payload.json")
    payload = action_input.get("payload", action_input)
    final_manifest = action_input.get("final_manifest")
    if a.operation == "compile":
        compile_request(a.root, a.directory, payload, final_manifest)
    else:

        def factory(bindings, request_dir):
            shutil.copyfile(a.directory / "module.json", request_dir / "module.json")
            return Postgres(a.root, bindings, request_dir)

        Engine(a.root, factory).process(a.identity, payload, final_manifest)


if __name__ == "__main__":
    main()

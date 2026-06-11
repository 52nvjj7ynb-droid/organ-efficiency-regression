#!/usr/bin/env python3
"""Check that ports.json is a valid connection-standard manifest for this organ.

The connection standard (orchestrator CONNECTORS.md) requires each organ to
declare its decide() wiring as ports.json:
    {"inputs":  [{"name","type","required"}],
     "outputs": [{"name","type"}]}

This check enforces four things so a drifting manifest goes RED in CI:

  1. ports.json parses and has the required shape.
  2. Every declared type exists in the type vocabulary (types.json). The
     canonical orchestrator types.json was unreachable when this organ shipped,
     so a JSON-primitive vocabulary is vendored locally — see types.json and the
     PR description for the reconciliation note.
  3. decide() READS every declared input name from `state` (static scan for
     state.get("<name>") / state["<name>"]).
  4. decide() WRITES EXACTLY the declared output names as the top-level keys of
     its `output` dict (runtime: run the organ on every sample + empty state and
     compare the produced key set to the declared set). This organ is single-op
     — decide() emits the same output shape on every input — so an exact-match
     check is correct (a multi-op organ would need union-coverage instead).
"""

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
_VALID_REQUIRED = (True, False)


def _fail(msg: str) -> None:
    print(f"::error::{msg}")
    sys.exit(1)


def _load_json(name: str) -> dict:
    p = HERE / name
    if not p.exists():
        _fail(f"{name} is missing")
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError as e:
        _fail(f"{name} is not valid JSON: {e}")
    return {}


def _load_vocabulary() -> set:
    types = _load_json("types.json")
    vocab = types.get("types")
    if not isinstance(vocab, dict) or not vocab:
        _fail("types.json has no non-empty 'types' object")
    return set(vocab.keys())


def _check_manifest_shape(ports: dict, vocab: set):
    if not isinstance(ports, dict):
        _fail("ports.json top-level is not an object")
    for section in ("inputs", "outputs"):
        if not isinstance(ports.get(section), list):
            _fail(f"ports.json.{section} is missing or not a list")

    input_names, output_names = [], []
    for spec in ports["inputs"]:
        if not isinstance(spec, dict):
            _fail("ports.json.inputs entry is not an object")
        for key in ("name", "type", "required"):
            if key not in spec:
                _fail(f"ports.json input {spec!r} missing {key!r}")
        if spec["type"] not in vocab:
            _fail(f"input '{spec['name']}' type '{spec['type']}' not in type "
                  f"vocabulary {sorted(vocab)}")
        if spec["required"] not in _VALID_REQUIRED:
            _fail(f"input '{spec['name']}' required must be true/false")
        input_names.append(spec["name"])

    for spec in ports["outputs"]:
        if not isinstance(spec, dict):
            _fail("ports.json.outputs entry is not an object")
        for key in ("name", "type"):
            if key not in spec:
                _fail(f"ports.json output {spec!r} missing {key!r}")
        if spec["type"] not in vocab:
            _fail(f"output '{spec['name']}' type '{spec['type']}' not in type "
                  f"vocabulary {sorted(vocab)}")
        output_names.append(spec["name"])

    if len(set(input_names)) != len(input_names):
        _fail("ports.json has duplicate input names")
    if len(set(output_names)) != len(output_names):
        _fail("ports.json has duplicate output names")
    return input_names, output_names


def _reads_state_keys() -> set:
    """Static scan of organ.py for state.get("<k>") / state["<k>"] / state.get('<k>')."""
    src = (HERE / "organ.py").read_text()
    keys = set()
    # state.get("k") and state.get('k')
    keys |= set(re.findall(r"""state\.get\(\s*['"]([^'"]+)['"]""", src))
    # state["k"] and state['k']
    keys |= set(re.findall(r"""state\[\s*['"]([^'"]+)['"]\s*\]""", src))
    return keys


def _check_reads(input_names):
    read_keys = _reads_state_keys()
    missing = [n for n in input_names if n not in read_keys]
    if missing:
        _fail(f"declared inputs not read from state by decide(): {missing} "
              f"(state keys actually read: {sorted(read_keys)})")


def _produced_output_keys(sample_input: str) -> set:
    env = os.environ.copy()
    env["ORGAN_INPUT"] = sample_input
    result = subprocess.run(
        [sys.executable, "organ.py"],
        env=env, capture_output=True, text=True, cwd=str(HERE),
    )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        _fail(f"organ.py emitted invalid JSON on {sample_input[:60]}...: {e}")
    out = data.get("output")
    if not isinstance(out, dict):
        _fail("organ.py output is not an object")
    return set(out.keys())


def _check_writes(output_names):
    declared = set(output_names)
    cases = ['{"state":{}}']  # empty state
    for s in sorted((HERE / "samples").glob("*.json")):
        cases.append(s.read_text())
    for case in cases:
        produced = _produced_output_keys(case)
        if produced != declared:
            extra = produced - declared
            missing = declared - produced
            _fail(
                "decide() output keys do not match ports.json outputs "
                f"(extra={sorted(extra)}, missing={sorted(missing)})"
            )


def main():
    vocab = _load_vocabulary()
    ports = _load_json("ports.json")
    input_names, output_names = _check_manifest_shape(ports, vocab)
    _check_reads(input_names)
    _check_writes(output_names)
    print(f"✓ ports.json OK: inputs={input_names}, outputs={output_names}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Tests for the efficiency-regression verdict organ.

These pin the faithful mapping from app/services/efficiency_regression.py's pure
verdict logic (`_RATIO`, `_classify`, the discontinuity suppression in
`compute_efficiency_deltas`, `regressions`, `REGRESSION_ROUTING`,
`_regression_directive`) onto decide()'s output, plus the ports.json
connection-standard manifest.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import organ
from organ import decide, run_organ

HERE = Path(__file__).parent


def _atoms(useful=0, completed=0, failed=0, terminal=None, tokens=0,
           cost_usd=0.0, days=7):
    a = {"useful": useful, "completed": completed, "failed": failed,
         "tokens": tokens, "cost_usd": cost_usd, "days": days}
    if terminal is not None:
        a["terminal"] = terminal
    return a


def _by_key(deltas):
    return {d["key"]: d for d in deltas}


# --------------------------------------------------------------------------- #
# ratio mapping (_RATIO)                                                       #
# --------------------------------------------------------------------------- #

def test_ratios_match_source_formulas():
    cur = _atoms(useful=8, completed=10, failed=2, tokens=8_000_000,
                 cost_usd=4.0, days=7)
    out = decide({"current_atoms": cur, "prior_atoms": cur}, {})["output"]
    d = _by_key(out["deltas"])
    assert d["burn_efficiency"]["current"] == 4.0 / 8        # cost/useful
    assert d["throughput_efficiency"]["current"] == 8 / 8.0  # useful/(tokens/1e6)
    assert d["useful_rate"]["current"] == 8 / 10             # useful/completed
    assert d["fail_rate"]["current"] == 2 / 12               # failed/terminal
    assert d["momentum_velocity"]["current"] == 8 / 7        # useful/days


def test_zero_denominator_yields_none_ratio():
    cur = _atoms(useful=0, completed=0, failed=0, tokens=0, cost_usd=0.0, days=7)
    out = decide({"current_atoms": cur, "prior_atoms": cur}, {})["output"]
    d = _by_key(out["deltas"])
    assert d["burn_efficiency"]["current"] is None
    assert d["throughput_efficiency"]["current"] is None
    assert d["useful_rate"]["current"] is None
    assert d["fail_rate"]["current"] is None


def test_terminal_defaults_to_completed_plus_failed():
    cur = _atoms(useful=4, completed=8, failed=2)  # no explicit terminal
    out = decide({"current_atoms": cur, "prior_atoms": cur}, {})["output"]
    d = _by_key(out["deltas"])
    assert d["fail_rate"]["current"] == 2 / 10  # terminal = 8 + 2


# --------------------------------------------------------------------------- #
# _classify — regression / improvement / threshold                            #
# --------------------------------------------------------------------------- #

def test_burn_efficiency_regression_routes_to_jordan():
    cur = _atoms(useful=6, cost_usd=6.0)   # 1.0 $/useful
    prior = _atoms(useful=6, cost_usd=3.0)  # 0.5 $/useful (cost up = worse)
    out = decide({"current_atoms": cur, "prior_atoms": prior}, {})["output"]
    burn = _by_key(out["deltas"])["burn_efficiency"]
    assert burn["is_regression"] is True
    assert burn["is_improvement"] is False
    assert burn["route_to"] == "Jordan"
    assert any(r["key"] == "burn_efficiency" for r in out["regressions"])


def test_useful_rate_improvement_not_routed():
    cur = _atoms(useful=9, completed=10)    # 0.9
    prior = _atoms(useful=5, completed=10)  # 0.5 (rate up = better)
    out = decide({"current_atoms": cur, "prior_atoms": prior}, {})["output"]
    ur = _by_key(out["deltas"])["useful_rate"]
    assert ur["is_improvement"] is True
    assert ur["is_regression"] is False
    assert ur["route_to"] is None
    assert any(i["key"] == "useful_rate" for i in out["improvements"])


def test_move_below_threshold_is_neither():
    # useful_rate threshold is 0.15; a 10% move must NOT flag.
    cur = _atoms(useful=55, completed=100)   # 0.55
    prior = _atoms(useful=50, completed=100)  # 0.50 -> rel 0.10 < 0.15
    out = decide({"current_atoms": cur, "prior_atoms": prior}, {})["output"]
    ur = _by_key(out["deltas"])["useful_rate"]
    assert ur["is_regression"] is False
    assert ur["is_improvement"] is False


def test_direction_sign_lower_better_metric():
    # fail_rate is lower-better (-1): fail_rate UP is a regression.
    cur = _atoms(completed=10, failed=4, terminal=14)    # 4/14 = 0.286
    prior = _atoms(completed=10, failed=1, terminal=11)  # 1/11 = 0.091
    out = decide({"current_atoms": cur, "prior_atoms": prior}, {})["output"]
    fr = _by_key(out["deltas"])["fail_rate"]
    assert fr["is_regression"] is True
    assert fr["route_to"] == "Matt"


def test_prior_zero_blocks_comparison():
    cur = _atoms(useful=5, cost_usd=5.0)
    prior = _atoms(useful=0, cost_usd=0.0)  # burn ratio None
    out = decide({"current_atoms": cur, "prior_atoms": prior}, {})["output"]
    burn = _by_key(out["deltas"])["burn_efficiency"]
    assert burn["is_regression"] is False
    assert burn["abs_delta"] is None


# --------------------------------------------------------------------------- #
# discontinuity suppression (TOKEN_DENOMINATED_METRICS)                        #
# --------------------------------------------------------------------------- #

def test_discontinuity_suppresses_throughput_regression():
    cur = _atoms(useful=8, tokens=16_000_000)   # throughput 0.5
    prior = _atoms(useful=8, tokens=8_000_000)  # throughput 1.0 -> would regress
    state = {"current_atoms": cur, "prior_atoms": prior,
             "span_start": "2026-05-28", "span_end": "2026-06-11"}  # spans 05-29
    out = decide(state, {})["output"]
    tp = _by_key(out["deltas"])["throughput_efficiency"]
    assert tp["is_incomparable"] is True
    assert tp["is_regression"] is False
    assert tp["route_to"] is None
    assert tp["incomparable_reason"] is not None
    assert not any(r["key"] == "throughput_efficiency" for r in out["regressions"])


def test_no_discontinuity_when_span_excludes_date():
    cur = _atoms(useful=8, tokens=16_000_000)
    prior = _atoms(useful=8, tokens=8_000_000)
    state = {"current_atoms": cur, "prior_atoms": prior,
             "span_start": "2026-06-01", "span_end": "2026-06-11"}  # excludes 05-29
    out = decide(state, {})["output"]
    tp = _by_key(out["deltas"])["throughput_efficiency"]
    assert tp["is_incomparable"] is False
    assert tp["is_regression"] is True  # 50% drop, no suppression


def test_only_token_denominated_metric_suppressed():
    # burn_efficiency is NOT token-denominated -> never suppressed even in span.
    cur = _atoms(useful=6, cost_usd=6.0, tokens=16_000_000)
    prior = _atoms(useful=6, cost_usd=3.0, tokens=8_000_000)
    state = {"current_atoms": cur, "prior_atoms": prior,
             "span_start": "2026-05-28", "span_end": "2026-06-11"}
    out = decide(state, {})["output"]
    d = _by_key(out["deltas"])
    assert d["burn_efficiency"]["is_regression"] is True
    assert d["burn_efficiency"]["is_incomparable"] is False
    assert d["throughput_efficiency"]["is_incomparable"] is True


def test_context_override_discontinuity_table():
    cur = _atoms(useful=8, tokens=16_000_000)
    prior = _atoms(useful=8, tokens=8_000_000)
    state = {"current_atoms": cur, "prior_atoms": prior,
             "span_start": "2026-01-01", "span_end": "2026-01-10"}
    ctx = {"accounting_discontinuities": {"2026-01-05": "custom change"}}
    out = decide(state, ctx)["output"]
    tp = _by_key(out["deltas"])["throughput_efficiency"]
    assert tp["is_incomparable"] is True
    assert tp["incomparable_reason"] == "custom change"


# --------------------------------------------------------------------------- #
# routed directives                                                           #
# --------------------------------------------------------------------------- #

def test_routed_carries_directive_text_per_regression():
    cur = _atoms(useful=6, cost_usd=6.0)
    prior = _atoms(useful=6, cost_usd=3.0)
    out = decide({"current_atoms": cur, "prior_atoms": prior}, {})["output"]
    assert len(out["routed"]) == out["regression_count"] >= 1
    r = out["routed"][0]
    assert r["metric_key"] == "burn_efficiency"
    assert r["route_to"] == "Jordan"
    assert "EFFICIENCY REGRESSION DETECTED" in r["directive"]


# --------------------------------------------------------------------------- #
# fail-safe                                                                    #
# --------------------------------------------------------------------------- #

def test_missing_atoms_fails_safe_no_regressions():
    out = decide({}, {})
    assert out["output"]["regressions"] == []
    assert out["output"]["regression_count"] == 0
    assert out["self_metric"]["confidence"] == 0.0


def test_non_dict_state_fails_safe():
    out = run_organ({"state": "bogus", "context": None})
    assert out["output"]["regression_count"] == 0


def test_output_always_has_all_five_keys():
    for st in ({}, {"current_atoms": _atoms(useful=1, cost_usd=1.0),
                    "prior_atoms": _atoms(useful=1, cost_usd=1.0)}):
        out = decide(st, {})["output"]
        assert set(out.keys()) == {
            "deltas", "regressions", "improvements", "regression_count", "routed"
        }


# --------------------------------------------------------------------------- #
# CLI contract                                                                #
# --------------------------------------------------------------------------- #

def _run_cli(payload: str):
    env = os.environ.copy()
    env["ORGAN_INPUT"] = payload
    r = subprocess.run([sys.executable, "organ.py"], env=env,
                       capture_output=True, text=True, cwd=str(HERE))
    return r


def test_cli_emits_contract_shape():
    r = _run_cli('{"state":{}}')
    assert r.returncode == 0
    data = json.loads(r.stdout)
    for k in ("output", "rationale", "self_metric"):
        assert k in data
    assert 0.0 <= data["self_metric"]["confidence"] <= 1.0


def test_cli_invalid_json_failsafe_exit_1():
    r = _run_cli("not json{")
    assert r.returncode == 1
    data = json.loads(r.stdout)
    assert data["self_metric"]["confidence"] == 0.0


# --------------------------------------------------------------------------- #
# ports.json connection standard                                              #
# --------------------------------------------------------------------------- #

def test_ports_json_parses_and_shapes():
    ports = json.loads((HERE / "ports.json").read_text())
    assert isinstance(ports["inputs"], list)
    assert isinstance(ports["outputs"], list)
    for spec in ports["inputs"]:
        assert {"name", "type", "required"} <= set(spec)
        assert isinstance(spec["required"], bool)
    for spec in ports["outputs"]:
        assert {"name", "type"} <= set(spec)


def test_ports_types_in_vocabulary():
    vocab = set(json.loads((HERE / "types.json").read_text())["types"].keys())
    ports = json.loads((HERE / "ports.json").read_text())
    for spec in ports["inputs"] + ports["outputs"]:
        assert spec["type"] in vocab, f"{spec['name']} type {spec['type']} not in vocab"


def test_ports_inputs_are_read_and_outputs_written():
    ports = json.loads((HERE / "ports.json").read_text())
    src = (HERE / "organ.py").read_text()
    for spec in ports["inputs"]:
        assert f'"{spec["name"]}"' in src, f"input {spec['name']} not read in organ.py"
    declared_out = {s["name"] for s in ports["outputs"]}
    produced = set(decide(
        {"current_atoms": _atoms(useful=1, cost_usd=1.0),
         "prior_atoms": _atoms(useful=1, cost_usd=1.0)}, {})["output"].keys())
    assert produced == declared_out


def test_check_ports_script_passes():
    r = subprocess.run([sys.executable, "check_ports.py"],
                       capture_output=True, text=True, cwd=str(HERE))
    assert r.returncode == 0, f"check_ports.py failed: {r.stdout}\n{r.stderr}"

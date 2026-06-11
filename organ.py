#!/usr/bin/env python3
"""
Efficiency-Regression Organ — extracted pure verdict logic from discovery-engine.

A pure, stdlib-only decider that reads {state, context} JSON on stdin (or via the
ORGAN_INPUT env var) and writes {output, rationale, self_metric} on stdout.

It does NOT touch the database. The original `app/services/efficiency_regression.py`
mixed two things:
  1. side-effecting SQLAlchemy aggregation (`_collect_window` querying
     LocalCronWorkItem + ApiCall and bucketing per-day/per-hour), plus the
     PendingWidgetAction / work-item enqueue side-effects
     (`maybe_alert_efficiency_regression`, `maybe_route_regressions`), and
  2. pure VERDICT policy — turning two windows of MEASURED ATOMS (item counts,
     token sums, cost sums) into per-metric improvement/regression deltas.

This organ extracts only (2): given the measured atoms for the current and the
prior equal-length window (the spine collected them — atoms in, verdict out), it
decides, for each of the five efficiency metrics:
  - the pinned ratio (current and prior),
  - whether the move is a REGRESSION (against the metric's direction by at least
    its threshold), an IMPROVEMENT, or neither,
  - which persona a regression routes a diagnostic to, and the directive text,
  - whether a token-accounting discontinuity within the comparison span makes a
    token-denominated metric INCOMPARABLE (suppressed from routing).

Faithful mapping from efficiency_regression.py:
  - `_RATIO[key](atoms)`                  -> per-metric pinned ratio
  - `_classify(spec, current, prior)`     -> output.deltas[*] verdict
  - the discontinuity suppression in
    `compute_efficiency_deltas`           -> output.deltas[*].is_incomparable
  - `regressions(deltas)`                 -> output.regressions
  - `REGRESSION_ROUTING[key]`             -> output.deltas[*].route_to
  - `_regression_directive(delta)`        -> output.routed[*].directive

The METRIC_SPECS, REGRESSION_ROUTING, ACCOUNTING_DISCONTINUITIES and
TOKEN_DENOMINATED_METRICS are pinned policy CONSTANTS in the source (not IO), so
they live here as defaults. A caller can override the discontinuity table via
`context.accounting_discontinuities` exactly as the source self-heals by editing
that dict — a new accounting change automatically suppresses phantom routing.

Contract:
  INPUT:  {
    "state": {
      "current_atoms": {            # measured atoms for the current window
        "useful": 9, "completed": 12, "failed": 3,
        "terminal": 15,             # optional; defaults to completed+failed
        "tokens": 8000000, "cost_usd": 4.50, "days": 7
      },
      "prior_atoms": { ... },       # measured atoms for the prior equal window
      "span_start": "2026-05-28",   # optional ISO date — prior window start
      "span_end":   "2026-06-11"    # optional ISO date — current window end
    },
    "context": {
      "accounting_discontinuities": {"2026-05-29": "reason ..."}  # optional
    }
  }

  OUTPUT: {
    "output": {
      "deltas":          [ {metric verdict}, ... ],   # one per metric
      "regressions":     [ {metric verdict}, ... ],   # subset is_regression
      "improvements":    [ {metric verdict}, ... ],   # subset is_improvement
      "regression_count": 1,
      "routed":          [ {metric_key, route_to, directive}, ... ]
    },
    "rationale": "<why>",
    "self_metric": {"confidence": 0.0, ...}
  }

The organ is pure: all inputs arrive via JSON, it makes no DB/network calls, it
is deterministic, and it fails safe to NO regressions / NO routing on malformed
or empty state (never a confident false regression).
"""

import datetime as _dt
import json
import os
import sys
from typing import Any, Dict, List, Optional


# --- Pinned policy constants (copied verbatim from the source) ---------------
# Period length for the prior-equal-period baseline (the comparison's window).
WINDOW_DAYS = 7


class _Spec:
    """Mirror of the source MetricSpec dataclass (key/label/direction/threshold/unit)."""

    __slots__ = ("key", "label", "direction", "threshold", "unit", "fmt")

    def __init__(self, key, label, direction, threshold, unit, fmt="{:.2f}"):
        self.key = key
        self.label = label
        self.direction = direction      # +1 higher-better, -1 lower-better
        self.threshold = threshold      # min abs relative delta to flag
        self.unit = unit
        self.fmt = fmt


# The five metrics — thresholds are relative fractions (0.20 = a 20% adverse move).
METRIC_SPECS = (
    _Spec("burn_efficiency", "Burn efficiency", -1, 0.20, "$/useful", "${:.2f}"),
    _Spec("throughput_efficiency", "Throughput efficiency", +1, 0.20, "items/Mtok"),
    _Spec("useful_rate", "Useful rate", +1, 0.15, "useful/done", "{:.0%}"),
    _Spec("fail_rate", "Fail rate", -1, 0.15, "failed/terminal", "{:.0%}"),
    _Spec("momentum_velocity", "Momentum", +1, 0.20, "useful/day"),
)
_SPEC_BY_KEY = {s.key: s for s in METRIC_SPECS}

# metric_key -> persona display_name to route a diagnostic to on regression.
REGRESSION_ROUTING = {
    "burn_efficiency": "Jordan",      # $/useful — Finance owns cost regressions
    "throughput_efficiency": "Dev",   # items/Mtok — infra/fleet owns throughput
    "useful_rate": "Matt",            # quality of output — CTO
    "fail_rate": "Matt",              # failures — CTO
    "momentum_velocity": "Dev",       # raw velocity — fleet pacing
}

# Known token-accounting methodology discontinuities (ISO date -> reason). When
# any of these dates falls within the full comparison span [span_start, span_end),
# token-denominated metrics are marked incomparable and suppressed from routing.
ACCOUNTING_DISCONTINUITIES: Dict[str, str] = {
    "2026-05-29": (
        "PR #656 — cache_read+cache_creation folded into total_tokens "
        "(~20x step-change in denominator; prior window predates the fix)"
    ),
}

# Metrics whose denominator is ApiCall.total_tokens — a methodology change to
# how total_tokens is computed invalidates cross-boundary comparisons for these.
TOKEN_DENOMINATED_METRICS = frozenset({"throughput_efficiency"})


# --- Pure ratio map (mirror of the source's _RATIO; None on zero denominator) -
def _ratio(key: str, a: Dict[str, Any]) -> Optional[float]:
    useful = _num(a.get("useful"))
    completed = _num(a.get("completed"))
    failed = _num(a.get("failed"))
    terminal = a.get("terminal")
    terminal = _num(terminal) if terminal is not None else (completed + failed)
    tokens = _num(a.get("tokens"))
    cost = _num(a.get("cost_usd"))
    days = _num(a.get("days"))
    if key == "burn_efficiency":
        return (cost / useful) if useful else None
    if key == "throughput_efficiency":
        return (useful / (tokens / 1_000_000)) if tokens else None
    if key == "useful_rate":
        return (useful / completed) if completed else None
    if key == "fail_rate":
        return (failed / terminal) if terminal else None
    if key == "momentum_velocity":
        return (useful / days) if days else None
    return None


def _num(v: Any) -> float:
    """Coerce a measured atom field to float; bool/None/non-numeric -> 0.0."""
    if isinstance(v, bool) or v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _fmt_val(spec: _Spec, v: Optional[float]) -> str:
    if v is None:
        return "—"
    try:
        return spec.fmt.format(v)
    except (ValueError, KeyError):
        return f"{v:.2f}"


def _classify(spec: _Spec, current: Optional[float],
              prior: Optional[float]) -> Dict[str, Any]:
    """The whole verdict — a comparison over two measured ratios. Mirrors the
    source `_classify`."""
    abs_delta = rel_delta = None
    is_reg = is_imp = False
    if current is not None and prior is not None and prior != 0:
        abs_delta = current - prior
        rel_delta = abs_delta / abs(prior)
        moved = abs_delta * spec.direction   # same sign as improve-direction
        if moved < 0 and abs(rel_delta) >= spec.threshold:
            is_reg = True
        elif moved > 0 and abs(rel_delta) >= spec.threshold:
            is_imp = True
    return {
        "key": spec.key,
        "label": spec.label,
        "unit": spec.unit,
        "current": current,
        "prior": prior,
        "abs_delta": abs_delta,
        "rel_delta": rel_delta,
        "direction": spec.direction,
        "is_regression": is_reg,
        "is_improvement": is_imp,
        "route_to": REGRESSION_ROUTING.get(spec.key) if is_reg else None,
        "is_incomparable": False,
        "incomparable_reason": None,
    }


def _discontinuity_in_span(span_start: Optional[str], span_end: Optional[str],
                           table: Dict[str, str]) -> Optional[str]:
    """Reason for the first discontinuity date within [span_start, span_end),
    or None. Mirrors the source `_discontinuity_in_span`. Missing/invalid span
    dates -> no discontinuity (the source only suppresses when it KNOWS the
    boundary was crossed)."""
    start = _parse_date(span_start)
    end = _parse_date(span_end)
    if start is None or end is None:
        return None
    for date_str, reason in table.items():
        disc = _parse_date(date_str)
        if disc is not None and start <= disc < end:
            return reason
    return None


def _parse_date(s: Any) -> Optional[_dt.date]:
    if not isinstance(s, str):
        return None
    try:
        # Accept a bare ISO date or a full ISO datetime; compare on the date.
        return _dt.date.fromisoformat(s[:10])
    except ValueError:
        return None


def _regression_directive(d: Dict[str, Any]) -> str:
    """The diagnostic directive text for a regressed metric. Mirrors the source
    `_regression_directive`."""
    spec = _SPEC_BY_KEY[d["key"]]
    abs_delta = d.get("abs_delta") or 0
    rel_delta = d.get("rel_delta")
    arrow = "↑" if abs_delta > 0 else "↓"
    pct = f"{abs(rel_delta):.0%}" if rel_delta is not None else "?"
    return (
        f"EFFICIENCY REGRESSION DETECTED — {d['label']} ({d['unit']}). "
        f"It moved {arrow} {pct} vs the prior 7-day period "
        f"(current {_fmt_val(spec, d.get('current'))}, "
        f"prior {_fmt_val(spec, d.get('prior'))}), which is the WRONG "
        f"direction for this metric. Investigate the root cause over the last "
        f"7 days: which personas, machines, or task types drove the change? "
        f"Read the actual data (ApiCall rows, LocalCronWorkItem completions/"
        f"failures) before concluding — a symptom is not a root cause. "
        f"If you find a defect, do NOT fix it yourself; include it in your "
        f"/complete result as a spawn_task targeting persona_name 'Matt' (CTO) "
        f"with a clear description."
    )


def decide(state: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    """Classify the current vs prior window into per-metric verdicts.

    Pure: no DB, no network. Deterministic. Fails safe to NO regressions when
    the atoms are missing.
    """
    if not isinstance(state, dict):
        state = {}
    if not isinstance(context, dict):
        context = {}

    current_atoms = state.get("current_atoms")
    prior_atoms = state.get("prior_atoms")
    if not isinstance(current_atoms, dict):
        current_atoms = {}
    if not isinstance(prior_atoms, dict):
        prior_atoms = {}

    span_start = state.get("span_start")
    span_end = state.get("span_end")

    table = context.get("accounting_discontinuities")
    if not isinstance(table, dict):
        table = ACCOUNTING_DISCONTINUITIES
    disc_reason = _discontinuity_in_span(span_start, span_end, table)

    deltas: List[Dict[str, Any]] = []
    for spec in METRIC_SPECS:
        delta = _classify(
            spec,
            _ratio(spec.key, current_atoms),
            _ratio(spec.key, prior_atoms),
        )
        if disc_reason and spec.key in TOKEN_DENOMINATED_METRICS:
            delta["is_regression"] = False
            delta["is_improvement"] = False
            delta["route_to"] = None
            delta["is_incomparable"] = True
            delta["incomparable_reason"] = disc_reason
        deltas.append(delta)

    regressions = [d for d in deltas if d["is_regression"]]
    improvements = [d for d in deltas if d["is_improvement"]]
    routed = [
        {
            "metric_key": d["key"],
            "route_to": d["route_to"],
            "directive": _regression_directive(d),
        }
        for d in regressions
    ]

    output = {
        "deltas": deltas,
        "regressions": regressions,
        "improvements": improvements,
        "regression_count": len(regressions),
        "routed": routed,
    }

    rationale = _build_rationale(
        has_atoms=bool(current_atoms) and bool(prior_atoms),
        regressions=regressions,
        improvements=improvements,
        disc_reason=disc_reason,
    )
    confidence = _confidence(
        has_atoms=bool(current_atoms) and bool(prior_atoms),
        regressions=regressions,
        improvements=improvements,
    )

    return {
        "output": output,
        "rationale": rationale,
        "self_metric": {
            "confidence": confidence,
            "regression_count": len(regressions),
            "improvement_count": len(improvements),
            "incomparable_suppressed": bool(disc_reason),
        },
    }


def _build_rationale(**kw: Any) -> str:
    if not kw.get("has_atoms"):
        return ("Missing current_atoms and/or prior_atoms — no comparison "
                "possible, classified NO regressions (fail-safe).")
    parts: List[str] = []
    regs = kw.get("regressions") or []
    imps = kw.get("improvements") or []
    if regs:
        names = ", ".join(f"{d['label']}→{d['route_to']}" for d in regs)
        parts.append(f"{len(regs)} regression(s): {names}")
    else:
        parts.append("no regressions")
    if imps:
        parts.append(f"{len(imps)} improvement(s): "
                     + ", ".join(d["label"] for d in imps))
    if kw.get("disc_reason"):
        parts.append("token-denominated metric suppressed as incomparable "
                     f"({kw['disc_reason'].split('—')[0].strip()})")
    return "; ".join(parts) + "."


def _confidence(**kw: Any) -> float:
    """Atoms in, verdict out — each verdict is a ==/</> over measured numbers,
    so a present comparison is high-confidence; a missing one is 0.0."""
    if not kw.get("has_atoms"):
        return 0.0
    return 0.95


def run_organ(input_data: Dict[str, Any]) -> Dict[str, Any]:
    """Top-level entry: parse {state, context}, never raise (fail-safe)."""
    try:
        if not isinstance(input_data, dict):
            input_data = {}
        state = input_data.get("state", {})
        context = input_data.get("context", {})
        return decide(state, context)
    except Exception as exc:  # fail-safe: no regressions, no routing
        return _failsafe_payload(
            f"Error during decision, failing safe to no regressions: {exc}"
        )


def _failsafe_payload(rationale: str) -> Dict[str, Any]:
    return {
        "output": {
            "deltas": [],
            "regressions": [],
            "improvements": [],
            "regression_count": 0,
            "routed": [],
        },
        "rationale": rationale,
        "self_metric": {"confidence": 0.0},
    }


def main() -> None:
    """CLI entry: read JSON from ORGAN_INPUT (value or file path) or stdin."""
    try:
        input_str = os.environ.get("ORGAN_INPUT")
        if input_str:
            if os.path.isfile(input_str):
                with open(input_str, "r") as f:
                    input_str = f.read()
        else:
            input_str = sys.stdin.read()

        input_data = json.loads(input_str) if input_str.strip() else {}
        result = run_organ(input_data)
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
    except json.JSONDecodeError as exc:
        json.dump(
            _failsafe_payload(f"Invalid JSON input: {exc}"),
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
        sys.exit(1)


if __name__ == "__main__":
    main()

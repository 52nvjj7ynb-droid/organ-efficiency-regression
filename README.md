# organ-efficiency-regression

A pure, stdlib-only **decision organ** extracted from discovery-engine's
`app/services/efficiency_regression.py`.

It turns two windows of **measured atoms** (item counts, token sums, cost sums)
into per-metric **improvement / regression verdicts** for the platform's
momentum page. The original service mixed side-effecting SQLAlchemy aggregation
(`_collect_window` querying `LocalCronWorkItem` + `ApiCall`, plus the
`PendingWidgetAction` / work-item enqueue side-effects) with the pure verdict
policy that decides *"are we improving or regressing?"*. This organ extracts
**only** that pure policy — atoms in, verdict out.

## The five metrics

| key | direction | threshold | ratio | routes to |
|-----|-----------|-----------|-------|-----------|
| `burn_efficiency` | lower-better | 0.20 | `cost_usd / useful` | Jordan |
| `throughput_efficiency` | higher-better | 0.20 | `useful / (tokens / 1e6)` | Dev |
| `useful_rate` | higher-better | 0.15 | `useful / completed` | Matt |
| `fail_rate` | lower-better | 0.15 | `failed / terminal` | Matt |
| `momentum_velocity` | higher-better | 0.20 | `useful / days` | Dev |

A metric is a **regression** when its ratio moved *against* its direction by at
least its threshold (relative), an **improvement** when it moved *with* its
direction by at least its threshold, and neither otherwise. A zero denominator
yields an undefined ratio (`null`), which never flags.

`throughput_efficiency` is **token-denominated**: when a known token-accounting
discontinuity (e.g. PR #656's cache-token fold on `2026-05-29`) falls within the
comparison span `[span_start, span_end)`, its verdict is marked
`is_incomparable` and suppressed from routing — the current and prior windows
measured `total_tokens` on different bases, so the delta would be a counting
artefact.

## Contract

`decide(state, context) -> {output, rationale, self_metric}`

The organ reads `{state, context}` JSON on stdin (or via the `ORGAN_INPUT` env
var — a literal JSON value or a path to a `.json` file) and writes
`{output, rationale, self_metric}` JSON on stdout.

### Input

```json
{
  "state": {
    "current_atoms": {
      "useful": 8, "completed": 10, "failed": 1, "terminal": 11,
      "tokens": 8000000, "cost_usd": 4.0, "days": 7
    },
    "prior_atoms": { "...same shape, prior equal window..." },
    "span_start": "2026-05-28",
    "span_end": "2026-06-11"
  },
  "context": {
    "accounting_discontinuities": {"2026-05-29": "reason ..."}
  }
}
```

- `current_atoms` / `prior_atoms` (**required**) — the measured atoms the spine
  collected for the current window `[now-7d, now]` and the prior equal window
  `[now-14d, now-7d]`. `terminal` defaults to `completed + failed` when omitted.
- `span_start` / `span_end` (optional) — ISO dates bounding the full comparison
  span; used only to look up accounting discontinuities. Omit them and no
  discontinuity suppression is applied.
- `context.accounting_discontinuities` (optional) — overrides the pinned
  date→reason table (the source self-heals by editing this map).

### Output

```json
{
  "output": {
    "deltas": [ { "key": "...", "current": 1.0, "prior": 0.5,
                  "rel_delta": 1.0, "is_regression": true,
                  "route_to": "Jordan", "is_incomparable": false } ],
    "regressions": [ "...subset where is_regression..." ],
    "improvements": [ "...subset where is_improvement..." ],
    "regression_count": 1,
    "routed": [ { "metric_key": "burn_efficiency", "route_to": "Jordan",
                  "directive": "EFFICIENCY REGRESSION DETECTED — ..." } ]
  },
  "rationale": "1 regression(s): Burn efficiency→Jordan; ...",
  "self_metric": { "confidence": 0.95, "regression_count": 1 }
}
```

`routed[*].directive` is the verbatim diagnostic text the spine enqueues to the
mapped persona (the enqueue itself — a side effect — stays in the spine).

## Purity & fail-safe

The organ makes **no DB or network calls**, is deterministic, and fails safe to
**no regressions / no routing** (`confidence: 0.0`) on missing or malformed
atoms — it never emits a confident false regression.

## Connection standard (`ports.json`)

This organ ships the connection-standard manifest `ports.json`:

```json
{
  "inputs": [
    {"name": "current_atoms", "type": "object", "required": true},
    {"name": "prior_atoms", "type": "object", "required": true},
    {"name": "span_start", "type": "string", "required": false},
    {"name": "span_end", "type": "string", "required": false}
  ],
  "outputs": [
    {"name": "deltas", "type": "array"},
    {"name": "regressions", "type": "array"},
    {"name": "improvements", "type": "array"},
    {"name": "regression_count", "type": "integer"},
    {"name": "routed", "type": "array"}
  ]
}
```

`check_ports.py` (wired into CI) asserts that `ports.json` parses, every declared
type exists in the type vocabulary (`types.json`), `decide()` **reads** every
declared input name from `state`, and `decide()` **writes exactly** the declared
output names as the top-level keys of its `output` dict.

> **Vendored `types.json` — reconcile upstream.** The canonical orchestrator
> vocabulary (`orchestrator/feat/drift-gate/types.json`) was unreachable
> (HTTP 404) when this organ shipped, so the ports above are mapped to a
> JSON-primitive vocabulary vendored locally in `types.json`. The type *names*
> (`object`, `array`, `string`, `integer`) should be reconciled against the
> canonical vocabulary once the orchestrator repo is readable; if the canonical
> spec names these differently, only `types.json` + the `type` fields here
> change — the wiring is unaffected.

## Run it

```bash
echo '{"state":{"current_atoms":{"useful":6,"cost_usd":6.0,"days":7},"prior_atoms":{"useful":6,"cost_usd":3.0,"days":7}}}' | python3 organ.py

python3 check_contract.py    # contract shape on every sample
python3 check_ports.py       # ports.json connection standard
python3 -m pytest -q         # unit tests
```

## Provenance

Pure verdict logic faithfully extracted from
`app/services/efficiency_regression.py` (`_RATIO`, `_classify`, the discontinuity
suppression in `compute_efficiency_deltas`, `regressions`, `REGRESSION_ROUTING`,
`_regression_directive`). The DB collection (`_collect_window`) and the alert /
routing side-effects (`maybe_alert_efficiency_regression`,
`maybe_route_regressions`) remain in the spine.

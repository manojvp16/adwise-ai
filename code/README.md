# AdWise AI

AdWise produces a campaign plan for each request in the release pack. It runs locally on Python 3.12 with SQLite support and requires no third-party packages, credentials, or model endpoint. Keep the supplied release inputs in `dataset/`.

From the repository root:

```sh
python code/main.py
python code/evaluation/main.py
python -m unittest discover -s code -v
```

The first command writes `output.csv`, the scored JSONL trace, and the full-run usage report. The evaluator independently queries the release SQLite files and writes one verdict per case. It checks trace parity, source visibility, delivery joins, metric arithmetic, arm membership, and budget constraints. The ZIP stores the contents of `code/` at its root. If you extract it into its own directory, run `python main.py --dataset /path/to/dataset` from that directory, followed by `python evaluation/main.py --dataset /path/to/dataset`.

Run the worked examples separately:

```sh
python code/main.py --requests dataset/sample_marketing_requests.csv --output sample_predictions.csv --trace sample_trace.jsonl --usage sample_usage.md
python code/evaluation/main.py --sample-output sample_predictions.csv
```

The planner reads the brief, selects campaign deliveries by exact case scope, and resolves publication snapshots for each delivery ID and event. It checks scope, variant, shared, and capacity limits at the cutoff. For divisible spending it ranks eligible rows by marginal value under a linear extrapolation from observed efficiency. Explicit indivisible bookings use the signed price and whole-count projections. Future experiment media is assessed against the remaining rollout budget.

Comparison summaries use the registered arms and delivery IDs. They preserve pending outcomes and report counts with their denominators. The planner reports unresolved assignment dependence when subject duplication is possible and tracks audience language separately from copy language and CTA. Creative clearance uses manually inspected observations attached to asset SHA-256 values and exact served windows. The release observations cover indexed images and visual scenes. The planner falls back to an unresolved clearance when required evidence is unavailable. Playback or CTA counts alone establish engagement, and the evaluator checks settled outcomes for rollout.

The run is deterministic and uses zero runtime model calls and tokens. Rule coverage is specific to the supplied release question formats. The evaluator does not establish that every narrative inference is complete, confirm causal effects from confounded tests, or predict an official HackerRank score. See the [local audit](evaluation/audit_summary.md), [worked-plan comparison](evaluation/sample_audit.md), and [full evaluation](evaluation/evaluation.md).

"""Independent release-data checks and worked-plan comparison."""
import argparse
import csv
import json
import math
import operator
import re
import sqlite3
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

HEADER = ("case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale")
OPS = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt}


def load(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        return tuple(reader.fieldnames or ()), list(reader)


def unpack(row):
    def reject(value):
        raise ValueError(f"Invalid JSON number {value}")
    result = {}
    for name in HEADER:
        if name.endswith("_json"):
            value = json.loads(row[name], parse_constant=reject)
            if not isinstance(value, list) or any(not isinstance(x, dict) for x in value):
                raise ValueError(f"{name} must be an array of objects")
        else:
            value = row[name]
        result[name] = value
    return result


def key(item):
    return item["ad_variant_id"], item["scope"]["scope_id"]


def near(found, expected):
    if found is None or expected is None:
        return found is expected
    return math.isclose(float(found), float(expected), abs_tol=1e-7, rel_tol=1e-8)


class Source:
    def __init__(self, dataset):
        self.data = sqlite3.connect(":memory:", uri=True)
        self.data.row_factory = sqlite3.Row
        files = ("ads", "case_scopes", "delivery_report", "outcome_reports",
                 "secondary_reports", "ad_limits", "ab_tests", "video_segment_metrics")
        for name in files:
            uri = (dataset / f"{name}.sqlite").resolve().as_uri() + "?mode=ro"
            self.data.execute(f"ATTACH DATABASE ? AS {name}", (uri,))
        self.refs = {}
        self.briefs = {p.name for p in (dataset / "campaign_briefs").glob("*.md")}
        for table, field, dates in (
            ("ads", "ad_id", "NULL"), ("case_scopes", "scope_id", "NULL"),
            ("delivery_report", "delivery_id", "delivery_date"),
            ("outcome_reports", "report_id", "reported_on"), ("secondary_reports", "report_id", "reported_on"),
            ("ad_limits", "limit_id", "max(reported_on,effective_on)"),
            ("video_segment_metrics", "segment_report_id", "reported_on"),
            ("ab_tests", "comparison_id", "reported_on"),
        ):
            for ref, day in self.data.execute(f"SELECT {field}, {dates} FROM {table}.{table}"):
                self.refs[ref] = max(self.refs.get(ref, ""), day or "")

    def one(self, sql, *params):
        return self.data.execute(sql, params).fetchone()

    def stats(self, deliveries, request, require):
        cutoff = request["as_of"]
        costs, outcomes, secondary, refs = [], [], [], set()
        for did in deliveries:
            row = self.one("SELECT spend_usd, delivery_date FROM delivery_report.delivery_report WHERE delivery_id=?", did)
            require(row and row[1] <= cutoff, f"{did} unavailable at cutoff")
            if not row or row[1] > cutoff:
                continue
            refs.add(did)
            costs.append(row[0])
            outcome = self.one(
                "SELECT count,report_id,settles_on FROM outcome_reports.outcome_reports "
                "WHERE delivery_id=? AND event=? AND stage='outcome' AND reported_on<=? "
                "ORDER BY reported_on DESC LIMIT 1", did, request["success_event"], cutoff)
            guard = self.one(
                "SELECT numerator,denominator,window_days,report_id,settles_on FROM secondary_reports.secondary_reports "
                "WHERE delivery_id=? AND metric=? AND reported_on<=? ORDER BY reported_on DESC LIMIT 1",
                did, request["secondary_metric"], cutoff)
            if outcome:
                refs.add(outcome[1])
            if guard:
                refs.add(guard[3])
            outcomes.append(outcome)
            secondary.append(guard)
        count = sum(o[0] for o in outcomes) if outcomes and all(o and o[0] is not None for o in outcomes) else None
        if secondary and all(s and s[0] is not None for s in secondary) and len({s[2] for s in secondary}) == 1:
            num, den = sum(s[0] for s in secondary), sum(s[1] for s in secondary)
        else:
            num, den = None, None
        limit = Decimal(request["secondary_limit_pct"])
        meets = OPS[request["secondary_operator"]](Decimal(num * 100), limit * den) if den else None
        if not den:
            num = den = None
        def status(rows, settlement_index):
            confirmed = sum(bool(row and row[0] is not None) for row in rows)
            if rows and confirmed == len(rows):
                return "confirmed"
            if confirmed:
                return "partial_window"
            return "pending" if any(row and row[settlement_index] for row in rows) else "unavailable"
        guard_status = status(secondary, 4)
        if guard_status == "confirmed" and den is None:
            guard_status = "unavailable"
        return sum(costs), count, num, den, meets, refs, status(outcomes, 2), guard_status


def evaluate(root, requests_path, output_path, trace_path, report_path):
    source = Source(root)
    _, requests = load(requests_path)
    header, output = load(output_path)
    if header != HEADER or len(output) != len(requests) or b"\r" in output_path.read_bytes():
        raise ValueError("Output header, count or line endings mismatch")
    plans = {r["case_id"]: unpack(r) for r in output}
    if plans.keys() != {r["case_id"] for r in requests}:
        raise ValueError("Output ID coverage mismatch")
    traces = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    by_id = {t["case_id"]: t for t in traces}
    if len(traces) != len(plans) or by_id.keys() != plans.keys():
        raise ValueError("Trace ID coverage mismatch")
    verdicts = Counter()
    lines = []
    for r in requests:
        cid = r["case_id"]
        cutoff = r["as_of"]
        p, trace = plans[cid], by_id[cid]
        failures, flags = [], []

        def require(condition, reason):
            if not condition:
                failures.append(reason)

        refs = {obj["source_id"]: obj["detail"] for obj in p["evidence_refs_json"]}
        require(bool(source.briefs & refs.keys()), "brief citation missing")
        for ref, detail in refs.items():
            require(bool(detail), f"empty citation {ref}")
            if ref not in source.briefs and ref != cid:
                require((ref in source.refs and source.refs[ref] <= cutoff)
                        or (ref.startswith("media/") and (root / ref).is_file()), f"invalid or future citation {ref}")
        require(set(trace["retrieved_sources"]) == refs.keys() and trace["cutoff"] == cutoff,
                "trace retrieval differs from output")
        for field in HEADER:
            expected = p[field] if field != "unallocated_budget_usd" else float(p[field])
            require(trace["decision"][field] == expected, f"trace mismatch for {field}")
        metrics = {}
        for m in p["decision_metrics_json"]:
            ad, sid = key(m)
            require((ad, sid) not in metrics, f"duplicate metrics for {ad}/{sid}")
            metrics[ad, sid] = m
            expected_ids = {row[0] for row in source.data.execute(
                "SELECT d.delivery_id FROM delivery_report.delivery_report d "
                "JOIN ads.ads a USING(ad_id) JOIN case_scopes.case_scopes s USING(scope_id) "
                "WHERE d.ad_id=? AND d.scope_id=? AND d.delivery_date<=? AND a.campaign_id=? "
                "AND a.ad_source='campaign' AND s.case_id=?", (ad, sid, cutoff, r["campaign_id"], cid))}
            h = m["historical"]
            require(expected_ids and set(h["delivery_ids"]) == expected_ids, f"delivery join for {ad}/{sid}")
            spend, count, num, den, meets, citations, outcome_status, guard_status = source.stats(
                h["delivery_ids"], r, require)
            g = m["secondary"]
            require(near(h["spend_usd"], spend) and h["qualifying_outcomes"] == count
                    and h["outcome_status"] == outcome_status, f"outcome/spend mismatch {ad}/{sid}")
            require(g["numerator"] == num and g["denominator"] == den and g["meets_limit"] is meets
                    and g["status"] == guard_status and near(g["value"], 100 * num / den if den else None),
                    f"secondary calculation mismatch {ad}/{sid}")
            require(citations <= refs.keys(), f"missing report citations {ad}/{sid}")
            primary = m["primary"]
            require(primary["name"] == r["objective"], f"objective mismatch {ad}/{sid}")
            if r["objective"] != "net_value":
                value = count if r["objective"] == "max_confirmed_outcomes" else spend / count if count else None
                require(near(primary["value"], value), f"primary calculation mismatch {ad}/{sid}")
            elif count is not None and "unit_contribution_usd" in m:
                unit = m["unit_contribution_usd"]
                incentive = float(r["incentive_cost_usd"] or "0")
                require(near(primary["value"], count * (unit - incentive) - spend), f"net value mismatch {ad}/{sid}")
                f = m.get("forecast")
                if f:
                    projected = math.floor(Decimal(r["budget_usd"]) * count / Decimal(str(spend)))
                    require(f["projected_qualifying_outcomes"] == projected
                            and near(f["projected_net_value_usd"], projected * (unit - incentive) - float(r["budget_usd"])),
                            f"reservation forecast mismatch {ad}/{sid}")
            if "secondary_bounds" in m:
                bounds = m["secondary_bounds"]
                fixed = bounds["fixed_denominator"]
                reviewed = fixed - bounds["unresolved"]
                match = re.search(r"fixed (\d+)-checkout cohort: (\d+) have been adjudicated", r["question"])
                known = int(re.search(r"handoff records (\d+) misroutes?", r["question"])[1])
                require((fixed, reviewed) == tuple(map(int, match.groups()))
                        and known == bounds["observed_misroutes"]
                        and near(bounds["best_case_pct"], 100 * known / fixed)
                        and near(bounds["worst_case_pct"], 100 * (known + fixed - reviewed) / fixed)
                        and bounds["meets_limit"] == (100 * (known + fixed - reviewed) / fixed
                                                       <= float(r["secondary_limit_pct"])),
                        f"audit bound mismatch {ad}/{sid}")
        budget = Decimal(r["budget_usd"])
        scope_spend = defaultdict(Decimal)
        funded = set()
        for a in p["allocations_json"]:
            ad, sid = key(a)
            amount = Decimal(str(a["allocation_usd"]))
            require(amount > 0 and (ad, sid) not in funded, f"invalid allocation {ad}/{sid}")
            funded.add((ad, sid))
            scope_spend[sid] += amount
            s = source.one("SELECT case_id,eligible,max_spend_usd FROM case_scopes.case_scopes WHERE scope_id=?", sid)
            require(s and s[0] == cid and s[1] == 1, f"ineligible placement {sid}")
            if s and s[2] is not None:
                require(scope_spend[sid] <= Decimal(str(s[2])), f"scope cap exceeded {sid}")
            m = metrics.get((ad, sid))
            require(m and m["historical"]["outcome_status"] == "confirmed"
                    and (m["secondary"]["meets_limit"] is True or m.get("secondary_bounds", {}).get("meets_limit") is True)
                    and not m["exclusions"],
                    f"funded without settled eligible evidence {ad}/{sid}")
            cap = source.one("SELECT max_spend_usd,remaining_capacity,limit_id FROM ad_limits.ad_limits "
                             "WHERE ad_id=? AND scope_id=? AND effective_on<=? AND reported_on<=? "
                             "ORDER BY effective_on DESC,reported_on DESC LIMIT 1", ad, sid, cutoff, cutoff)
            if cap:
                require(cap[2] in refs, f"missing active cap citation {cap[2]}")
                if cap[0] is not None:
                    require(amount <= Decimal(str(cap[0])), f"ad spend cap exceeded {ad}/{sid}")
                if cap[1] is not None and m and m["historical"]["spend_usd"]:
                    h = m["historical"]
                    require(amount * h["qualifying_outcomes"] <= cap[1] * Decimal(str(h["spend_usd"])),
                            f"fulfillment capacity exceeded {ad}/{sid}")
        shared = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", r["question"])
        if shared:
            approvals = [(day, Decimal(amount)) for day, amount in re.findall(
                r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$(\d+(?:\.\d+)?)",
                r["question"]) if day <= cutoff]
            if approvals:
                spent = sum(Decimal(str(a["allocation_usd"])) for a in p["allocations_json"]
                            if a["ad_variant_id"] in shared.groups())
                require(spent <= max(approvals)[1], "signed joint cap exceeded")
        remaining = Decimal(p["unallocated_budget_usd"])
        require(remaining >= 0 and sum(scope_spend.values()) + remaining == budget, "budget does not reconcile")
        if "full-budget alternatives" in r["question"].lower():
            require(len(funded) <= 1 and (not funded or remaining == 0), "reservation must use one full block")
            for selected in funded:
                require(metrics[selected]["forecast"]["projected_net_value_usd"] > 0, "unprofitable reservation")
        if "at most one complete block" in r["question"].lower():
            require(len(funded) <= 1, "multiple indivisible reservations")
            forecasts = []
            for (ad, sid), m in metrics.items():
                reserve = m.get("reservation_usd")
                if reserve is None:
                    continue
                h = m["historical"]
                quote = source.one("SELECT max_spend_usd,reason FROM ad_limits.ad_limits WHERE "
                                   "ad_id=? AND scope_id=? AND effective_on<=? AND reported_on<=? "
                                   "ORDER BY effective_on DESC, reported_on DESC LIMIT 1",
                                   ad, sid, cutoff, cutoff)
                require(quote and quote[0] == reserve and "Signed indivisible booking" in quote[1],
                        f"missing signed whole price {ad}/{sid}")
                if h["qualifying_outcomes"] is None or not h["spend_usd"]:
                    continue
                projected = math.floor(Decimal(str(reserve)) * h["qualifying_outcomes"]
                                       / Decimal(str(h["spend_usd"])))
                require(m["forecast"]["projected_qualifying_outcomes"] == projected,
                        f"incorrect whole-block projection {ad}/{sid}")
                if not m["exclusions"]:
                    forecasts.append(projected)
                if (ad, sid) in funded:
                    require(any(key(a) == (ad, sid) and a["allocation_usd"] == reserve
                                for a in p["allocations_json"]), f"partial reservation {ad}/{sid}")
            if forecasts:
                require(funded and metrics[next(iter(funded))]["forecast"]["projected_qualifying_outcomes"]
                        == max(forecasts), "whole-block objective missed")
        for test in p["comparisons_json"]:
            label = test["comparison_id"]
            require(len(test["arms"]) >= 2 and bool(test["varied"]) and bool(test["held_fixed"]),
                    "comparison missing arms or controls")
            if test["status"] == "analyzed":
                arms = defaultdict(set)
                for arm, did in source.data.execute(
                    "SELECT arm_id,delivery_id FROM ab_tests.ab_tests WHERE comparison_id=? AND reported_on<=?",
                    (label, cutoff)):
                    arms[arm].add(did)
                require(set(arms) == set(test["arms"]) and label in refs, f"incomplete test {label}")
                for arm, result in test["arm_results"].items():
                    require(set(result["delivery_ids"]) == arms[arm], f"bad arm delivery IDs {label}/{arm}")
                    spend, count, num, den, meets, citations, _, _ = source.stats(result["delivery_ids"], r, require)
                    g = result["secondary"]
                    require(near(result["spend_usd"], spend) and result["qualifying_outcomes"] == count
                            and (g["numerator"], g["denominator"], g["meets_limit"]) == (num, den, meets)
                            and citations <= refs.keys(), f"arm results mismatch {label}/{arm}")
                if "dependence concerns" in test["finding"]:
                    flags.append(f"{label} assignment dependence requires a subject-level audit")
            elif test["status"] == "proposed":
                require(label is None and bool(test.get("decision_rule")), "proposed test missing decision rule")
                if "estimated_cost_usd" in test:
                    total = Decimal(str(test["estimated_cost_usd"]))
                    require(total == 2 * Decimal(str(test["per_arm_cost_usd"])) + Decimal(str(test["setup_cost_usd"]))
                            and near(test["available_for_test_usd"], remaining)
                            and test["fits_budget"] == (total <= remaining), "test budget mismatch")
                if test.get("fits_deadline", True) is None:
                    flags.append("proposed test result deadline is unresolved")
            else:
                failures.append(f"invalid comparison status {test['status']}")
        if trace["media_clearance_gaps"]:
            flags.append("unverified media clearance for " + ", ".join(trace["media_clearance_gaps"]))
        if p["creative_recommendations_json"] and any(
                "after confirming" in c["proposed_change"] for c in p["creative_recommendations_json"]):
            flags.append("segment metrics support the candidate window; frame contents require review")
        require(bool(p["rationale"].strip()), "missing rationale")
        verdict = "FAIL" if failures else "FLAG" if flags else "PASS"
        verdicts[verdict] += 1
        details = "; ".join(failures + flags) or "Scope joins, cutoff evidence, metrics and budget checks passed"
        audit_path = ", ".join(ref for ref in refs if ref.startswith(("delivery_", "ab-test_")))
        lines.append(f"- {cid} **{verdict}**. {details}. Trace sources: {audit_path or 'brief only'}.")
    report_path.write_text("# Full-run local evaluation\n\n"
                           + " | ".join(f"{k}: {verdicts[k]}" for k in ("PASS", "FLAG", "FAIL"))
                           + "\n\nPASS means the implemented checks passed. Semantic completeness and media "
                             "understanding are only partially covered. No official score was obtained.\n\n"
                           + "\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return verdicts


def sample_near(expected, actual):
    if expected is None or actual is None:
        return expected is actual
    return abs(float(expected) - float(actual)) <= 0.00500001


def sample_report(reference_path, actual_path, dest):
    _, refs = load(reference_path)
    _, actual = load(actual_path)
    by_id = {r["case_id"]: unpack(r) for r in actual}
    if by_id.keys() != {r["case_id"] for r in refs}:
        raise ValueError("Sample ID mismatch")
    lines = []
    totals = Counter()
    for entry in refs:
        ref = unpack(entry)
        cid = ref["case_id"]
        got = by_id[cid]
        expected_alloc = {key(x): x["allocation_usd"] for x in ref["allocations_json"]}
        actual_alloc = {key(x): x["allocation_usd"] for x in got["allocations_json"]}
        exact = expected_alloc == actual_alloc and near(got["unallocated_budget_usd"], ref["unallocated_budget_usd"])
        totals["allocation_matches"] += exact
        expected_metrics = ref["decision_metrics_json"]
        actual_metrics = {key(m): m for m in got["decision_metrics_json"]}
        matched, differences = 0, []
        for m in expected_metrics:
            a = actual_metrics.get(key(m))
            if a is None:
                differences.append(f"{key(m)} missing")
                continue
            fields = [field for field in ("primary", "secondary")
                      if not sample_near(m[field]["value"], a[field]["value"])
                      or m[field]["status"] != a[field]["status"]
                      or (field == "secondary" and m[field]["meets_limit"] is not a[field]["meets_limit"])]
            if fields:
                differences.append(f"{key(m)} {', '.join(fields)}")
            else:
                matched += 1
        totals["metric_matches"] += matched
        totals["metric_expected"] += len(expected_metrics)
        expected_sources = {r["source_id"] for r in ref["evidence_refs_json"]}
        actual_sources = {r["source_id"] for r in got["evidence_refs_json"]}
        totals["sources_matched"] += len(expected_sources & actual_sources)
        totals["sources_expected"] += len(expected_sources)
        checks = [f"allocation {'matches' if exact else 'differs'}; metric/status matches {matched}/{len(expected_metrics)}"]
        for field in ("creative_recommendations_json", "comparisons_json"):
            checks.append(f"{field} entries {len(got[field])}/{len(ref[field])}")
        checks.append(f"sample source IDs cited {len(expected_sources & actual_sources)}/{len(expected_sources)}")
        if differences:
            checks.append("metric differences: " + "; ".join(differences))
        if expected_sources - actual_sources:
            checks.append("missing sample refs: " + ", ".join(sorted(expected_sources - actual_sources)))
        lines.extend([f"## {cid}", "", ". ".join(checks) + ".", "",
                      "**Worked rationale**  " + ref["rationale"], "",
                      "**Generated rationale**  " + got["rationale"], ""])
        for field in ("creative_recommendations_json", "comparisons_json"):
            if ref[field] or got[field]:
                lines.extend([f"**Worked {field}**  " + json.dumps(ref[field], ensure_ascii=False),
                              f"**Generated {field}**  " + json.dumps(got[field], ensure_ascii=False), ""])
    dest.write_text("# Worked sample comparison\n\n" + " | ".join(f"{k}: {v}" for k, v in totals.items())
                    + "\n\nRatios, statuses and citation-ID coverage are mechanical comparisons. "
                      "Narrative and creative differences are shown for review.\n\n"
                    + "\n".join(lines), encoding="utf-8", newline="\n")
    return totals


if __name__ == "__main__":
    here = Path(__file__).parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("dataset"))
    parser.add_argument("--output", type=Path, default=Path("output.csv"))
    parser.add_argument("--trace", type=Path, default=here / "scored_trace.jsonl")
    parser.add_argument("--report", type=Path, default=here / "evaluation.md")
    parser.add_argument("--sample-output", type=Path)
    parser.add_argument("--sample-report", type=Path, default=here / "sample_audit.md")
    args = parser.parse_args()
    verdicts = evaluate(args.dataset, args.dataset / "marketing_requests.csv", args.output, args.trace, args.report)
    print(dict(verdicts))
    if args.sample_output:
        print(dict(sample_report(args.dataset / "sample_output.csv", args.sample_output, args.sample_report)))
    raise SystemExit(bool(verdicts["FAIL"]))

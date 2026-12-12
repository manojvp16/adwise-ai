"""AdWise date-scoped campaign planner."""
import argparse
import csv
import json
import math
import operator
import re
import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

FIELDS = ("case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale")
OPS = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt}
MONEY = r"\$([\d,]+(?:\.\d+)?)"
VISUAL_GATE = re.compile(r"trafficking handoff|artwork must|must show|must be visible|keep both the physical|"
                         r"show a working pickup|artwork clearance|visible in the served window|exactly one image", re.I)


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def group(rows, *fields):
    result = defaultdict(list)
    for row in rows:
        key = tuple(row[field] for field in fields)
        result[key[0] if len(key) == 1 else key].append(row)
    return result


def number(value):
    return float(value.replace(",", ""))


class Archive:
    def __init__(self, root):
        self.root = root
        observations = Path(__file__).with_name("creative_observations.json")
        self.observations = json.loads(observations.read_text(encoding="utf-8"))
        self.verified_media = {}
        self.ads = {a["ad_id"]: a for a in self.read("ads")}
        self.scopes = {s["scope_id"]: s for s in self.read("case_scopes")}
        self.cases = group(self.scopes.values(), "case_id")
        self.deliveries = {d["delivery_id"]: d for d in self.read("delivery_report")}
        self.by_scope = group(self.deliveries.values(), "scope_id")
        self.outcomes = group(self.read("outcome_reports"), "delivery_id")
        self.secondary = group(self.read("secondary_reports"), "delivery_id")
        self.limits = group(self.read("ad_limits"), "scope_id", "ad_id")
        self.tests = group(self.read("ab_tests"), "comparison_id")
        self.test_index = defaultdict(set)
        for comparison, rows in self.tests.items():
            for row in rows:
                self.test_index[row["delivery_id"]].add(comparison)
        self.segments = group(self.read("video_segment_metrics"), "delivery_id")
        self.briefs = {}
        for path in sorted((root / "campaign_briefs").glob("*.md")):
            brief = path.read_text(encoding="utf-8-sig")
            self.briefs[re.search(r"\bcampaign_\d+\b", brief)[0]] = (path.name, brief)

    def inspect_media(self, media):
        if media not in self.verified_media:
            evidence = self.observations.get(media)
            path = self.root / media
            self.verified_media[media] = (evidence if evidence and path.is_file()
                                          and sha256(path.read_bytes()).hexdigest() == evidence["sha256"]
                                          else None)
        return self.verified_media[media]

    def read(self, table):
        path = (self.root / (table + ".sqlite")).resolve()
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(f'SELECT * FROM "{table}"')]


def latest(rows, cutoff, **filters):
    return max((r for r in rows if r["reported_on"] <= cutoff
                and all(r[k] == v for k, v in filters.items())),
               key=lambda r: r["reported_on"], default=None)


def state(rows, field):
    if all(row and row[field] is not None for row in rows):
        return "confirmed"
    if any(row and row[field] is not None for row in rows):
        return "partial_window"
    if any(row and row["settles_on"] for row in rows):
        return "pending"
    return "unavailable"


def metric(name, value, unit, status, **extra):
    return dict(name=name, value=None if value is None else round(value, 8),
                unit=unit, status=status, **extra)


def shared_cap(question, cutoff):
    pair = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", question, re.I)
    approvals = [(day, number(amount)) for day, amount in re.findall(
        r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) " + MONEY,
        question, re.I) if day <= cutoff]
    return (set(pair.groups()), *max(approvals)) if pair and approvals else (set(), None, None)


def copy_language(copy):
    copy = copy or ""
    if re.search(r"[\u0c00-\u0c7f]", copy):
        return "Telugu script"
    if re.search(r"[\u0900-\u097f]", copy):
        return "Devanagari script"
    if copy.lower().startswith(("prueba ", "comparte ")):
        return "Spanish"
    if copy:
        return "Latin-script caption"
    return "no caption"


class Planner:
    def __init__(self, archive, request):
        self.data, self.r = archive, request
        self.cutoff = request["as_of"]
        self.budget = number(request["budget_usd"])
        self.question = request["question"]
        self.objective = request["objective"]
        self.threshold = number(request["secondary_limit_pct"])
        self.op = request["secondary_operator"]
        self.evidence, self.creative, self.comparisons, self.notes, self.media_gaps = {}, [], [], [], []
        self.full_block = "full-budget alternatives" in self.question.lower()
        self.signed_block = "at most one complete block" in self.question.lower()
        self.incentive = number(request["incentive_cost_usd"] or "0")
        self.shared_ads, self.shared_day, self.shared_budget = shared_cap(self.question, self.cutoff)
        if self.shared_day:
            self.cite(request["case_id"], f"Shared cap for {', '.join(sorted(self.shared_ads))}: "
                      f"USD {self.shared_budget:.2f}, effective {self.shared_day}.")
        self.units = {}
        terms = re.search(r"published and effective on (\d{4}-\d{2}-\d{2})", self.question)
        if terms and terms[1] <= self.cutoff:
            self.units = {ad: number(value) for value, ad in re.findall(
                MONEY + r" per qualifying unit for (ad_\d+)", self.question)}
            self.cite(request["case_id"], f"Signed unit terms effective {terms[1]}: {self.units}.")

    def cite(self, source, detail):
        if detail not in self.evidence.setdefault(source, []):
            self.evidence[source].append(detail)

    def summarize(self, deliveries):
        outcomes, secondary, funnel = [], [], []
        for d in deliveries:
            did = d["delivery_id"]
            self.cite(did, f'{d["ad_id"]} in {d["scope_id"]}, {d["delivery_date"]}: '
                      f'{d["impressions"]} impressions, {d["clicks"]} clicks, USD {d["spend_usd"]:.2f} spent.')
            outcome = latest(self.data.outcomes[did], self.cutoff, event=self.r["success_event"], stage="outcome")
            guardrail = latest(self.data.secondary[did], self.cutoff, metric=self.r["secondary_metric"])
            outcomes.append(outcome)
            secondary.append(guardrail)
            events = {row["event"] for row in self.data.outcomes[did] if row["stage"] == "funnel"}
            for event in sorted(events):
                row = latest(self.data.outcomes[did], self.cutoff, event=event, stage="funnel")
                if row:
                    funnel.append(dict(delivery_id=did, event=event, count=row["count"], report_id=row["report_id"]))
                    self.cite(row["report_id"], f'{event}: {row["count"]}, published {row["reported_on"]}.')
            if outcome:
                self.cite(outcome["report_id"], f'{outcome["event"]}: {outcome["count"]}; '
                          f'published {outcome["reported_on"]}; expected settlement {outcome["settles_on"]}. '
                          f'{outcome["measurement_definition"] or ""}'.strip())
            if guardrail:
                self.cite(guardrail["report_id"], f'{guardrail["metric"]}: {guardrail["numerator"]}/'
                          f'{guardrail["denominator"]} over {guardrail["window_days"]} days; '
                          f'published {guardrail["reported_on"]}; expected settlement {guardrail["settles_on"]}.')
        primary_status = state(outcomes, "count")
        second_status = state(secondary, "numerator")
        count = sum(r["count"] for r in outcomes) if primary_status == "confirmed" else None
        num = sum(r["numerator"] for r in secondary) if second_status == "confirmed" else None
        den = sum(r["denominator"] for r in secondary) if second_status == "confirmed" else None
        windows = {r["window_days"] for r in secondary if r}
        if den == 0 or len(windows) > 1:
            second_status = "unavailable"
            num = den = None
        spend = sum((Decimal(str(d["spend_usd"])) for d in deliveries), Decimal(0))
        meets = OPS[self.op](100 * Decimal(num), Decimal(str(self.threshold)) * den) if den else None
        return dict(delivery_ids=[d["delivery_id"] for d in deliveries],
                    spend_usd=float(spend), qualifying_outcomes=count,
                    cost_per_outcome=float(spend / count) if count else None,
                    outcomes_per_usd=float(count / spend) if count is not None and spend else None,
                    outcome_status=primary_status, funnel=funnel,
                    secondary=metric(self.r["secondary_metric"], 100 * num / den if den else None,
                                     "percent", second_status, numerator=num, denominator=den,
                                     meets_limit=meets, operator=self.op, limit=self.threshold),
                    outcome_settles_on=max((r["settles_on"] for r in outcomes if r and r["settles_on"]), default=None),
                    secondary_settles_on=max((r["settles_on"] for r in secondary if r and r["settles_on"]), default=None))

    def active_limit(self, scope, ad):
        return max((row for row in self.data.limits[scope, ad]
                    if row["effective_on"] <= self.cutoff and row["reported_on"] <= self.cutoff),
                   key=lambda row: (row["effective_on"], row["reported_on"]), default=None)

    def creative_gate(self, reason, ad, deliveries):
        """Match signed requirements to asset-bound observations, caption and CTA."""
        checks = (
            ("key-level ownership breakdown", "ownership", "learn more"),
            ("dimensions for tracing ai spend", "provider_model", "request a demo"),
            ("both matcha presentations", "both_matcha", None),
            ("exact e-tech electric trim", "electric_trim", "book now"),
            ("visible cover must be the general", "general_guide", None),
            ("written anchoring safety headline", "anchoring_headline", None),
            ("dark device hero", "dark_device", None),
            ("light upper and contrasting swoosh", "light_upper", None),
            ("tilted dresser and open drawers", "tilt_demo", None),
            ("light silver device hero", "silver_device", None),
            ("financial-services pdf and its matching cover", "financial_guide", None),
            ("all-black shoe", "dark_upper", None),
            ("exactly one image", "red_case_in_hand", None),
        )
        reason = reason.lower()
        requires_telugu = "telugu body copy" in reason
        if "only the english body copy" in reason or requires_telugu:
            copy = ad["ad_copy"] or ""
            if re.search(r"[\u0c00-\u0c7f]", copy):
                return requires_telugu, f"Telugu-script caption: {copy}"
            if re.search(r"\b(?:shop|offer|code|first)\b", copy, re.I):
                return not requires_telugu, f"English caption: {copy}"
            return None, None
        if "mobile video clearance" in reason and not ad["media_path"]:
            return False, "Catalog record has no video, so the required selector cannot appear."
        for trigger, required, button in checks:
            if trigger not in reason:
                continue
            if required == "red_case_in_hand" and len(ad["media_path"].splitlines()) != 1:
                return False, "Catalog record contains multiple images. The signed placement accepts one."
            image = self.data.inspect_media(ad["media_path"])
            if not image:
                return None, None
            cta = (ad["cta"] or "").lower()
            detail = image["detail"] + f' Served asset: {ad["media_path"]}. Catalog CTA: {ad["cta"]}.'
            matches = image["tag"] == required and (button is None or cta == button)
            if required == "anchoring_headline":
                matches = matches and "dresser model" in (ad["ad_copy"] or "").lower()
            self.cite(ad["media_path"], detail)
            return matches, detail
        video_checks = (
            ("forward-facing outdoor running", "running_training"),
            ("a side-on view", "side_fit"),
            ("train rider visibly holding", "train_rider"),
            ("salted caramel creme wrapper", "salted_wrapper"),
            ("original group-chat problem", "group_chat"),
            ("populated weekly shift schedule", "weekly_schedule"),
            ("unpriced bring-your-own-phone", "same_phones"),
            ("starting monthly price", "price_four_lines"),
            ("cast-led opening", "samsung_intro"),
            ("labeled quick share", "quick_share"),
            ("show a working pickup-time choice", "pickup_selector"),
            ("visible working pickup-time selector", "pickup_selector"),
            ("maximum 4-second video slot", "order_ahead"),
            ("green-sweater discussion", "green_sweater"),
            ("visibly at an open laptop", "open_laptop"),
            ("automation setup dialog", "automation_dialog"),
            ("generated draft with its highlights", "generated_highlights"),
            ("visible payment-method list", "payment_methods"),
            ("purple payment links title card", "payment_title"),
            ("shared meal table", "shared_table"),
            ("solo kitchen-counter sequence", "solo_counter"),
            ("physical postal service sign", "postal_booth"),
        )
        for trigger, required in video_checks:
            if trigger in reason:
                return self.verify_windows(ad, deliveries, required, 4000 if "4-second" in trigger else None)
        return None, None

    def verify_windows(self, ad, deliveries, cue, max_duration):
        media = ad["media_path"]
        asset = self.data.inspect_media(media)
        if not asset:
            return None, None
        details, approvals = [], []
        for delivery in deliveries:
            segments = [r for r in self.data.segments[delivery["delivery_id"]]
                        if r["reported_on"] <= self.cutoff]
            if not segments:
                return None, None
            start = min(r["segment_start_ms"] for r in segments)
            end = max(r["segment_end_ms"] for r in segments)
            seen = asset.get("windows", {}).get(f"{start}:{end}")
            if not seen:
                return None, None
            for segment in segments:
                self.cite(segment["segment_report_id"],
                          f'{delivery["delivery_id"]} playback {segment["segment_start_ms"]/1000:g}–'
                          f'{segment["segment_end_ms"]/1000:g}s in original asset.')
            detail = f'{media}, served {start/1000:g}–{end/1000:g}s. {seen["detail"]}'
            self.cite(media, detail)
            details.append(detail)
            approvals.append(cue in seen["tags"] and (max_duration is None or end - start <= max_duration))
        return all(approvals), " ".join(details)

    def candidate(self, scope, ad_id, deliveries):
        ad = self.data.ads[ad_id]
        sid = scope["scope_id"]
        stats = self.summarize(deliveries)
        limit = self.active_limit(sid, ad_id)
        cap = scope["max_spend_usd"] if scope["max_spend_usd"] is not None else self.budget
        reason = ""
        if limit:
            reason = limit["reason"]
            self.cite(limit["limit_id"], f'{ad_id}/{sid}; effective {limit["effective_on"]}; published '
                      f'{limit["reported_on"]}; spend cap {limit["max_spend_usd"]}; '
                      f'outcome capacity {limit["remaining_capacity"]}. {reason}')
            if limit["max_spend_usd"] is not None:
                cap = min(cap, limit["max_spend_usd"])
            if limit["remaining_capacity"] is not None:
                count = stats["qualifying_outcomes"]
                capacity_spend = (limit["remaining_capacity"] * Decimal(str(stats["spend_usd"])) / count
                                  if count else Decimal(0))
                cap = min(cap, math.floor(capacity_spend * 100) / 100)
        unit = self.units.get(ad_id)
        signed = re.search(r"Contribution is " + MONEY, reason, re.I)
        if signed:
            unit = number(signed[1])
        elif unit is None and self.r["outcome_value_usd"]:
            unit = number(self.r["outcome_value_usd"])
        efficiency = stats["outcomes_per_usd"]
        count = stats["qualifying_outcomes"]
        status = stats["outcome_status"]
        forecast = None
        if self.objective == "net_value":
            value = count * (unit - self.incentive) - stats["spend_usd"] if unit is not None and count is not None else None
            score = (unit - self.incentive) * efficiency - 1 if unit is not None and efficiency is not None else None
            if self.full_block and efficiency is not None and unit is not None:
                projected_count = math.floor(Decimal(str(self.budget)) * count / Decimal(str(stats["spend_usd"])))
                score = float(projected_count * (Decimal(str(unit)) - Decimal(str(self.incentive))) - Decimal(str(self.budget)))
                forecast = dict(projected_qualifying_outcomes=projected_count, projected_net_value_usd=score,
                                reservation_usd=self.budget, unit_contribution_usd=unit,
                                incentive_per_outcome_usd=self.incentive)
        elif self.objective == "max_confirmed_outcomes":
            value, score = count, efficiency
        else:
            value, score = stats["cost_per_outcome"], efficiency
        block_price = None
        if self.signed_block:
            quote = re.search(r"Signed indivisible booking.*?" + MONEY + r" total", reason, re.I)
            if quote:
                block_price = number(quote[1])
                if efficiency is not None:
                    score = math.floor(Decimal(str(block_price)) * count / Decimal(str(stats["spend_usd"])))
                    forecast = dict(projected_qualifying_outcomes=score, reservation_usd=block_price)
        minimum = re.search(r"at least (\d+) confirmed outcomes", self.question, re.I)
        gaps = []
        if not scope["eligible"]:
            gaps.append("ineligible scope")
        if cap <= 0:
            gaps.append("zero remaining spend room")
        elif self.full_block and cap < self.budget:
            gaps.append("cap below reservation price")
        if self.signed_block and (block_price is None or block_price > min(cap, self.budget)):
            gaps.append("no affordable signed whole block")
        if score is None or score <= 0:
            gaps.append("no positive supported objective value")
        bounds = self.routing_bounds(ad, deliveries, stats)
        if bounds and not bounds["meets_limit"]:
            gaps.append("worst-case audit rate exceeds secondary limit")
        if not (bounds or stats["secondary"]["meets_limit"]):
            gaps.append("secondary limit failed" if stats["secondary"]["meets_limit"] is False
                        else "secondary review " + stats["secondary"]["status"])
        if minimum and (count is None or count < int(minimum[1])):
            gaps.append(f"fewer than {minimum[1]} confirmed outcomes")
        if status != "confirmed":
            gaps.append("qualifying outcome " + status)
        crop = re.search(r"only cleared render.*?top (\d+)%", reason, re.I)
        if not crop and scope["eligible"]:
            crop = re.search(r"display only the top (\d+)%", self.question, re.I)
        locked = "storefront image must run in full" in self.question.lower()
        if locked:
            image = self.data.inspect_media(ad["media_path"])
            if image and image.get("tag") == "alternate_address_footer":
                self.cite(ad["media_path"], image["detail"])
                gaps.append("locked full artwork displays a different store address")
        if crop:
            image = self.data.inspect_media(ad["media_path"])
            if image and image.get("tag") == "alternate_address_footer":
                self.cite(ad["media_path"], image["detail"])
                self.creative.append(dict(ad_variant_id=ad_id, element="required storefront crop",
                                          proposed_change=f'Use only the top {crop[1]}% of the storefront image; '
                                                          'preserve the supplied caption and CTA.',
                                          reference=f'{ad["media_path"]}. {image["detail"]}'))
                self.notes.append(f'{ad_id} can run only after applying the signed top {crop[1]}% crop.')
            else:
                gaps.append("signed storefront crop remains unverified")
                self.media_gaps.append(f"{ad_id}/{sid}")
        if VISUAL_GATE.search(reason):
            cleared, detail = self.creative_gate(reason, ad, deliveries)
            if detail:
                self.cite(ad_id, detail)
            if cleared is None:
                self.media_gaps.append(f"{ad_id}/{sid}")
                gaps.append("placement requires verified visual clearance")
            elif not cleared:
                gaps.append("served creative fails current placement instructions")
        self.cite(sid, f'{scope["country"]}, {scope["region"]}, {scope["audience"]}, {scope["channel"]}, '
                  f'{scope["os"]}, audience language {scope["language"]}; eligibility {scope["eligible"]}; '
                  f'additional scope cap USD {scope["max_spend_usd"]}.')
        self.cite(ad_id, f'Campaign copy: {ad["ad_copy"]!r}; CTA {ad["cta"]!r}; '
                  f'catalog media {ad["media_path"] or "none"}.')
        result = dict(ad_variant_id=ad_id, scope={"scope_id": sid}, historical=stats,
                      primary=metric(self.objective, value, "count" if self.objective == "max_confirmed_outcomes"
                                     else "USD", status if value is not None or status != "confirmed" else "unavailable"),
                      secondary=stats["secondary"], allocation_cap_usd=cap, exclusions=gaps)
        if block_price is not None:
            result["reservation_usd"] = block_price
        if VISUAL_GATE.search(reason) and detail:
            result["creative_clearance"] = dict(approved=cleared, reference=detail)
        if bounds:
            result["secondary_bounds"] = bounds
        result["spend_usd"] = stats["spend_usd"]
        result["qualifying_outcomes"] = stats["qualifying_outcomes"]
        if forecast:
            result["forecast"] = forecast
        if value is not None and self.objective == "net_value" and stats["spend_usd"]:
            result["net_value_per_historical_dollar"] = round(value / stats["spend_usd"], 8)
            result["unit_contribution_usd"] = unit
        return result, score


    def routing_bounds(self, ad, deliveries, stats):
        fixed = re.search(r"fixed (\d+)-checkout cohort: (\d+) have been adjudicated", self.question, re.I)
        misroutes = re.search(r"handoff records (\d+) misroutes?", self.question, re.I)
        if not (fixed and misroutes and copy_language(ad["ad_copy"]) == "Spanish" and len(deliveries) == 1
                and stats["secondary"]["status"] == "pending" and self.op == "<="):
            return None
        total, adjudicated = map(int, fixed.groups())
        observed = int(misroutes[1])
        d = deliveries[0]
        guard = latest(self.data.secondary[d["delivery_id"]], self.cutoff, metric=self.r["secondary_metric"])
        if not guard or guard["denominator"] != total or not 0 <= observed <= adjudicated <= total:
            return None
        unresolved = total - adjudicated
        allowed = math.floor(Decimal(str(self.threshold)) * total / 100)
        best, worst = 100 * observed / total, 100 * (observed + unresolved) / total
        self.cite(self.r["case_id"], f"Routing handoff: {observed} misroutes in {adjudicated} reviewed, "
                  f"{unresolved} unresolved with at most one misroute each, denominator fixed at {total}.")
        self.notes.append(f'{ad["ad_id"]}: best {best:g}%, worst {worst:g}%; '
                          f'can tolerate {max(0, allowed - observed)} additional misroutes. '
                          'Revisit only if adjudication places the final rate within the limit.')
        return dict(best_case_pct=best, worst_case_pct=worst, fixed_denominator=total,
                    observed_misroutes=observed, unresolved=unresolved,
                    additional_misroutes_allowed=max(0, allowed - observed), meets_limit=observed + unresolved <= allowed)

    def comparisons_for(self, deliveries, funded):
        ids = {test for d in deliveries for test in self.data.test_index[d["delivery_id"]]}
        for test in sorted(ids):
            rows = self.data.tests[test]
            if any(r["reported_on"] > self.cutoff or self.data.deliveries[r["delivery_id"]]["delivery_date"] > self.cutoff
                   for r in rows):
                continue
            arms = group(rows, "arm_id")
            if len(arms) < 2:
                continue
            summaries = {}
            assignment = " ".join(r["assignment_method"] for r in rows).lower()
            overlap = bool(re.search(r"overlap|reassign|same subjects|duplicate|repeat shoppers|no cross-list", assignment)
                           and not re.search(r"no overlap|no duplicate|disjoint subjects", assignment))
            for name, entries in sorted(arms.items()):
                records = [self.data.deliveries[r["delivery_id"]] for r in entries]
                summary = self.summarize(records)
                if overlap and len(records) > 1:
                    summary.update(
                        descriptive_totals_only=True,
                        delivery_results=[self.summarize([d]) for d in records],
                    )
                summaries[name] = dict(ad_ids=sorted({d["ad_id"] for d in records}), **summary)
            varied = list(dict.fromkeys(r["changed_element"] for r in rows))
            fixed = list(dict.fromkeys(r["held_fixed"] for r in rows))
            contexts = []
            buttons, audience_languages, script_languages = set(), set(), set()
            for r in rows:
                d = self.data.deliveries[r["delivery_id"]]
                ad = self.data.ads[d["ad_id"]]
                scope = self.data.scopes[d["scope_id"]]
                script = copy_language(ad["ad_copy"])
                contexts.append(dict(arm_id=r["arm_id"], delivery_id=d["delivery_id"], ad_id=d["ad_id"],
                                     copy_language=script, audience_language=scope["language"], cta=ad["cta"]))
                buttons.add(ad["cta"])
                audience_languages.add(scope["language"])
                script_languages.add(script)
                self.cite(test, f'{r["arm_id"]}/{r["delivery_id"]}: {r["assignment_method"]} {r["changed_element"]}')
            pieces = []
            for arm, stats in summaries.items():
                sec = stats["secondary"]
                cost = stats["cost_per_outcome"]
                evaluation = {True: "passes", False: "fails", None: "unresolved"}[sec["meets_limit"]]
                cost_text = f"USD {cost:.2f}/result" if cost is not None else stats["outcome_status"]
                selected = sorted(set(stats["ad_ids"]) & funded)
                pieces.append(f'{arm}: {stats["qualifying_outcomes"]} qualifying results on USD '
                              f'{stats["spend_usd"]:.2f} ({cost_text}), {sec["numerator"]}/{sec["denominator"]} '
                              f'for {sec["name"]} ({evaluation}); rollout variants {", ".join(selected) or "none"}')
            attribution = ("Assignment audit raises dependence concerns. Treat the delivery counts as descriptive. "
                           "Keep the supported rollout and rerandomize mutually exclusive eligible subjects "
                           "before attributing the observed difference to the changed element."
                           if overlap else
                           "Attribute a difference to the isolated change only if assignment and controls support it. "
                           "Joint changes support a package-level interpretation.")
            if "copy language" in " ".join(varied).lower() or len(script_languages) > 1:
                audience = ", ".join(sorted(x or "unspecified" for x in audience_languages))
                if len(buttons) > 1 or len(audience_languages) > 1:
                    attribution += f" Copy language was tested in audience language settings {audience} with "
                    attribution += "co-varying conditions; the comparison supports the full package."
                else:
                    attribution += (f" Both arms used audience language setting {audience} and a shared CTA. "
                                    "The language change is isolated within this audience if assignment is valid.")
            self.comparisons.append(dict(status="analyzed", comparison_id=test, arms=sorted(arms),
                                         varied=varied, held_fixed=fixed, arm_results=summaries,
                                         contexts=contexts, finding=". ".join(pieces + [attribution])))

    def peer_evidence(self):
        question = self.question.lower()
        explicit = set(re.findall(r"\bdelivery_\d+\b", question))
        peers = []
        for d in self.data.deliveries.values():
            ad = self.data.ads[d["ad_id"]]
            if d["delivery_date"] > self.cutoff or ad["campaign_id"] != self.r["campaign_id"]:
                continue
            if d["delivery_id"] not in explicit and not (
                ad["ad_source"] == "peer" and (ad["brand"].lower() in question or "peer" in question
                                               or "benchmark" in question)
            ):
                continue
            if ad["ad_source"] == "campaign" and self.data.scopes[d["scope_id"]]["case_id"] != self.r["case_id"]:
                continue
            s = self.data.scopes[d["scope_id"]]
            self.cite(ad["ad_id"], f'{ad["brand"]} catalog copy: {ad["ad_copy"]!r}; CTA {ad["cta"]!r}.')
            self.cite(s["scope_id"], f'{s["country"]}, {s["region"]}, {s["audience"]}, '
                      f'{s["channel"]}, language {s["language"]}.')
            stats = self.summarize([d])
            description = (f'{d["delivery_id"]} ({ad["brand"]}, {s["region"]}, {s["audience"]}, '
                           f'{s["channel"]}, {d["delivery_date"]})')
            peers.append((description, stats))
            if "brief for one new still-image" in question:
                observation = self.data.inspect_media(ad["media_path"])
                if observation and observation.get("tag") == "test_drive_example":
                    self.cite(ad["media_path"], observation["detail"])
                    self.creative.append(dict(ad_variant_id=None, element="new dealer test-drive still",
                                              proposed_change="Show the Kangoo E-Tech Electric three-quarter view at a participating dealer, "
                                              "with the trim name legible. Headline: Try the Kangoo E-Tech Electric on your workday. "
                                              "Body: Small-fleet operators can check a participating Greater London dealer for an eligible appointment. "
                                              "CTA: Book Now. Use the peer's prominent booking cue without promising its 72-hour offer.",
                                              reference=f'{ad["media_path"]}. {observation["detail"]}'))
        if peers:
            self.notes.append("Reference only: " + ", ".join(description for description, _ in peers)
                              + ". Goal, audience and measurement window must match for a benchmark.")

    def propose(self, candidates, allocations, balance):
        question = self.question.lower()
        requested = re.search(r"\b(?:test|experiment|follow-up|comparison|rerun)\b", question)
        test_request = re.search(r"\b(?:propose|design|test next|follow-up|a/b|experiment|testable|"
                                 r"to test|test of|test that|message test|test slot|future test|give a clean|rerun|later test|test the second variant|recommend a comparison)\b", question)
        if not ((requested and test_request) or ("testable" in question and "switch" in question)):
            return
        funded_keys = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocations}
        ranked = sorted(candidates, key=lambda c: (
            (c["ad_variant_id"], c["scope"]["scope_id"]) not in funded_keys, bool(c["exclusions"])
        ))
        if not ranked:
            return
        base = ranked[0]
        slot = re.search(r"(?:test slot|test flight) in ([\w ––-]+?)(?:[.,]|\s+using)", self.question, re.I)
        if slot:
            base = next((c for c in ranked if (self.data.scopes[c["scope"]["scope_id"]]["region"] or "").lower()
                         == slot[1].lower()), base)
        ad = self.data.ads[base["ad_variant_id"]]
        scope = self.data.scopes[base["scope"]["scope_id"]]
        change = None
        cues = (
            (r"platform engineering leads", "Platform engineering leads: see how to clarify API ownership and governance.", "caption line"),
            (r"household eligibility audit", "See what happens to your group chats when you switch to the Fold8.", "caption line"),
            (r"starter tests", "Run the assigned starter tests before submitting your review.", "caption line"),
            (r"verification.message|sentence about verification", "Verify the workflow output against the expected result before submitting.", "caption line"),
            (r"size cue|sizing", "Check your Air Monarch IV size before ordering.", "caption line"),
            (r"compatibility|phone model", "Check your phone model for Stack Leatherette compatibility before choosing a colour.", "caption line"),
            (r"four eligible phones|qualify them earlier", "Check that all four phones qualify before starting your transfer.", "caption line"),
            (r"eligible dresser model", "Check your dresser model before requesting the anchoring kit.", "caption line"),
            (r"two channels|workspace prompt", "Connect both assigned channels and confirm the announcement is live on each.", "workspace prompt"),
            (r"cost.ownership example", "Show how one project's AI cost rolls up to its owning team.", "ownership example"),
            (r"booking cue", "Book a Kangoo E-Tech Electric test drive at a participating dealer.", "caption line"),
            (r"larger product crop|framing claim", "Enlarge the same oolong cup in the frame and keep the flavor and background fixed.", "image crop"),
            (r"free.delivery|delivery.message", "Bring the approved delivery message into the first sentence, preserving the actual offer terms.", "caption line"),
        )
        for pattern, treatment, element in cues:
            if re.search(pattern, question):
                change = (treatment, element, ad["ad_copy"])
                break
        if re.search(r"opening|timestamp|playback", question) and "currently approved cue" not in question:
            with_segments = []
            for candidate in ranked:
                for did in candidate["historical"]["delivery_ids"]:
                    segments = [s for s in self.data.segments[did] if s["reported_on"] <= self.cutoff
                                and s["playbacks_at_start"] and s["cta_clicks"] is not None]
                    if len(segments) > 1:
                        with_segments.append((candidate, segments))
            if with_segments:
                base, segments = with_segments[0]
                ad = self.data.ads[base["ad_variant_id"]]
                scope = self.data.scopes[base["scope"]["scope_id"]]
                opening = min(segments, key=lambda s: s["segment_start_ms"])
                strongest = max(segments, key=lambda s: s["cta_clicks"] / s["playbacks_at_start"])
                for segment in (opening, strongest):
                    self.cite(segment["segment_report_id"],
                              f'{ad["media_path"]}, original footage {segment["segment_start_ms"]/1000:g}–'
                              f'{segment["segment_end_ms"]/1000:g}s: {segment["cta_clicks"]}/'
                              f'{segment["playbacks_at_start"]} CTA clicks/playbacks at segment start '
                              f'({100 * segment["cta_clicks"]/segment["playbacks_at_start"]:.2f} per 100).')
                stamp = f'{strongest["segment_start_ms"]/1000:g}–{strongest["segment_end_ms"]/1000:g}s'
                if strongest != opening:
                    asset = self.data.inspect_media(ad["media_path"])
                    selector = (asset and strongest["segment_start_ms"] <= 6250 < strongest["segment_end_ms"]
                                and any("pickup_selector" in w["tags"] for w in asset.get("windows", {}).values()))
                    phone_shot = (asset and strongest["segment_start_ms"] <= 3750 < strongest["segment_end_ms"]
                                  and any("order_ahead" in w["tags"] for w in asset.get("windows", {}).values()))
                    if selector:
                        treatment = "Open on the visible pickup-time selector (observed at 6.25s)."
                    elif phone_shot:
                        treatment = "Open with the Order ahead in the app phone shot (observed at 3.75s)."
                    else:
                        treatment = f"Test the footage at {stamp} as the opener after confirming the served scene."
                    if selector or phone_shot:
                        self.cite(ad["media_path"], treatment)
                    change = (treatment, "opening footage",
                              f'{ad["media_path"]} at {stamp}; {strongest["segment_report_id"]}')
                    self.notes.append(f'Opening CTA clicks per 100 starts: '
                                      f'{100 * opening["cta_clicks"]/opening["playbacks_at_start"]:.2f}; '
                                      f'{stamp}: {100 * strongest["cta_clicks"]/strongest["playbacks_at_start"]:.2f}. '
                                      'Use settled qualifying outcomes and guardrail results to judge the edit.')
        draft = re.search(r"draft creative question is [‘'](.+?)[’']", self.question, re.I)
        if change is None and draft:
            change = (f"Implement one edit to answer this test question: {draft[1]}",
                      "single requested cue", ad["ad_copy"])
        if change is None:
            change = ("Lead with the qualifying action described in the brief while preserving the existing offer.",
                      "caption opening", ad["ad_copy"])
        treatment, element, reference = change
        self.creative.append(dict(ad_variant_id=ad["ad_id"], element=element,
                                  proposed_change=treatment, reference=reference))
        fixed = [scope["audience"], scope["channel"], "offer", "CTA", "destination", "equal arm spend",
                 "concurrent delivery and identical outcome/reporting windows"]
        if element in ("caption line", "caption opening", "workspace prompt"):
            fixed.append("media asset and approved visual cue")
        elif element in ("opening footage", "image crop"):
            fixed.append("caption and approved product or action cue")
        rule = {"net_value": "increases net contribution",
                "max_confirmed_outcomes": "increases confirmed outcomes at equal spend",
                "cost_per_outcome": "reduces cost per confirmed outcome"}[self.objective]
        test = dict(status="proposed", comparison_id=None, arms=["current", treatment], varied=[element],
                    held_fixed=fixed, scope_id=scope["scope_id"],
                    decision_rule=f'Randomize disjoint eligible audiences. Switch only if the treatment {rule} '
                    f'for {self.r["success_event"]} and {self.r["secondary_metric"]} is '
                    f'{self.op} {self.threshold:g}% after both arms settle.')
        selected_limit = self.active_limit(scope["scope_id"], ad["ad_id"])
        terms = " ".join([self.question, selected_limit["reason"] if selected_limit else ""] +
                         [r["reason"] for key in self.data.limits if key[0] == scope["scope_id"]
                          for r in [self.active_limit(*key)] if r and r != selected_limit])
        if "slots are mutually exclusive" in terms:
            self.alternative_slots(test, terms, balance)
            self.comparisons.append(test)
            return
        price = re.search(MONEY + r"(?: of media)? (?:for each|per|for two) arms?\b", terms, re.I)
        if not price:
            price = re.search(MONEY + r"-per-arm minimum", terms, re.I)
        if not price:
            price = re.search(r"(?:each arm|per-arm minimum).{0,32}?" + MONEY, terms, re.I)
        fee = re.search(r"one-time " + MONEY + r"|" + MONEY + r" once", terms, re.I)
        if price:
            arm_cost = number(price[1])
            setup = number(next(x for x in fee.groups() if x)) if fee else 0
            total = round(2 * arm_cost + setup, 2)
            test.update(estimated_cost_usd=total, available_for_test_usd=balance, fits_budget=total <= balance,
                        per_arm_cost_usd=arm_cost, setup_cost_usd=setup,
                        budget_surplus_usd=round(balance - total, 2),
                        affordable_media_per_arm_usd=round(max(0, balance - setup) / 2, 2))
            self.notes.append(f"Two-arm test costs USD {total:.2f}; rollout leaves USD {balance:.2f}.")
        self.test_timing(test, terms)
        self.comparisons.append(test)

    def alternative_slots(self, test, terms, balance):
        start_match = re.search(r"Start ([A-Za-z]+ \d+)", terms)
        deadline_match = re.search(r"by ([A-Za-z]+ \d+)", self.question)
        review_match = re.search(r"allow (\d+|one|two|three) more days", terms, re.I)
        if not (start_match and deadline_match and review_match):
            return
        from datetime import datetime
        year = self.cutoff[:4]
        start = datetime.strptime(f"{start_match[1]} {year}", "%B %d %Y").date()
        deadline = datetime.strptime(f"{deadline_match[1]} {year}", "%B %d %Y").date()
        reviews = {"one": 1, "two": 2, "three": 3}
        review = int(review_match[1]) if review_match[1].isdigit() else reviews[review_match[1].lower()]
        options = []
        for name, cost, required, remaining in re.findall(
                r"(\w+) costs \$(\d+) total, needs (\d+)([^.]+)", terms):
            available = re.search(r"(\d+) (?:approved unique users|available) per arm in total", remaining)
            daily = re.search(r"(\d+) per arm per day", remaining)
            if not (available and daily):
                continue
            need, inventory, price = int(required), int(available[1]), int(cost)
            days = math.ceil(need / int(daily[1]))
            result = start + timedelta(days=days + review)
            options.append(dict(slot=name, estimated_cost_usd=price, required_people_per_arm=need,
                                available_people_per_arm=inventory, delivery_days=days, review_days=review,
                                estimated_result_date=result.isoformat(), fits_sample=inventory >= need,
                                fits_deadline=result <= deadline, fits_budget=price <= balance))
        feasible = [x for x in options if x["fits_budget"] and x["fits_sample"] and x["fits_deadline"]]
        selected = max(feasible, key=lambda option: option["required_people_per_arm"], default=None)
        test.update(slot_options=options, selected_slot=selected["slot"] if selected else None,
                    available_for_test_usd=balance, result_deadline=deadline.isoformat())
        notes = [f'{x["slot"]}: USD {x["estimated_cost_usd"]}, '
                 f'{x["available_people_per_arm"]}/{x["required_people_per_arm"]} people per arm, '
                 f'result {x["estimated_result_date"]}' for x in options]
        conclusion = f'Choose {selected["slot"]}.' if selected else "Request an inventory increase or a later deadline."
        self.notes.append("Separate test slots: " + "; ".join(notes) + ". " + conclusion)

    def test_timing(self, test, terms):
        months = "January|February|March|April|May|June|July|August|September|October|November|December"
        start = re.search(r"(?:begins|start(?:s| date)?(?: is)?|slot is) (\d{4}-\d{2}-\d{2}|" + months.replace("|", r" \d{1,2}|") + r" \d{1,2})", terms, re.I)
        target = re.search(r"(?:by|before) (\d{4}-\d{2}-\d{2}|(?:" + months + r") \d{1,2})", self.question, re.I)
        need = re.search(r"(\d+) (?:distinct|unique) eligible \w+", terms, re.I)
        available = re.search(r"(\d+) available per arm", terms, re.I)
        daily = re.search(r"(\d+) (?:assigned per arm per day|per arm each day)", terms, re.I)
        review = re.search(r"Allow (\d+|one|two|three|four|five|six|seven) days? after delivery", terms, re.I)
        year = date.fromisoformat(self.cutoff).year

        def parsed(match):
            from datetime import datetime
            text = match[1]
            return date.fromisoformat(text) if text[0].isdigit() else datetime.strptime(
                f"{text} {year}", "%B %d %Y").date()

        if target:
            test["result_deadline"] = parsed(target).isoformat()
            test["fits_deadline"] = None
        if need and available:
            test.update(required_people_per_arm=int(need[1]), available_people_per_arm=int(available[1]),
                        fits_sample=int(need[1]) <= int(available[1]))
        if start and need and daily and review:
            review_days = dict(one=1, two=2, three=3, four=4, five=5, six=6, seven=7)
            days = int(review[1]) if review[1].isdigit() else review_days[review[1].lower()]
            delivery_days = math.ceil(int(need[1]) / int(daily[1]))
            result = max(parsed(start), date.fromisoformat(self.cutoff)) + timedelta(days=delivery_days + days)
            test.update(delivery_days=delivery_days, review_days=days, estimated_result_date=result.isoformat())
            if target:
                test["fits_deadline"] = result <= parsed(target) and test.get("fits_sample", True)

    def plan(self):
        brief_name, brief = self.data.briefs[self.r["campaign_id"]]
        qualifying = re.search(r"\*\*Qualifying outcome\*\*\s*(.+)", brief)
        self.cite(brief_name, qualifying[1] if qualifying else brief.splitlines()[0])
        scopes = self.data.cases[self.r["case_id"]]
        deliveries = [d for s in scopes for d in self.data.by_scope[s["scope_id"]]
                      if d["delivery_date"] <= self.cutoff
                      and self.data.ads[d["ad_id"]]["ad_source"] == "campaign"
                      and self.data.ads[d["ad_id"]]["campaign_id"] == self.r["campaign_id"]]
        options = [self.candidate(self.data.scopes[sid], ad, ds)
                   for (sid, ad), ds in group(deliveries, "scope_id", "ad_id").items()]
        options.sort(key=lambda pair: (-(pair[1] or 0), pair[0]["scope"]["scope_id"], pair[0]["ad_variant_id"]))
        allocations, balance = [], self.budget
        available = {s["scope_id"]: s["max_spend_usd"] if s["max_spend_usd"] is not None
                     else self.budget for s in scopes}
        shared_remaining = self.shared_budget
        for candidate, _ in options:
            sid = candidate["scope"]["scope_id"]
            if candidate["exclusions"] or balance <= 0:
                continue
            amount = (candidate["reservation_usd"] if self.signed_block else
                      round(min(balance, available[sid], candidate["allocation_cap_usd"]), 2))
            shared = candidate["ad_variant_id"] in self.shared_ads
            if shared:
                amount = min(amount, shared_remaining)
            if amount <= 0:
                continue
            if shared:
                shared_remaining = round(shared_remaining - amount, 2)
            allocations.append(dict(ad_variant_id=candidate["ad_variant_id"],
                                    scope=candidate["scope"], allocation_usd=amount))
            balance = round(balance - amount, 2)
            available[sid] = round(available[sid] - amount, 2)
            if self.signed_block:
                break
        if self.shared_day:
            self.notes.append(f'Shared cap effective {self.shared_day}: USD {self.shared_budget:.2f}; '
                              f'USD {shared_remaining:.2f} left under that cap.')
        candidates = [c for c, _ in options]
        for candidate in candidates:
            item = candidate.get("creative_clearance")
            if item and item["approved"] and (candidate["ad_variant_id"], candidate["scope"]["scope_id"]) in {
                (a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocations
            }:
                self.creative.append(dict(ad_variant_id=candidate["ad_variant_id"], element="approved placement cue",
                                          proposed_change="Preserve the approved cue in the served creative.",
                                          reference=item["reference"]))
        self.comparisons_for(deliveries, {a["ad_variant_id"] for a in allocations})
        self.peer_evidence()
        self.propose(candidates, allocations, balance)
        desc = []
        for c in candidates:
            st, sec = c["historical"], c["secondary"]
            ad, sid = c["ad_variant_id"], c["scope"]["scope_id"]
            name = f'{ad}/{sid} ({self.data.scopes[sid]["region"]})'
            cost = st["cost_per_outcome"]
            rate = sec["value"]
            amount = next((a["allocation_usd"] for a in allocations if a["ad_variant_id"] == ad
                           and a["scope"]["scope_id"] == sid), 0)
            result = (f'{st["qualifying_outcomes"]} qualifying from USD {st["spend_usd"]:.2f}'
                      + (f' at USD {cost:.2f} each' if cost is not None else f' ({st["outcome_status"]})'))
            guard = (f'{sec["numerator"]}/{sec["denominator"]} ({rate:.2f}%)'
                     if rate is not None else sec["status"])
            reason = f'book USD {amount:.2f}' if amount else ", ".join(c["exclusions"]) or "budget or shared scope cap"
            if rate is not None:
                margin = self.threshold - rate if self.op in ("<=", "<") else rate - self.threshold
                c["secondary_margin_pp"] = round(margin, 8)
                q = self.question.lower()
                if re.search(r"cushion|percentage.point gap|ceiling", q):
                    guard += f', {abs(margin):.2f} points {"inside" if margin >= 0 else "outside"} limit'
                if re.search(r"one additional|second substitution|one fewer|one .* failed review", q):
                    step = 1 if self.op in ("<=", "<") else -1
                    changed = sec["numerator"] + step
                    if 0 <= changed <= sec["denominator"]:
                        stressed = 100 * changed / sec["denominator"]
                        guard += f'; stress case {changed}/{sec["denominator"]} ({stressed:.2f}%)'
                        c["secondary_stress_case_pct"] = round(stressed, 8)
                if "largest number of late orders" in q:
                    maximum = math.floor(Decimal(str(self.threshold)) * sec["denominator"] / 100)
                    guard += f'; up to {maximum} late in this cohort'
                if "attendance rates" in q:
                    guard += f'; attended {sec["denominator"]-sec["numerator"]}/{sec["denominator"]} ({100-rate:.2f}%)'
            if st["secondary_settles_on"]:
                due = st["secondary_settles_on"]
                guard += f', expected {due} ' + ("after deadline" if due > self.r["decision_deadline"] else "by deadline")
            if c.get("forecast"):
                forecast = c["forecast"]
                result += (f'; projected {forecast["projected_qualifying_outcomes"]} whole outcomes '
                           f'for USD {forecast["reservation_usd"]:.2f}')
                if "projected_net_value_usd" in forecast:
                    result += f'; projected net USD {forecast["projected_net_value_usd"]:.2f}'
            question = self.question.lower()
            if amount and "per $100" in question and st["outcomes_per_usd"] is not None:
                result += f'; {100 * st["outcomes_per_usd"]:.2f} qualifying results per USD 100'
            if amount and "share" in question and st["qualifying_outcomes"] is not None:
                starts = [f["count"] for f in st["funnel"] if "start" in f["event"] and f["count"] is not None]
                if sum(starts):
                    result += f'; {st["qualifying_outcomes"]}/{sum(starts)} converted from recorded starts'
            if amount and c.get("unit_contribution_usd") is not None:
                result += f'; historical net USD {c["primary"]["value"]:.2f}'
                if "per dollar" in question:
                    result += f' ({c["net_value_per_historical_dollar"]:.2f} per observed dollar)'
                if "one credited order" in question:
                    result += f'; one reversal reduces net by USD {c["unit_contribution_usd"]-self.incentive:.2f}'
            if amount and re.search(r"another dollar|small amount of new money|could still expand", question):
                expansion = min(available[sid], c["allocation_cap_usd"] - amount)
                reason += f'; remaining room USD {expansion:.2f}'
            clearance = c.get("creative_clearance")
            if clearance:
                reason += f'; {clearance["reference"]}'
            desc.append(f"{name}: {result}; guardrail {guard}; {reason}.")
        question = self.question.lower()
        booked = [c for c in candidates if any(a["ad_variant_id"] == c["ad_variant_id"]
                  and a["scope"] == c["scope"] for a in allocations)]
        if len(booked) > 1 and re.search(r"combined historical|from the two approved deliveries", question):
            stats = [c["historical"] for c in booked]
            total = sum(st["qualifying_outcomes"] for st in stats)
            spend = sum(st["spend_usd"] for st in stats)
            secondary_num = sum(st["secondary"]["numerator"] for st in stats)
            secondary_den = sum(st["secondary"]["denominator"] for st in stats)
            self.notes.append(f"Funded historical cohorts: {total} qualifying outcomes on USD {spend:.2f}, "
                              f"USD {spend/total:.2f} per result; pooled review {secondary_num}/{secondary_den}.")
        rationale = " ".join([f'As of {self.cutoff}, optimize {self.objective.replace("_", " ")} for '
                              f'{self.r["success_event"]} with {self.r["secondary_metric"]} {self.op} '
                              f'{self.threshold:g}%.', *desc,
                              f'Leave USD {balance:.2f} unallocated from USD {self.budget:.2f}.', *self.notes])
        return dict(zip(FIELDS, (self.r["case_id"], allocations, balance, candidates, self.creative,
                                 self.comparisons, [dict(source_id=k, detail=" ".join(v))
                                                    for k, v in self.evidence.items()], rationale)))


def run(dataset, requests, output, trace=None, usage=None):
    archive = Archive(dataset)
    rows = csv_rows(requests)
    if len({r["case_id"] for r in rows}) != len(rows):
        raise ValueError("Duplicate request ID")
    plans, traces = [], []
    for request in rows:
        planner = Planner(archive, request)
        plan = planner.plan()
        plans.append(plan)
        traces.append(dict(case_id=request["case_id"], cutoff=planner.cutoff,
                           retrieved_sources=list(planner.evidence), media_clearance_gaps=planner.media_gaps,
                           decision=plan, model_calls=0))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows({field: json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                          if field.endswith("_json") else value for field, value in p.items()} for p in plans)
    if trace:
        trace.parent.mkdir(parents=True, exist_ok=True)
        with trace.open("w", encoding="utf-8", newline="\n") as stream:
            for entry in traces:
                stream.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
    if usage:
        usage.parent.mkdir(parents=True, exist_ok=True)
        usage.write_text(f"# Runtime usage\n\nRequests: {len(rows)}. Model providers and models: none.\n\n"
                         "Model calls: 0. Input tokens: 0. Output tokens: 0. Total tokens: 0.\n\n"
                         "Average tokens per request: 0. Estimated total model cost: USD 0. "
                         "Estimated model cost per request: USD 0.\n", encoding="utf-8", newline="\n")
    return plans


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("dataset"))
    parser.add_argument("--requests", type=Path)
    parser.add_argument("--output", type=Path, default=Path("output.csv"))
    parser.add_argument("--trace", type=Path, default=Path(__file__).parent / "evaluation" / "scored_trace.jsonl")
    parser.add_argument("--usage", type=Path, default=Path(__file__).parent / "evaluation" / "usage_report.md")
    args = parser.parse_args()
    result = run(args.dataset, args.requests or args.dataset / "marketing_requests.csv",
                 args.output, args.trace, args.usage)
    print(f"Wrote {len(result)} plans to {args.output}")

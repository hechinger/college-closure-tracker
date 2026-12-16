"""Review and publish documented shutdowns spanning multiple federal school IDs."""

from collections import defaultdict
from datetime import date
from hashlib import sha256
from itertools import pairwise
import json
import re
from urllib.parse import urlsplit

MULTISTATE = "Multistate"
REVIEW_WINDOW_DAYS = 30
CHAIN_FIELDS = (
    "chain_action", "chain_member_event_ids", "chain_name", "chain_geography",
    "chain_evidence_url", "chain_enrollment", "chain_enrollment_year",
    "chain_enrollment_measure", "chain_enrollment_source",
)
CHAIN_CONTEXT = ("chain_candidate_id", "chain_candidates", "chain_outcome")
CHAIN_REVIEW_FIELDS = ("chain_proposal",)
CHAIN_RESULT_FIELDS = (
    "chain_closure_id", "chain_counted_event_id", "chain_name", "chain_geography",
    "chain_evidence_url", "chain_enrollment", "chain_enrollment_year",
    "chain_enrollment_measure", "chain_enrollment_source",
)
PUBLIC_CHAIN_FIELDS = (
    "chain_closure_id", "chain_evidence_url", "enrollment_measure",
    "enrollment_source_year", "enrollment_source_url",
)
_OUT_OF_SCOPE = {
    "active", "foreign_location", "location_administrative", "public_career_tech_program",
    "reinstated", "identifier_replacement", "merger_absorption", "system_consolidation",
    "affiliation_or_governance_change", "title_iv_withdrawal",
}


def enrollment_bucket(value: str) -> str:
    if not str(value or "").isdigit():
        return ""
    total = int(value)
    for ceiling, label in ((100, "Under 100"), (500, "100–499"), (1000, "500–999"),
                           (5000, "1,000–4,999"), (10000, "5,000–9,999")):
        if total < ceiling:
            return label
    return "10,000+"


def _flag_cluster(cluster: list[dict], parent: str) -> None:
    if len({r["opeid6"] for r in cluster}) < 2:
        return
    # Include source fingerprints so an old approval cannot silently apply to changed evidence.
    members = [(r["closure_event_id"], r.get("evidence_fingerprint", "")) for r in cluster]
    signature = sha256(json.dumps(members).encode()).hexdigest()[:20]
    candidate = f"ipeds:{parent}:{signature}"
    for row in cluster:
        row["chain_candidate_id"] = candidate


def flag_candidates(events: list[dict], first_year: int, last_year: int) -> None:
    by_parent = defaultdict(list)
    for row in events:
        stamp = row.get("fsa_closed_date_iso", "")
        parent = row.get("ipeds_parent_id", "")
        if (row.get("location_suffix") == "00" and parent and stamp
                and first_year <= int(stamp[:4]) <= last_year
                and row.get("closure_type") not in _OUT_OF_SCOPE
                and row.get("sector") not in {"0", "7"}):
            by_parent[parent].append(row)
    for parent, rows in by_parent.items():
        ordered = sorted(rows, key=lambda r: (r["fsa_closed_date_iso"], r["closure_event_id"]))
        cluster = [ordered[0]]
        for previous, row in pairwise(ordered):
            days = (date.fromisoformat(row["fsa_closed_date_iso"]) -
                    date.fromisoformat(previous["fsa_closed_date_iso"])).days
            if days > REVIEW_WINDOW_DAYS:
                _flag_cluster(cluster, parent)
                cluster = []
            cluster.append(row)
        _flag_cluster(cluster, parent)


def valid_url(value: str) -> bool:
    parts = urlsplit(value)
    return parts.scheme == "https" and bool(parts.hostname)


def chain_decision_error(row: dict) -> str:
    action = row.get("chain_action", "")
    if not action:
        return ""
    if action not in {"group", "keep_separate"} or not row.get("chain_candidate_id") or not row.get("closure_event_id"):
        return "Chain action requires group or keep_separate, a candidate ID and an event ID"
    if not valid_url(row.get("chain_evidence_url", "")):
        return "Chain action requires an HTTPS source"
    if action == "keep_separate":
        return ""
    member_ids = row.get("chain_member_event_ids", "").split()
    if len(set(member_ids)) < 2 or len(set(member_ids)) != len(member_ids) or row["closure_event_id"] not in member_ids:
        return "List at least two distinct event IDs, including the row to publish"
    geography = row.get("chain_geography", "")
    if not row.get("chain_name") or not (geography == MULTISTATE or re.fullmatch(r"[A-Z]{2}", geography)):
        return "Chain grouping requires a public name and a state code or Multistate"
    value = row.get("chain_enrollment", "")
    year = row.get("chain_enrollment_year", "")
    measure = row.get("chain_enrollment_measure", "")
    source = row.get("chain_enrollment_source", "")
    if any((value, year, measure, source)) and not (
        value.isdigit() and int(value) > 0 and year.isdigit() and len(year) == 4
        and measure in {"active_students", "unduplicated_12_month", "sum_of_ipeds_headcounts"}
        and valid_url(source)
    ):
        return "Chain enrollment requires a positive headcount, year, supported measure and HTTPS source"
    return ""


def apply_chain_decisions(events: list[dict], decisions: list[dict], *, strict: bool = True) -> None:
    by_id = {r["closure_event_id"]: r for r in events}
    groups = defaultdict(list)
    for row in events:
        if candidate := row.get("chain_candidate_id"):
            groups[candidate].append(row)
    for group in groups.values():
        members = " ".join(r["closure_event_id"] for r in sorted(group, key=lambda r: r["closure_event_id"]))
        for row in group:
            row["chain_candidates"] = members
            row["chain_outcome"] = "pending"

    # A numeric ownership match also links separately operated schools. Record
    # the documented pilot member IDs explicitly, as a suggestion only.
    pilot = ("fsa:00732900:2016-09-03", "fsa:03071800:2016-09-03", "fsa:10732900:2016-09-03")
    if all(by_id.get(key, {}).get("chain_candidate_id") for key in pilot):
        for key in pilot:
            by_id[key]["chain_proposal"] = "ITT Technical Institute shutdown: " + " ".join(pilot)

    used = set()
    for decision in decisions:
        event_id = decision["closure_event_id"]
        candidate_id = decision["chain_candidate_id"]
        lead = by_id.get(event_id, {})
        if lead.get("chain_candidate_id") != candidate_id:
            message = f"Chain evidence changed for {event_id}. Review the current group before publishing."
            if strict:
                raise ValueError(message)
            if lead:
                lead["chain_outcome"] = "needs_re_review"
            continue
        if decision.get("review_status") == "needs_re_review":
            if strict:
                raise ValueError(f"Confirm the chain decision again before publishing {event_id}")
            lead["chain_outcome"] = "needs_re_review"
            continue
        action = decision["chain_action"]
        if action == "keep_separate":
            if lead["chain_outcome"] != "pending":
                raise ValueError(f"Conflicting chain decisions for {event_id}")
            lead["chain_outcome"] = "keep_separate"
            continue

        member_ids = set(decision["chain_member_event_ids"].split())
        if any(by_id.get(key, {}).get("chain_candidate_id") != candidate_id for key in member_ids):
            raise ValueError(f"Chain members must belong to the reviewed candidate group for {event_id}")
        members = [by_id[key] for key in sorted(member_ids)]
        if (used & member_ids or len({r["opeid6"] for r in members}) < 2
                or any(r["chain_outcome"] != "pending" for r in members)):
            raise ValueError(f"Overlapping or invalid chain approval for {event_id}")
        if any(r is not lead and r.get("publication_decision") == "include_campus" for r in members):
            raise ValueError(f"Review campus-level member decisions before grouping {event_id}")
        if (lead.get("publication_decision") != "include_institution"
                or lead.get("review_required") != "false"
                or lead.get("location_operations_ceased") != "true"
                or lead.get("parent_continued") != "false"):
            raise ValueError(f"Approve the representative as an institution closure before grouping {event_id}")
        geography = decision["chain_geography"]
        states = {r.get("state") for r in members} - {"", None}
        if geography != MULTISTATE and states != {geography}:
            raise ValueError(f"Use Multistate for a chain spanning states: {event_id}")
        if decision.get("chain_enrollment_year", "") > lead["fsa_closed_date_iso"][:4]:
            raise ValueError(f"Chain enrollment year is after the closure: {event_id}")
        used.update(member_ids)
        for row in members:
            row["chain_outcome"] = "counted" if row is lead else "included_in_chain"
            row["chain_closure_id"] = f"chain:{event_id}"
            row["chain_counted_event_id"] = event_id
        for field in CHAIN_FIELDS[2:]:
            lead[field] = decision.get(field, "")

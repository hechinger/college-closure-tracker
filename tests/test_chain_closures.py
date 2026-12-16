"""Regression checks for grouping an approved shutdown without losing source rows."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

from chain_closures import apply_chain_decisions, flag_candidates
from pull_gsheet_overrides import _validate_rows
from push_to_gsheet import (
    _build_by_state_data, _build_by_year_data, _build_overrides_queue,
    _filter_published_rows, _validate_publish_bundle,
)

ITT_EVIDENCE = "https://www.sec.gov/Archives/edgar/data/922475/000092247516000084/form8_k.htm"


def event(opeid, state, *, stamp="2016-09-03", ready=True):
    return {
        "closure_event_id": f"fsa:{opeid}:{stamp}", "opeid8": opeid, "opeid6": opeid[:6],
        "location_suffix": "00", "ipeds_parent_id": "302410", "state": state,
        "fsa_closed_date_iso": stamp, "closed_year": stamp[:4], "closed_date_iso": stamp,
        "review_required": "false" if ready else "true",
        "review_status": "auto_resolved" if ready else "pending",
        "location_operations_ceased": "true" if ready else "unknown",
        "parent_continued": "false" if ready else "unknown",
        "publication_decision": "include_institution" if ready else "",
        "closure_type": "institutional_closure" if ready else "unclassified",
        "enrollment_headcount_total": "254", "enrollment_ipeds_year": "2015",
    }


def test_pending_ownership_cluster_preserves_publication_and_explicit_approval_groups_only_members():
    madison = event("10732900", "WI")
    spokane = event("03071800", "WA")
    indianapolis = event("00732900", "IN", ready=False)
    separately_run = event("00473100", "NH", stamp="2016-09-14")
    unrelated_date = event("00473200", "OH", stamp="2017-09-14")
    events = [madison, spokane, indianapolis, separately_run, unrelated_date]
    flag_candidates(events, 2008, 2026)
    apply_chain_decisions(events, [])
    assert len(_filter_published_rows(events)) == 4
    assert "chain_candidate_id" not in unrelated_date
    queue = _build_overrides_queue(events)
    assert len(queue) == 5
    assert queue[1][queue[0].index("review_status")] == "pending"
    approval, = _validate_rows([{
        "closure_event_id": madison["closure_event_id"], "opeid8": madison["opeid8"],
        "review_status": "resolved", "chain_action": "group",
        "chain_candidate_id": madison["chain_candidate_id"],
        "chain_member_event_ids": " ".join(r["closure_event_id"] for r in events[:3]),
        "chain_name": "ITT Technical Institute", "chain_geography": "Multistate",
        "chain_evidence_url": ITT_EVIDENCE, "chain_enrollment": "29672",
        "chain_enrollment_year": "2016", "chain_enrollment_measure": "active_students",
        "chain_enrollment_source": ITT_EVIDENCE,
    }])[0]
    apply_chain_decisions(events, [approval])
    public = _filter_published_rows(events)
    assert {r["opeid8"] for r in public} == {"10732900", "00473100", "00473200"}
    itt = next(r for r in public if r["state"] == "Multistate")
    assert (itt["enrollment_band"], itt["enrollment_headcount_total"], itt["enrollment_ipeds_year"]) == (
        "10,000+", "29672", "",
    )
    assert spokane["chain_outcome"] == indianapolis["chain_outcome"] == "included_in_chain"
    assert separately_run["chain_outcome"] == "pending"
    by_year, by_state = _build_by_year_data(public), _build_by_state_data(public)
    assert next(row for row in by_state if row[0] == "Multistate")[5] == 1
    _validate_publish_bundle(public, by_year, by_state)


def test_changed_group_blocks_publication_and_keeps_pending_rows_in_weekly_review():
    one, two = event("10732900", "WI"), event("03071800", "WA")
    events = [one, two]
    flag_candidates(events, 2008, 2026)
    old = one["chain_candidate_id"]
    two["evidence_fingerprint"] = "changed"
    flag_candidates(events, 2008, 2026)
    decision = {"closure_event_id": one["closure_event_id"], "chain_candidate_id": old, "chain_action": "group"}
    with pytest.raises(ValueError, match="Chain evidence changed"):
        apply_chain_decisions(events, [decision])
    apply_chain_decisions(events, [decision], strict=False)
    assert one["chain_outcome"] == "needs_re_review"
    assert len(_filter_published_rows(events)) == 2

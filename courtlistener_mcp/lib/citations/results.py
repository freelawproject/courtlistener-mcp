"""The citation tools' JSON results, built from extraction and
verification data."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from courtlistener.async_client.citation_lookup import parse_wait_until
from eyecite.models import CitationBase

from courtlistener_mcp.lib.citations.extraction import (
    ExtractionSummary,
    Resolutions,
    canonical_key,
    citation_type_label,
    count_by_type,
    count_texts,
    display_citation,
    is_slip_key,
    split_resolutions,
)
from courtlistener_mcp.lib.citations.jobs import CitationJob
from courtlistener_mcp.lib.citations.matching import (
    CASE_NAME_MATCH_THRESHOLD,
    auto_resolve_identical_clusters,
    case_name_similarity,
)
from courtlistener_mcp.lib.opinions import describe_opinions

RESUME_TOOL = "resume_citation_analysis"

NO_CITATIONS = "No citations found."

# Citation-lookup API statuses that need nothing beyond the status.
PLAIN_STATUSES = {404: "not_found", 400: "invalid"}

STATUS_NOTES = {
    "not_found": (
        "not_found: no case in CourtListener has this citation; it may be "
        "incorrect."
    ),
    "invalid": "invalid: the citation-lookup API could not parse it.",
    "error": (
        "error: the citation-lookup API returned an unexpected status "
        "(api_status); the citation wasn't checked."
    ),
    "ambiguous": (
        "ambiguous: several cases share this citation; they are listed "
        "under candidates."
    ),
}


def no_citations(notes: list[str] | None = None) -> dict:
    """The citation tools' result for a text without citations."""
    return {
        "counts": {"occurrences": 0},
        "notes": [*(notes or []), NO_CITATIONS],
    }


def cluster_note(
    opinion_id: int, cluster_id: int | None, cluster_opinions: list[dict]
) -> str | None:
    """Name the cluster's other opinions when only its main one was
    analyzed."""
    if len(cluster_opinions) < 2:
        return None
    others = describe_opinions(cluster_opinions[1:])
    return (
        f"Analyzed opinion {opinion_id}, the main opinion of "
        f"{len(cluster_opinions)} in cluster {cluster_id}. Analyze the "
        f"others separately, one call per opinion_id: {others}."
    )


def format_rate_limit_note(detail: Any) -> str:
    """Build a one-line note describing the upstream rate limit.

    Always returns a usable message — when ``wait_until`` can't be
    parsed, falls back to advice without a timestamp.
    """
    target = parse_wait_until(detail)
    base = (
        f"Rate limited by the upstream API. Call `{RESUME_TOOL}` to "
        f"retry; set `wait=true` to have the server sleep through the "
        f"rate-limit window."
    )
    if target is None:
        return base
    seconds = max(0, int((target - datetime.now(UTC)).total_seconds()))
    return (
        f"Rate limited by the upstream API (retry in ~{seconds}s, "
        f"wait_until={target.isoformat()}). Call `{RESUME_TOOL}` "
        f"with `wait=true` to have the server sleep through the window."
    )


def _add_extraction(result: dict, extraction: ExtractionSummary) -> None:
    """Add *extraction*'s statutes and unresolved citations to *result*,
    when it has any."""
    if extraction.statutes:
        result["statutes"] = extraction.statutes
    if extraction.unresolved:
        result["unresolved"] = extraction.unresolved


def extraction_result(
    cites: list[CitationBase], resolutions: Resolutions
) -> dict:
    """``extract_citations``' result with citations grouped by what they
    refer to.

    Each case's ``cited_as`` lists the forms it is cited in other than
    the bare citation, such as short cites and *id.*
    """
    cases = []
    for primary, cite_list in split_resolutions(resolutions)[0]:
        meta = primary.metadata
        case: dict[str, Any] = {
            "citation": display_citation(canonical_key(primary))
        }
        if meta.plaintiff and meta.defendant:
            case["case_name"] = f"{meta.plaintiff} v. {meta.defendant}"
        if meta.year:
            case["year"] = meta.year
        case["references"] = count_by_type(cite_list)
        bare = primary.matched_text()
        others = [c for c in cite_list if c.matched_text() != bare]
        if others:
            case["cited_as"] = count_texts(others)
        cases.append(case)
    extraction = ExtractionSummary.of(cites, resolutions)
    result: dict[str, Any] = {
        "counts": {
            "occurrences": extraction.occurrences,
            "cases": len(cases),
            "statutes": len(extraction.statutes),
            "unresolved": extraction.unresolved_count,
        },
        "cases": cases,
    }
    _add_extraction(result, extraction)
    return result


def listed_citations(cites: list[CitationBase]) -> dict:
    """``extract_citations``' result without resolution: each citation
    as ``[type, matched text]``, in text order."""
    return {
        "counts": {"occurrences": len(cites)},
        "citations": [
            [citation_type_label(c), c.matched_text()] for c in cites
        ],
    }


def _found(entry: dict, cluster: dict, input_case_name: str | None) -> None:
    """Add a FOUND cluster's fields to *entry*, with the text's case name
    when it differs significantly from the cluster's."""
    name = cluster.get("case_name")
    own = "".join(entry["citation"].split())
    fields = {
        "case_name": name,
        "date_filed": cluster.get("date_filed"),
        "cluster_id": cluster.get("cluster_id"),
        "citation_count": cluster.get("citation_count"),
        "parallel_citations": [
            c
            for c in cluster.get("citations", [])
            if "".join(c.split()) != own
        ],
    }
    entry.update({k: v for k, v in fields.items() if v not in (None, "", [])})
    if input_case_name and name:
        similarity = case_name_similarity(input_case_name, name)
        if similarity < CASE_NAME_MATCH_THRESHOLD:
            entry["name_in_text"] = input_case_name
            entry["name_similarity"] = round(similarity, 2)


def _candidate(cluster: dict) -> dict:
    fields = {
        "case_name": cluster.get("case_name"),
        "cluster_id": cluster.get("cluster_id"),
        "date_filed": cluster.get("date_filed"),
        "citation_count": cluster.get("citation_count"),
    }
    return {k: v for k, v in fields.items() if v not in (None, "")}


def _add_status(
    entry: dict, result: dict, input_case_name: str | None
) -> None:
    """Add a citation-lookup result's status, and what it matched, to
    *entry*."""
    status = result.get("status")
    clusters = result.get("clusters", [])
    if status == 200:
        entry["status"] = "found"
        if clusters:
            _found(entry, clusters[0], input_case_name)
    elif status == 300:
        resolved = auto_resolve_identical_clusters(clusters)
        if resolved is None:
            entry["status"] = "ambiguous"
            entry["candidates"] = [_candidate(c) for c in clusters]
            return
        entry["status"] = "found"
        _found(entry, resolved, input_case_name)
        entry["auto_resolved_from"] = [
            c.get("cluster_id")
            for c in clusters
            if c is not resolved and c.get("cluster_id") is not None
        ]
    elif status in PLAIN_STATUSES:
        entry["status"] = PLAIN_STATUSES[status]
    elif status is None:
        entry["status"] = "unresolvable"
        entry["reason"] = (
            result.get("error_message") or "citation not recognized by API"
        )
    else:
        entry["status"] = "error"
        entry["api_status"] = status


def verification_entry(
    key: str,
    result: dict | None,
    references: dict[str, int],
    input_case_name: str | None = None,
) -> dict:
    """One case citation's entry: its status, what it matched and how
    often the text references it, by type. A ``None`` result is pending.
    A slip opinion's entry has the case name the text gives as
    ``name_in_text``, since the API can't look it up.

    An AMBIGUOUS result whose candidate clusters all share one
    normalized name is auto-resolved to the most-cited cluster,
    tie-breaking on earliest ``date_filed``.
    """
    entry: dict[str, Any] = {"citation": display_citation(key)}
    if is_slip_key(key) and input_case_name:
        entry["name_in_text"] = input_case_name
    if result is None:
        entry["status"] = "pending"
    else:
        _add_status(entry, result, input_case_name)
    entry["references"] = references
    return entry


def _entries(job: CitationJob, keys: list[str]) -> list[dict]:
    """The verification entries for *keys*, from *job*."""
    return [
        verification_entry(
            key,
            job.verified.get(key),
            job.references(key),
            job.input_case_names.get(key),
        )
        for key in keys
    ]


def case_notes(cases: list[dict]) -> list[str]:
    """Notes explaining the statuses and flags that appear in *cases*."""
    statuses = {case["status"] for case in cases}
    notes = [
        note for status, note in STATUS_NOTES.items() if status in statuses
    ]
    if any("auto_resolved_from" in case for case in cases):
        notes.append(
            "auto_resolved_from: several cases share this citation and "
            "name; the most-cited is shown, with the others' cluster ids."
        )
    mismatches = sum(1 for case in cases if "name_similarity" in case)
    if mismatches:
        notes.append(
            f"WARNING: {mismatches} citation(s) matched by reporter but "
            "the case name in the text (name_in_text) differs "
            "significantly from the matched case's (name_similarity "
            f"below {CASE_NAME_MATCH_THRESHOLD}). Possible hallucinated "
            "citations."
        )
    if any("cluster_id" in case or "candidates" in case for case in cases):
        notes.append(
            "A case's CourtListener page is https://www.courtlistener.com"
            "/opinion/<cluster_id>/<slug>/; any slug of letters, digits and "
            "hyphens works, such as x."
        )
    return notes


def pending_note(job_id: str, pending: int) -> str:
    return (
        f"{pending} citation(s) still pending: call "
        f'{RESUME_TOOL} with job_id="{job_id}".'
    )


def analysis_result(
    job_id: str,
    job: CitationJob,
    extraction: ExtractionSummary,
    notes: list[str] | None = None,
) -> dict:
    """``analyze_citations``' result, with *notes* after its own."""
    cases = _entries(job, job.unique_citations)
    all_notes = case_notes(cases)
    if job.pending:
        all_notes.append(pending_note(job_id, len(job.pending)))
    all_notes.extend(notes or [])
    result: dict[str, Any] = {
        "job_id": job_id,
        "counts": {
            "occurrences": extraction.occurrences,
            "case_citations": len(job.unique_citations),
            "clusters": len(
                {case["cluster_id"] for case in cases if "cluster_id" in case}
            ),
            "verified": len(job.verified),
            "pending": len(job.pending),
            "statutes": len(extraction.statutes),
            "unresolved": extraction.unresolved_count,
        },
    }
    if all_notes:
        result["notes"] = all_notes
    result["cases"] = cases
    _add_extraction(result, extraction)
    return result


def resume_result(
    job_id: str,
    job: CitationJob,
    newly_verified: set[str],
    notes: list[str] | None = None,
) -> dict:
    """``resume_citation_analysis``' result: progress and the citations
    this call verified, with *notes* after its own."""
    cases = _entries(
        job, [key for key in job.unique_citations if key in newly_verified]
    )
    all_notes = case_notes(cases)
    if job.pending:
        if not newly_verified:
            all_notes.append(
                "No new citations verified in this batch (may still be "
                "rate-limited)."
            )
        all_notes.append(pending_note(job_id, len(job.pending)))
    else:
        all_notes.append("All citations verified.")
    all_notes.extend(notes or [])
    return {
        "job_id": job_id,
        "counts": {
            "case_citations": len(job.unique_citations),
            "verified": len(job.verified),
            "pending": len(job.pending),
        },
        "notes": all_notes,
        "cases": cases,
    }

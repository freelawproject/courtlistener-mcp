"""Citation analysis end to end: extract citations with eyecite, verify
them against CourtListener in batches, keep the job in the session for
resuming, and build the results."""

from __future__ import annotations

from courtlistener import AsyncCourtListener

from courtlistener_mcp.lib.citations.extraction import (
    ExtractionSummary,
    find_citations,
)
from courtlistener_mcp.lib.citations.jobs import CitationJob
from courtlistener_mcp.lib.citations.results import (
    analysis_result,
    extraction_result,
    format_rate_limit_note,
    listed_citations,
    no_citations,
    resume_result,
)
from courtlistener_mcp.session import get_session, make_id

MAX_TEXT_LENGTH = 1_000_000


async def extract_citations(text: str, resolve: bool = True) -> dict:
    """List the citations in *text*, grouped by what they refer to when
    *resolve* is true. Runs locally, with no API calls."""
    cites, resolutions = await find_citations(text, resolve=resolve)
    if not cites:
        return no_citations()
    if resolve:
        return extraction_result(cites, resolutions)
    return listed_citations(cites)


async def analyze_text(
    text: str,
    client: AsyncCourtListener,
    *,
    notes: list[str] | None = None,
    markup: bool = False,
) -> dict:
    """Analyze the citations in *text*: verify the first batch, store the
    job for ``resume_citation_analysis``, and build the result, adding
    *notes* to its own. *markup* means *text* is HTML or XML."""
    notes = list(notes or [])
    cites, resolutions = await find_citations(text, markup=markup)
    if not cites:
        return no_citations(notes)

    job = CitationJob.from_resolutions(resolutions, cites)
    rate_limit_detail = await job.verify_next_batch(client)

    analysis_id = make_id()
    await get_session().store_citation_analysis(analysis_id, job.to_dict())

    if rate_limit_detail is not None:
        notes.append(format_rate_limit_note(rate_limit_detail))
    extraction = ExtractionSummary.of(cites, resolutions)
    return analysis_result(analysis_id, job, extraction, notes)


async def resume_analysis(
    job_id: str, client: AsyncCourtListener, *, wait: bool = False
) -> dict | None:
    """Verify the next batch of a stored analysis and report what changed.

    Returns None when the session has no job with this id.
    """
    stored = await get_session().get_citation_analysis(job_id)
    if stored is None:
        return None
    job = CitationJob.from_dict(stored)

    if not job.pending:
        return resume_result(job_id, job, set())

    previously_verified = set(job.verified)
    rate_limit_detail = await job.verify_next_batch(
        client, retry_on_rate_limit=wait
    )
    if rate_limit_detail is not None:
        note = format_rate_limit_note(rate_limit_detail)
        return resume_result(job_id, job, set(), [note])
    newly_verified = set(job.verified) - previously_verified

    await get_session().store_citation_analysis(job_id, job.to_dict())

    return resume_result(job_id, job, newly_verified)

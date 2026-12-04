"""The state of a citation analysis, kept between verification batches,
and the sending of each batch to the citation-lookup API."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, fields
from typing import Any

from courtlistener import AsyncCourtListener
from courtlistener.exceptions import CourtListenerAPIError
from eyecite.models import CitationBase

from courtlistener_mcp.lib.citations.extraction import (
    Resolutions,
    canonical_key,
    citation_type_label,
    input_case_name,
    is_slip_key,
    parallel_links,
    split_resolutions,
)

# Delimiter used between citations in the compact string sent to the
# citation-lookup API.  Semicolon-space is a natural Bluebook list
# separator that eyecite reliably parses without cleanup.
CITATION_DELIMITER = "; "

# Maximum citations per API request before 429 throttling.
MAX_CITATIONS_PER_REQUEST = 250


def build_compact_string(unique_citations: list[str]) -> str:
    """Join unique citation strings with our delimiter for the API."""
    return CITATION_DELIMITER.join(unique_citations)


def summarize_cluster(cluster: dict) -> dict:
    """Keep the cluster fields the analysis output uses."""
    return {
        "cluster_id": cluster.get("id"),
        "case_name": cluster.get("case_name"),
        "date_filed": cluster.get("date_filed"),
        "citation_count": cluster.get("citation_count"),
        "citations": [
            f"{c['volume']} {c['reporter']} {c['page']}"
            for c in cluster.get("citations", [])
            if c.get("volume") and c.get("reporter") and c.get("page")
        ],
    }


def unresolvable_result(key: str, error_message: str) -> dict:
    """A verification result for a citation the API can't resolve."""
    return {
        "status": None,
        "citation": key,
        "clusters": [],
        "error_message": error_message,
    }


def slip_reason(name: str | None) -> str:
    """Why a slip opinion cited without a page is unresolvable."""
    reason = "Slip opinion citation without page number"
    if name:
        reason += "; search for it by name_in_text"
    return reason


@dataclass
class CitationJob:
    """A citation analysis: what was found and how far verification got.

    ``analyze_citations`` builds one, verifies the first batch and stores
    it in the session; ``resume_citation_analysis`` loads it to verify
    the next batch. Every field is keyed by a unique citation string
    (``volume reporter page``):

    * ``unique_citations``: the case citations to verify, in text order.
    * ``resource_refs``: how often each is referenced in the text, by
      citation type (``{"full": 1, "short": 3}``).
    * ``input_case_names``: the case name the text gives, when it has one.
    * ``verified``: the summarized citation-lookup result for each
      citation verified so far.
    * ``pending``: the citations still to send to the API.
    * ``parallel_links``: pairs of citations the text gives together
      for one case, such as two reporters' citations.
    """

    unique_citations: list[str] = field(default_factory=list)
    resource_refs: dict[str, dict[str, int]] = field(default_factory=dict)
    input_case_names: dict[str, str] = field(default_factory=dict)
    verified: dict[str, dict] = field(default_factory=dict)
    pending: list[str] = field(default_factory=list)
    parallel_links: list[list[str]] = field(default_factory=list)

    @classmethod
    def from_resolutions(
        cls,
        resolutions: Resolutions,
        cites: list[CitationBase] | None = None,
    ) -> CitationJob:
        """Start a job from eyecite's resolved citations.

        Eyecite can resolve one citation string to several resources
        (e.g. when the text gives it different case names); their
        references are added together. Slip opinion citations without a
        page number (keys like ``"586 U. S. None, Smith v. Jones"``) are
        kept apart by case name, and can't be resolved by the API, so
        they are marked unresolvable up front instead of being sent.
        *cites*, the citations in text order, give the parallel links.
        """
        job = cls()
        refs: dict[str, Counter[str]] = {}
        for primary, cite_list in split_resolutions(resolutions)[0]:
            key = canonical_key(primary)
            if key not in refs:
                refs[key] = Counter()
                job.unique_citations.append(key)
                name = input_case_name(primary)
                if name:
                    job.input_case_names[key] = name
                if is_slip_key(key):
                    job.verified[key] = unresolvable_result(
                        key, slip_reason(name)
                    )
                else:
                    job.pending.append(key)
            refs[key].update(citation_type_label(c) for c in cite_list)
        job.resource_refs = {key: dict(c) for key, c in refs.items()}
        job.parallel_links = [
            link
            for link in parallel_links(cites or [])
            if all(key in refs for key in link)
        ]
        return job

    @classmethod
    def from_dict(cls, data: dict) -> CitationJob:
        """Load a job stored with ``to_dict``; missing fields default."""
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in names})

    def to_dict(self) -> dict:
        """The job as JSON-ready data for the session store.

        Not a deep copy: the session encodes it straight away.
        """
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def next_batch(self) -> list[str]:
        """The pending citations to send in the next API request."""
        return self.pending[:MAX_CITATIONS_PER_REQUEST]

    def references(self, key: str) -> dict[str, int]:
        """How often *key* is referenced in the text, by citation type."""
        return self.resource_refs.get(key, {})

    async def verify_next_batch(
        self, client: AsyncCourtListener, *, retry_on_rate_limit: bool = False
    ) -> Any:
        """Send the next batch to the citation-lookup API and record the
        results.

        Returns the rate-limit detail when the API throttled the whole
        request (the batch stays pending), otherwise None.
        """
        batch = self.next_batch()
        if not batch:
            return None
        try:
            results = await client.citation_lookup.lookup_text(
                build_compact_string(batch),
                retry_on_rate_limit=retry_on_rate_limit,
            )
        except CourtListenerAPIError as e:
            if e.status_code != 429:
                raise
            return e.detail
        self.record_results(results, batch)
        return None

    def record_results(self, results: list[dict], batch: list[str]) -> None:
        """Record the API's results for *batch*.

        Each API result is matched back to the batch citation it belongs
        to by its citation text, exactly or ignoring case and surrounding
        whitespace. Results with status 429 are left in pending for
        later retry.

        After processing all results, any batch citations that received
        no API result at all are marked as unresolvable and removed from
        pending. Without this sweep, citations the API doesn't recognize
        (e.g. slip opinion cites like "586 U. S. ___") would stay in
        pending forever, causing resume_citation_analysis to loop
        infinitely.
        """
        exact = set(batch)
        normalized: dict[str, str] = {}
        for key in batch:
            normalized.setdefault(key.strip().lower(), key)
        rate_limited: set[str] = set()

        for result in results:
            citation_text = result.get("citation", "")
            if citation_text in exact:
                key = citation_text
            else:
                key = normalized.get(citation_text.strip().lower())
            if key is None:
                continue
            status = result.get("status")
            if status == 429:
                rate_limited.add(key)
                continue
            self.verified[key] = {
                "status": status,
                "citation": citation_text,
                "clusters": [
                    summarize_cluster(cluster)
                    for cluster in result.get("clusters", [])
                ],
                "error_message": result.get("error_message"),
            }

        for key in batch:
            if key not in self.verified and key not in rate_limited:
                self.verified[key] = unresolvable_result(
                    key, "No result returned by API"
                )
        self.pending = [
            key for key in self.pending if key not in self.verified
        ]

"""Unit tests for CitationJob, the stored state of a citation analysis."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from courtlistener.exceptions import CourtListenerAPIError
from eyecite import get_citations, resolve_citations

from courtlistener_mcp.lib.citations.jobs import (
    MAX_CITATIONS_PER_REQUEST,
    CitationJob,
    unresolvable_result,
)
from courtlistener_mcp.lib.citations.results import verification_entry
from courtlistener_mcp.session import InMemorySession, get_session, set_session
from courtlistener_mcp.tools.analyze_citations import AnalyzeCitationsTool
from courtlistener_mcp.tools.resume_citation_analysis import (
    ResumeCitationAnalysisTool,
)

TEXT = (
    "See Brown v. Board of Education, 347 U.S. 483 (1954). "
    "Brown, 347 U.S. at 495. Id. at 496. "
    "Also Gideon v. Wainwright, 372 U.S. 335 (1963)."
)


def job_from(text: str) -> CitationJob:
    return CitationJob.from_resolutions(resolve_citations(get_citations(text)))


class TestFromResolutions:
    def test_collects_unique_case_citations_in_order(self):
        job = job_from(TEXT)
        assert job.unique_citations == ["347 U.S. 483", "372 U.S. 335"]
        assert job.pending == ["347 U.S. 483", "372 U.S. 335"]
        assert job.verified == {}

    def test_counts_references_by_type(self):
        job = job_from(TEXT)
        assert job.references("347 U.S. 483") == {
            "full": 1,
            "short": 1,
            "id.": 1,
        }

    def test_adds_up_references_from_resources_sharing_a_key(self):
        job = job_from("597 U. S. ___ (2022). See also 597 U. S. ___ (2022).")
        assert job.unique_citations == ["597 U. S. None"]
        assert job.references("597 U. S. None") == {"full": 2}

    def test_slip_opinions_in_one_volume_are_kept_apart_by_name(self):
        job = job_from(
            "See Smith v. Jones, 597 U. S. ___ (2022). The court also held, "
            "in Doe v. Roe, 597 U. S. ___ (2022), that it was so."
        )
        assert job.unique_citations == [
            "597 U. S. None, Smith v. Jones",
            "597 U. S. None, Doe v. Roe",
        ]
        assert job.input_case_names["597 U. S. None, Doe v. Roe"] == (
            "Doe v. Roe"
        )
        assert job.pending == []
        assert len(job.verified) == 2

    def test_keeps_the_input_case_name(self):
        job = job_from(TEXT)
        assert job.input_case_names["347 U.S. 483"] == (
            "Brown v. Board of Education"
        )

    def test_a_name_wrapped_across_lines_is_one_key(self):
        job = job_from(
            "The Court in Pistol Assn.,\nInc. v. Bruen, 597 U. S. ___ "
            "(2022), said so. Later, the Court in Pistol Assn., Inc. v. "
            "Bruen, 597 U. S. ___ (2022), said more."
        )
        key = "597 U. S. None, Pistol Assn., Inc. v. Bruen"
        assert job.unique_citations == [key]
        assert job.references(key) == {"full": 2}
        assert job.verified[key]["error_message"] == (
            "Slip opinion citation without page number; search for it by "
            "name_in_text"
        )

    def test_unnamed_slip_opinion_has_no_search_hint(self):
        job = job_from("See 586 U. S. ___ (2019).")
        assert job.verified["586 U. S. None"]["error_message"] == (
            "Slip opinion citation without page number"
        )

    def test_slip_opinion_without_page_is_unresolvable_up_front(self):
        job = job_from("Smith v. Jones, 586 U. S. ___ (2019).")
        [key] = job.unique_citations
        assert key == "586 U. S. None, Smith v. Jones"
        assert job.pending == []
        assert job.verified[key]["status"] is None


class TestRecordResults:
    def test_found_result_is_summarized_and_leaves_pending(self):
        job = CitationJob(unique_citations=["1 U.S. 1"], pending=["1 U.S. 1"])
        job.record_results(
            [
                {
                    "citation": "1 U.S. 1",
                    "status": 200,
                    "clusters": [
                        {
                            "id": 7,
                            "case_name": "A v. B",
                            "date_filed": "1800-01-01",
                            "citation_count": 3,
                            "docket": 9,
                            "citations": [
                                {"volume": 1, "reporter": "U.S.", "page": 1},
                                {
                                    "volume": 2,
                                    "reporter": "L. Ed.",
                                    "page": None,
                                },
                            ],
                        }
                    ],
                }
            ],
            ["1 U.S. 1"],
        )
        assert job.pending == []
        assert job.verified["1 U.S. 1"]["clusters"] == [
            {
                "cluster_id": 7,
                "case_name": "A v. B",
                "date_filed": "1800-01-01",
                "citation_count": 3,
                "citations": ["1 U.S. 1"],
            }
        ]

    def test_matches_results_case_insensitively(self):
        job = CitationJob(unique_citations=["1 U.S. 1"], pending=["1 U.S. 1"])
        job.record_results(
            [{"citation": "1 u.s. 1", "status": 404, "clusters": []}],
            ["1 U.S. 1"],
        )
        assert job.verified["1 U.S. 1"]["status"] == 404

    def test_matches_results_ignoring_surrounding_whitespace(self):
        job = CitationJob(unique_citations=["1 U.S. 1"], pending=["1 U.S. 1"])
        job.record_results(
            [{"citation": " 1 U.S. 1 ", "status": 404, "clusters": []}],
            ["1 U.S. 1"],
        )
        assert job.verified["1 U.S. 1"]["status"] == 404

    def test_first_batch_citation_wins_a_case_insensitive_match(self):
        batch = ["1 U.S. 1", "1 u.s. 1"]
        job = CitationJob(unique_citations=batch, pending=list(batch))
        job.record_results(
            [{"citation": "1 U.s. 1", "status": 404, "clusters": []}], batch
        )
        assert job.verified["1 U.S. 1"]["status"] == 404
        assert job.verified["1 u.s. 1"]["status"] is None

    def test_exact_match_takes_precedence(self):
        batch = ["1 U.S. 1", "1 u.s. 1"]
        job = CitationJob(unique_citations=batch, pending=list(batch))
        job.record_results(
            [{"citation": "1 u.s. 1", "status": 404, "clusters": []}], batch
        )
        assert job.verified["1 u.s. 1"]["status"] == 404
        assert job.verified["1 U.S. 1"]["status"] is None

    def test_rate_limited_citation_stays_pending(self):
        job = CitationJob(unique_citations=["1 U.S. 1"], pending=["1 U.S. 1"])
        job.record_results(
            [{"citation": "1 U.S. 1", "status": 429}], ["1 U.S. 1"]
        )
        assert job.pending == ["1 U.S. 1"]
        assert job.verified == {}

    def test_citation_without_a_result_becomes_unresolvable(self):
        job = CitationJob(unique_citations=["1 U.S. 1"], pending=["1 U.S. 1"])
        job.record_results([], ["1 U.S. 1"])
        assert job.pending == []
        assert job.verified["1 U.S. 1"]["error_message"] == (
            "No result returned by API"
        )


class TestStorage:
    def test_round_trips_through_json(self):
        job = job_from(TEXT)
        stored = json.loads(json.dumps(job.to_dict()))
        assert CitationJob.from_dict(stored) == job

    def test_loads_a_job_stored_with_one_key_per_slip_volume(self):
        key = "597 U. S. None"
        job = CitationJob.from_dict(
            {
                "unique_citations": [key],
                "resource_refs": {key: {"full": 3}},
                "input_case_names": {key: "Smith v. Jones"},
                "verified": {
                    key: unresolvable_result(
                        key, "Slip opinion citation without page number"
                    )
                },
                "pending": [],
            }
        )
        assert verification_entry(
            key,
            job.verified[key],
            job.references(key),
            job.input_case_names.get(key),
        ) == {
            "citation": "597 U. S. ___",
            "name_in_text": "Smith v. Jones",
            "status": "unresolvable",
            "reason": "Slip opinion citation without page number",
            "references": {"full": 3},
        }


class TestVerifyNextBatch:
    def client(self, **lookup) -> MagicMock:
        client = MagicMock()
        client.citation_lookup.lookup_text = AsyncMock(**lookup)
        return client

    def test_passes_retry_on_rate_limit_to_the_client(self):
        client = self.client(return_value=[])
        job = CitationJob(unique_citations=["1 U.S. 1"], pending=["1 U.S. 1"])
        asyncio.run(job.verify_next_batch(client, retry_on_rate_limit=True))
        client.citation_lookup.lookup_text.assert_awaited_once_with(
            "1 U.S. 1", retry_on_rate_limit=True
        )

    def test_makes_no_request_when_nothing_is_pending(self):
        client = self.client(return_value=[])
        assert asyncio.run(CitationJob().verify_next_batch(client)) is None
        client.citation_lookup.lookup_text.assert_not_awaited()

    def test_other_api_errors_are_raised(self):
        error = CourtListenerAPIError(500, {}, MagicMock())
        client = self.client(side_effect=error)
        job = CitationJob(unique_citations=["1 U.S. 1"], pending=["1 U.S. 1"])
        with pytest.raises(CourtListenerAPIError):
            asyncio.run(job.verify_next_batch(client))
        assert job.pending == ["1 U.S. 1"]


def test_next_batch_is_capped():
    keys = [f"{i} U.S. 1" for i in range(MAX_CITATIONS_PER_REQUEST + 5)]
    job = CitationJob(unique_citations=keys, pending=list(keys))
    assert job.next_batch() == keys[:MAX_CITATIONS_PER_REQUEST]


class TestAnalyzeThenResume:
    """The job analyze_citations stores is the one resume picks up."""

    @pytest.fixture(autouse=True)
    def in_memory_session(self, monkeypatch):
        # The session is keyed by the user's credential.
        monkeypatch.setenv("COURTLISTENER_API_TOKEN", "test-token")
        set_session(InMemorySession())
        yield
        set_session(None)

    def test_rate_limited_resume_says_so(self):
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.citation_lookup.lookup_text = AsyncMock(
            side_effect=CourtListenerAPIError(429, {}, MagicMock())
        )
        with (
            patch.object(
                AnalyzeCitationsTool, "get_client", return_value=client
            ),
            patch.object(
                ResumeCitationAnalysisTool, "get_client", return_value=client
            ),
        ):
            first = asyncio.run(AnalyzeCitationsTool().call({"text": TEXT}))
            resumed = asyncio.run(
                ResumeCitationAnalysisTool().call({"job_id": first["job_id"]})
            )
        assert resumed["cases"] == []
        assert resumed["counts"]["pending"] == 2
        assert "Rate limited" in resumed["notes"][-1]

    def test_resume_with_wait_lets_the_client_retry(self):
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.citation_lookup.lookup_text = AsyncMock(
            side_effect=CourtListenerAPIError(429, {}, MagicMock())
        )
        with (
            patch.object(
                AnalyzeCitationsTool, "get_client", return_value=client
            ),
            patch.object(
                ResumeCitationAnalysisTool, "get_client", return_value=client
            ),
        ):
            first = asyncio.run(AnalyzeCitationsTool().call({"text": TEXT}))
            asyncio.run(
                ResumeCitationAnalysisTool().call(
                    {"job_id": first["job_id"], "wait": True}
                )
            )
        calls = client.citation_lookup.lookup_text.await_args_list
        assert [c.kwargs["retry_on_rate_limit"] for c in calls] == [
            False,
            True,
        ]

    def test_rate_limited_analysis_resumes_from_the_stored_job(self):
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.citation_lookup.lookup_text = AsyncMock(
            side_effect=[
                CourtListenerAPIError(429, {}, MagicMock()),
                [
                    {"citation": "347 U.S. 483", "status": 404},
                    {"citation": "372 U.S. 335", "status": 404},
                ],
            ]
        )
        with (
            patch.object(
                AnalyzeCitationsTool, "get_client", return_value=client
            ),
            patch.object(
                ResumeCitationAnalysisTool, "get_client", return_value=client
            ),
        ):
            first = asyncio.run(AnalyzeCitationsTool().call({"text": TEXT}))
            job_id = first["job_id"]
            assert first["counts"]["verified"] == 0
            assert first["counts"]["case_citations"] == 2
            assert "Rate limited" in first["notes"][-1]

            resumed = asyncio.run(
                ResumeCitationAnalysisTool().call({"job_id": job_id})
            )
        assert resumed["counts"]["verified"] == 2
        assert resumed["counts"]["pending"] == 0
        assert len(resumed["cases"]) == 2
        assert sum(resumed["cases"][0]["references"].values()) == 3
        stored = asyncio.run(get_session().get_citation_analysis(job_id))
        assert CitationJob.from_dict(stored).pending == []


def test_from_dict_ignores_unknown_keys():
    """A job stored by a newer version still loads after a rollback."""
    job = CitationJob.from_dict(
        {"unique_citations": ["1 U.S. 1"], "pending": [], "added_later": 1}
    )
    assert job == CitationJob(unique_citations=["1 U.S. 1"])


class TestMultipleBatches:
    """More than one request's worth of citations, with a per-citation
    429 inside a batch."""

    @pytest.fixture(autouse=True)
    def in_memory_session(self, monkeypatch):
        monkeypatch.setenv("COURTLISTENER_API_TOKEN", "test-token")
        set_session(InMemorySession())
        yield
        set_session(None)

    def test_resumes_until_every_citation_is_verified(self):
        count = MAX_CITATIONS_PER_REQUEST + 10
        text = " ".join(
            f"Case{i} v. Other{i}, {i + 1} U.S. 1 (1950)."
            for i in range(count)
        )
        throttled = {"5 U.S. 1"}
        sent: list[list[str]] = []

        async def lookup_text(compact, **kwargs):
            batch = compact.split("; ")
            sent.append(batch)
            results = []
            for key in batch:
                if key in throttled:
                    throttled.discard(key)
                    results.append({"citation": key, "status": 429})
                else:
                    results.append(
                        {"citation": key, "status": 404, "clusters": []}
                    )
            return results

        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.citation_lookup.lookup_text = lookup_text
        with (
            patch.object(
                AnalyzeCitationsTool, "get_client", return_value=client
            ),
            patch.object(
                ResumeCitationAnalysisTool, "get_client", return_value=client
            ),
        ):
            first = asyncio.run(AnalyzeCitationsTool().call({"text": text}))
            job_id = first["job_id"]
            assert first["counts"]["verified"] == MAX_CITATIONS_PER_REQUEST - 1
            assert first["counts"]["case_citations"] == count
            second = asyncio.run(
                ResumeCitationAnalysisTool().call({"job_id": job_id})
            )
            again = asyncio.run(
                ResumeCitationAnalysisTool().call({"job_id": job_id})
            )
        assert [len(batch) for batch in sent] == [
            MAX_CITATIONS_PER_REQUEST,
            11,
        ]
        assert sent[1][0] == "5 U.S. 1"
        assert second["counts"]["verified"] == count
        assert second["notes"][-1] == "All citations verified."
        assert again == {
            "job_id": job_id,
            "counts": {
                "case_citations": count,
                "verified": count,
                "pending": 0,
            },
            "notes": ["All citations verified."],
            "cases": [],
        }

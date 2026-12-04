"""Unit tests for citation analysis helpers."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from eyecite import get_citations, resolve_citations

from courtlistener_mcp.lib.citations.extraction import (
    ExtractionSummary,
    display_citation,
    find_citations,
    is_slip_key,
)
from courtlistener_mcp.lib.citations.jobs import CitationJob
from courtlistener_mcp.lib.citations.matching import (
    CASE_NAME_MATCH_THRESHOLD,
    auto_resolve_identical_clusters,
    case_name_similarity,
    normalize_case_name,
)
from courtlistener_mcp.lib.citations.results import (
    analysis_result,
    extraction_result,
    listed_citations,
    resume_result,
    verification_entry,
)


class TestNormalizeCaseName:
    def test_lowercases_and_strips_punctuation(self):
        assert normalize_case_name("Brown v. Board") == "brown v board"

    def test_collapses_vs_variants(self):
        assert normalize_case_name("Brown vs. Board") == "brown v board"
        assert normalize_case_name("Brown versus Board") == "brown v board"
        assert normalize_case_name("Brown VS Board") == "brown v board"

    def test_empty_and_none_return_empty_string(self):
        assert normalize_case_name(None) == ""
        assert normalize_case_name("") == ""
        assert normalize_case_name("   ") == ""


class TestCaseNameSimilarity:
    def test_identical_names_score_one(self):
        assert (
            case_name_similarity(
                "Gideon v. Wainwright", "Gideon v. Wainwright"
            )
            == 1.0
        )

    def test_short_form_subset_scores_one(self):
        # Common real-world case: input uses short form, canonical is full.
        assert (
            case_name_similarity(
                "Brown v. Board", "Brown v. Board of Education"
            )
            == 1.0
        )

    def test_hallucinated_name_scores_low(self):
        # Issue #122 reproducer.
        score = case_name_similarity(
            "Case0 v. Other0", "United States v. Agurs"
        )
        assert score < CASE_NAME_MATCH_THRESHOLD

    def test_unrelated_names_score_low(self):
        assert (
            case_name_similarity("Roe v. Wade", "Doe v. Bolton")
            < CASE_NAME_MATCH_THRESHOLD
        )

    def test_empty_input_scores_zero(self):
        assert case_name_similarity(None, "Brown v. Board") == 0.0
        assert case_name_similarity("Brown v. Board", "") == 0.0

    def test_generic_prosecutor_prefix_does_not_inflate(self):
        # "United States v. X" is common; the shared "United States v."
        # prefix must not mask a different defendant.
        score = case_name_similarity(
            "United States v. Agurs", "United States v. Morrison"
        )
        assert score < CASE_NAME_MATCH_THRESHOLD

    def test_state_prefix_does_not_inflate(self):
        score = case_name_similarity("State v. Smith", "State v. Jones")
        assert score < CASE_NAME_MATCH_THRESHOLD

    def test_same_generic_prosecutor_still_matches_on_defendant(self):
        assert (
            case_name_similarity(
                "United States v. Agurs", "United States v. Agurs"
            )
            == 1.0
        )

    def test_typo_tolerance_preserved(self):
        # Single-char typo in defendant must not trip the warning.
        assert (
            case_name_similarity("Smith v. Jones", "Smith v. Jone")
            >= CASE_NAME_MATCH_THRESHOLD
        )


class TestVerificationEntryFound:
    def test_found_with_matching_name_has_no_name_in_text(self):
        result = {
            "status": 200,
            "clusters": [
                {
                    "cluster_id": 42,
                    "case_name": "Brown v. Board of Education",
                    "date_filed": "1954-05-17",
                    "citation_count": 999,
                    "absolute_url": "/opinion/42/brown/",
                    "citations": ["347 U. S. 483", "74 S. Ct. 686"],
                }
            ],
        }
        entry = verification_entry(
            "347 U.S. 483",
            result,
            {"full": 1, "short": 2},
            input_case_name="Brown v. Board",
        )
        assert entry == {
            "citation": "347 U.S. 483",
            "status": "found",
            "case_name": "Brown v. Board of Education",
            "date_filed": "1954-05-17",
            "cluster_id": 42,
            "citation_count": 999,
            "parallel_citations": ["74 S. Ct. 686"],
            "references": {"full": 1, "short": 2},
        }

    def test_found_with_hallucinated_name_gives_name_in_text(self):
        result = {
            "status": 200,
            "clusters": [
                {
                    "cluster_id": 555,
                    "case_name": "United States v. Agurs",
                    "date_filed": "1976-06-24",
                    "citation_count": 1523,
                }
            ],
        }
        entry = verification_entry(
            "427 U.S. 97",
            result,
            {"full": 1},
            input_case_name="Case0 v. Other0",
        )
        assert entry["case_name"] == "United States v. Agurs"
        assert entry["name_in_text"] == "Case0 v. Other0"
        assert entry["name_similarity"] < CASE_NAME_MATCH_THRESHOLD
        assert entry["name_similarity"] == round(entry["name_similarity"], 2)

    def test_found_without_input_name_has_no_name_in_text(self):
        result = {
            "status": 200,
            "clusters": [
                {
                    "cluster_id": 42,
                    "case_name": "Brown v. Board of Education",
                    "citation_count": 999,
                }
            ],
        }
        entry = verification_entry("347 U.S. 483", result, {"full": 1})
        assert "name_in_text" not in entry
        assert "date_filed" not in entry

    def test_found_without_clusters(self):
        entry = verification_entry(
            "347 U.S. 483", {"status": 200, "clusters": []}, {"full": 1}
        )
        assert entry == {
            "citation": "347 U.S. 483",
            "status": "found",
            "references": {"full": 1},
        }


class TestAutoResolveIdenticalClusters:
    def test_resolves_to_highest_citation_count(self):
        clusters = [
            {
                "cluster_id": 1,
                "case_name": "Gideon v. Wainwright",
                "citation_count": 50,
                "date_filed": "1963-03-18",
            },
            {
                "cluster_id": 2,
                "case_name": "Gideon v. Wainwright",
                "citation_count": 120,
                "date_filed": "1963-03-19",
            },
        ]
        assert auto_resolve_identical_clusters(clusters)["cluster_id"] == 2

    def test_tiebreaks_on_earliest_date(self):
        clusters = [
            {
                "cluster_id": 1,
                "case_name": "Gideon v. Wainwright",
                "citation_count": 100,
                "date_filed": "1963-03-19",
            },
            {
                "cluster_id": 2,
                "case_name": "Gideon v. Wainwright",
                "citation_count": 100,
                "date_filed": "1963-03-18",
            },
        ]
        assert auto_resolve_identical_clusters(clusters)["cluster_id"] == 2

    def test_different_names_not_resolved(self):
        clusters = [
            {
                "cluster_id": 1,
                "case_name": "Smith v. Jones",
                "citation_count": 5,
                "date_filed": "1990-01-01",
            },
            {
                "cluster_id": 2,
                "case_name": "Doe v. Roe",
                "citation_count": 3,
                "date_filed": "1991-01-01",
            },
        ]
        assert auto_resolve_identical_clusters(clusters) is None

    def test_single_cluster_not_resolved(self):
        clusters = [
            {
                "cluster_id": 1,
                "case_name": "Gideon v. Wainwright",
                "citation_count": 100,
            }
        ]
        assert auto_resolve_identical_clusters(clusters) is None


class TestVerificationEntryOtherStatuses:
    def test_ambiguous_identical_names_auto_resolves(self):
        clusters = [
            {
                "cluster_id": 100,
                "case_name": "Gideon v. Wainwright",
                "citation_count": 50,
                "date_filed": "1963-03-18",
            },
            {
                "cluster_id": 101,
                "case_name": "Gideon v. Wainwright",
                "citation_count": 120,
                "date_filed": "1963-03-19",
            },
        ]
        result = {"status": 300, "clusters": clusters}
        entry = verification_entry("372 U.S. 335", result, {"full": 1})
        assert entry["status"] == "found"
        assert entry["cluster_id"] == 101
        assert entry["auto_resolved_from"] == [100]
        job = CitationJob(
            unique_citations=["372 U.S. 335"],
            verified={"372 U.S. 335": result},
        )
        notes = analysis_result("abc123", job, EXTRACTION)["notes"]
        assert any(note.startswith("auto_resolved_from:") for note in notes)

    def test_ambiguous_different_names_lists_candidates(self):
        clusters = [
            {
                "cluster_id": 200,
                "case_name": "Smith v. Jones",
                "citation_count": 5,
                "date_filed": "1990-01-01",
                "absolute_url": "/opinion/200/smith-v-jones/",
            },
            {
                "cluster_id": 201,
                "case_name": "Doe v. Roe",
                "citation_count": 3,
                "date_filed": "1991-01-01",
            },
        ]
        result = {"status": 300, "clusters": clusters}
        entry = verification_entry("100 F.2d 1", result, {"full": 1})
        assert entry["status"] == "ambiguous"
        assert entry["candidates"] == [
            {
                "case_name": "Smith v. Jones",
                "cluster_id": 200,
                "date_filed": "1990-01-01",
                "citation_count": 5,
            },
            {
                "case_name": "Doe v. Roe",
                "cluster_id": 201,
                "date_filed": "1991-01-01",
                "citation_count": 3,
            },
        ]

    @pytest.mark.parametrize(
        "status,expected",
        [(404, "not_found"), (400, "invalid")],
    )
    def test_non_found_statuses(self, status, expected):
        entry = verification_entry(
            "100 U.S. 1", {"status": status, "clusters": []}, {"full": 1}
        )
        assert entry == {
            "citation": "100 U.S. 1",
            "status": expected,
            "references": {"full": 1},
        }

    def test_slip_opinion_without_page_shows_blanks(self):
        result = {"status": None, "error_message": "No page"}
        entry = verification_entry("586 U. S. None", result, {"full": 1})
        assert entry["citation"] == "586 U. S. ___"

    def test_slip_opinion_has_the_name_in_the_text(self):
        result = {"status": None, "error_message": "No page"}
        entry = verification_entry(
            "586 U. S. None, Smith v. Jones",
            result,
            {"full": 1},
            "Smith v. Jones",
        )
        assert entry == {
            "citation": "586 U. S. ___",
            "name_in_text": "Smith v. Jones",
            "status": "unresolvable",
            "reason": "No page",
            "references": {"full": 1},
        }

    def test_only_slip_opinions_carry_the_name_without_a_match(self):
        entry = verification_entry(
            "100 U.S. 1", {"status": 404}, {"full": 1}, "Smith v. Jones"
        )
        assert entry == {
            "citation": "100 U.S. 1",
            "status": "not_found",
            "references": {"full": 1},
        }

    def test_unresolvable_gives_the_reason(self):
        result = {"status": None, "error_message": "No result returned by API"}
        entry = verification_entry("586 U. S. None", result, {"full": 1})
        assert entry["status"] == "unresolvable"
        assert entry["reason"] == "No result returned by API"

    def test_unexpected_status_is_an_error(self):
        entry = verification_entry("1 U.S. 1", {"status": 500}, {})
        assert entry["status"] == "error"
        assert entry["api_status"] == 500

    def test_no_result_is_pending(self):
        entry = verification_entry("1 U.S. 1", None, {"full": 1})
        assert entry == {
            "citation": "1 U.S. 1",
            "status": "pending",
            "references": {"full": 1},
        }


EXTRACTION = ExtractionSummary(
    occurrences=5,
    statutes={"42 U.S.C. § 1983": 2},
    unresolved={"id.": {"Id.,": 2}, "supra": {"supra,": 1}},
)


class TestAnalysisResult:
    def test_counts_and_sections(self):
        job = CitationJob(
            unique_citations=["347 U.S. 483", "372 U.S. 335"],
            resource_refs={"347 U.S. 483": {"full": 1, "short": 1}},
            verified={
                "347 U.S. 483": {
                    "status": 200,
                    "clusters": [
                        {
                            "cluster_id": 1,
                            "case_name": "Brown v. Board of Education",
                        }
                    ],
                }
            },
            pending=["372 U.S. 335"],
        )
        result = analysis_result("abc123", job, EXTRACTION)
        assert result["job_id"] == "abc123"
        assert result["counts"] == {
            "occurrences": 5,
            "case_citations": 2,
            "clusters": 1,
            "verified": 1,
            "pending": 1,
            "statutes": 1,
            "unresolved": 3,
        }
        assert [case["status"] for case in result["cases"]] == [
            "found",
            "pending",
        ]
        assert result["statutes"] == {"42 U.S.C. § 1983": 2}
        assert result["unresolved"] == EXTRACTION.unresolved
        assert result["notes"][-1] == (
            "1 citation(s) still pending: call resume_citation_analysis "
            'with job_id="abc123".'
        )

    def test_notes_come_before_cases(self):
        job = CitationJob(unique_citations=["1 U.S. 1"], pending=["1 U.S. 1"])
        result = analysis_result(
            "abc123", job, EXTRACTION, notes=["Rate limited."]
        )
        assert list(result).index("notes") < list(result).index("cases")
        assert result["notes"][-1] == "Rate limited."

    def test_empty_sections_are_left_out(self):
        result = analysis_result(
            "abc123",
            CitationJob(),
            ExtractionSummary(occurrences=0, statutes={}, unresolved={}),
        )
        assert "notes" not in result
        assert "statutes" not in result
        assert "unresolved" not in result

    def test_notes_explain_the_statuses_present(self):
        job = CitationJob(
            unique_citations=["1 U.S. 1", "2 U.S. 2"],
            verified={
                "1 U.S. 1": {"status": 404, "clusters": []},
                "2 U.S. 2": {
                    "status": 200,
                    "clusters": [{"case_name": "A v. B", "cluster_id": 2}],
                },
            },
        )
        notes = analysis_result("abc123", job, EXTRACTION)["notes"]
        assert any(note.startswith("not_found:") for note in notes)
        assert not any(note.startswith("invalid:") for note in notes)
        assert any("https://www.courtlistener.com" in note for note in notes)

    def test_explains_an_unexpected_api_status(self):
        job = CitationJob(
            unique_citations=["1 U.S. 1"],
            verified={"1 U.S. 1": {"status": 500}},
        )
        notes = analysis_result("abc123", job, EXTRACTION)["notes"]
        assert any(note.startswith("error:") for note in notes)

    def test_notes_name_mismatches_as_facts(self):
        """Issue #122: a note must count citations whose verified case
        name disagrees with the input name. Issue #13: it states the
        mismatch without calling the citation hallucinated."""
        job = CitationJob(
            unique_citations=["427 U.S. 97"],
            input_case_names={"427 U.S. 97": "Case0 v. Other0"},
            verified={
                "427 U.S. 97": {
                    "status": 200,
                    "clusters": [
                        {
                            "cluster_id": 1,
                            "case_name": "United States v. Agurs",
                        }
                    ],
                },
            },
        )
        notes = analysis_result("abc123", job, EXTRACTION)["notes"]
        assert any(
            note.startswith("name_in_text: for 1 citation(s)")
            for note in notes
        )
        assert not any("hallucinat" in note.lower() for note in notes)


EXTRACT_TEXT = (
    "Brown v. Board of Education, 347 U.S. 483 (1954). "
    "Brown, 347 U.S. at 495. Id. at 496. "
    "See 42 U.S.C. § 1983; 42 U.S.C. § 1983. Smith, supra, at 5. "
    "Jones, supra, at 7. Brown, 347 U.S. at 495. "
    "See 87 Harv. L. Rev. 1 (1973)."
)


def extracted(text: str = EXTRACT_TEXT):
    cites = get_citations(text)
    return cites, resolve_citations(cites)


class TestExtraction:
    def test_groups_citations_by_what_they_refer_to(self):
        assert extraction_result(*extracted()) == {
            "counts": {
                "occurrences": 9,
                "cases": 1,
                "statutes": 2,
                "unresolved": 2,
            },
            "cases": [
                {
                    "citation": "347 U.S. 483",
                    "case_name": "Brown v. Board of Education",
                    "year": "1954",
                    "references": {"full": 1, "short": 2, "id.": 1},
                    "cited_as": {"347 U.S. at 495": 2, "Id.": 1},
                }
            ],
            "statutes": {"42 U.S.C. § 1983": 2, "87 Harv. L. Rev. 1": 1},
            "unresolved": {"supra": {"supra,": 2}},
        }

    def test_slip_opinion_without_page_shows_blanks(self):
        result = extraction_result(
            *extracted("Smith v. Jones, 586 U. S. ___ (2019).")
        )
        assert result["cases"][0]["citation"] == "586 U. S. ___"

    def test_citation_without_a_volume(self):
        cites, resolutions = extracted(
            "See Smith v. Jones, Pens. Plan Guide (CCH) P 23962R "
            "(9th Cir. 1990)."
        )
        result = extraction_result(cites, resolutions)
        assert (
            result["cases"][0]["citation"] == "Pens. Plan Guide (CCH) 23962R"
        )
        job = CitationJob.from_resolutions(resolutions)
        assert job.pending == ["Pens. Plan Guide (CCH) 23962R"]

    def test_slip_opinions_in_one_volume_get_their_own_entries(self):
        cites, resolutions = extracted(
            "See Smith v. Jones, 597 U. S. ___ (2022). The court also held, "
            "in Doe v. Roe, 597 U. S. ___ (2022), that it was so. See "
            "Smith, 597 U. S., at ___."
        )
        job = CitationJob.from_resolutions(resolutions)
        result = analysis_result(
            "abc123", job, ExtractionSummary.of(cites, resolutions)
        )
        assert result["counts"]["case_citations"] == 2
        assert result["counts"]["pending"] == 0
        assert "notes" not in result or not any(
            note.startswith("name_in_text:") for note in result["notes"]
        )
        assert [
            (case["citation"], case["name_in_text"], case["status"])
            for case in result["cases"]
        ] == [
            ("597 U. S. ___", "Smith v. Jones", "unresolvable"),
            ("597 U. S. ___", "Doe v. Roe", "unresolvable"),
        ]
        assert [case["references"] for case in result["cases"]] == [
            {"full": 1, "short": 1},
            {"full": 1},
        ]

    def test_case_cited_once_in_full_has_no_cited_as(self):
        result = extraction_result(
            *extracted("Gideon v. Wainwright, 372 U.S. 335 (1963).")
        )
        assert result["cases"] == [
            {
                "citation": "372 U.S. 335",
                "case_name": "Gideon v. Wainwright",
                "year": "1963",
                "references": {"full": 1},
            }
        ]

    def test_lists_citations_in_text_order(self):
        cites, _ = extracted()
        assert listed_citations(cites) == {
            "counts": {"occurrences": 9},
            "citations": [
                ["full", "347 U.S. 483"],
                ["short", "347 U.S. at 495"],
                ["id.", "Id."],
                ["statute", "42 U.S.C. § 1983"],
                ["statute", "42 U.S.C. § 1983"],
                ["supra", "supra,"],
                ["supra", "supra,"],
                ["short", "347 U.S. at 495"],
                ["journal", "87 Harv. L. Rev. 1"],
            ],
        }

    def test_summary_for_analysis_counts_every_statute_reference(self):
        assert ExtractionSummary.of(*extracted()) == ExtractionSummary(
            occurrences=9,
            statutes={"42 U.S.C. § 1983": 2, "87 Harv. L. Rev. 1": 1},
            unresolved={"supra": {"supra,": 2}},
        )


def found(name: str) -> dict:
    return {"status": 200, "clusters": [{"case_name": name}]}


class TestResumeResult:
    def job(self) -> CitationJob:
        return CitationJob(
            unique_citations=["1 U.S. 1", "2 U.S. 2", "3 U.S. 3"],
            verified={
                "1 U.S. 1": found("A v. B"),
                "2 U.S. 2": found("C v. D"),
            },
            pending=["3 U.S. 3"],
        )

    def test_returns_only_the_newly_verified_cases(self):
        result = resume_result("abc123", self.job(), {"2 U.S. 2"})
        assert [case["citation"] for case in result["cases"]] == ["2 U.S. 2"]
        assert result["counts"] == {
            "case_citations": 3,
            "verified": 2,
            "pending": 1,
        }
        assert result["notes"][-1] == (
            "1 citation(s) still pending: call resume_citation_analysis "
            'with job_id="abc123".'
        )

    def test_says_when_nothing_new_was_verified(self):
        result = resume_result("abc123", self.job(), set(), ["Rate limited."])
        assert result["cases"] == []
        assert result["notes"] == [
            "No new citations verified in this batch (may still be "
            "rate-limited).",
            "1 citation(s) still pending: call resume_citation_analysis "
            'with job_id="abc123".',
            "Rate limited.",
        ]


def test_statute_references_add_up_across_resources():
    def cite(text):
        return SimpleNamespace(matched_text=lambda: text)

    first, second, third = (cite("42 U.S.C. § 1983") for _ in range(3))

    class Resource:
        def __init__(self, citation):
            self.citation = citation

    resolutions = {Resource(first): [first, second], Resource(third): [third]}
    summary = ExtractionSummary.of([first, second, third], resolutions)
    assert summary.statutes == {"42 U.S.C. § 1983": 3}


class TestSlipKeys:
    @pytest.mark.parametrize(
        "key, display",
        [
            ("586 U. S. None", "586 U. S. ___"),
            ("586 U. S. None, Smith v. Jones", "586 U. S. ___"),
            ("1 Robb, Pat. Cas. None", "1 Robb, Pat. Cas. ___"),
            (
                "1 Robb, Pat. Cas. None, Smith v. Jones",
                "1 Robb, Pat. Cas. ___",
            ),
        ],
    )
    def test_slip_keys(self, key, display):
        assert is_slip_key(key)
        assert display_citation(key) == display

    def test_keys_with_a_page_are_left_alone(self):
        assert not is_slip_key("1 Robb, Pat. Cas. 5")
        assert display_citation("1 Robb, Pat. Cas. 5") == "1 Robb, Pat. Cas. 5"


OPINION_HTML = (
    '<div><p class="center">Cite as: 597 U. S. ____ (2022)</p>'
    "<p>See <i>New York State Rifle &amp; Pistol Assn., Inc.</i> v. "
    '<i>Bruen</i>, <span class="citation no-link">597 U. S. ___</span> '
    "(2022).</p></div>"
)


class TestMarkup:
    def test_names_come_from_the_visible_text(self):
        _, resolutions = asyncio.run(find_citations(OPINION_HTML, markup=True))
        job = CitationJob.from_resolutions(resolutions)
        assert job.unique_citations == [
            "597 U. S. None",
            "597 U. S. None, Pistol Assn., Inc. v. Bruen",
        ]

    def test_citations_broken_across_lines_are_found(self):
        cites, _ = asyncio.run(
            find_citations(
                "<p>In <i>Roe</i> v. <i>Wade</i>, 410\n   U. S. 113 "
                "(1973).</p>",
                markup=True,
            )
        )
        assert [c.matched_text() for c in cites] == ["410 U. S. 113"]

    def test_xml_with_an_encoding_declaration(self):
        cites, _ = asyncio.run(
            find_citations(
                '<?xml version="1.0" encoding="UTF-8"?>'
                "<opinion><p>See 410 U. S. 113.</p></opinion>",
                markup=True,
            )
        )
        assert [c.matched_text() for c in cites] == ["410 U. S. 113"]

    def test_raw_markup_loses_the_name(self):
        _, resolutions = asyncio.run(find_citations(OPINION_HTML))
        job = CitationJob.from_resolutions(resolutions)
        assert job.unique_citations == ["597 U. S. None"]


GILLIAM = "201 A.D.3d 83"
SLIP_OP = "2021 NY Slip Op 06798"


def found_in(cluster_id: int) -> dict:
    return {
        "status": 200,
        "clusters": [
            {"case_name": "Gilliam v. Uni Holdings", "cluster_id": cluster_id}
        ],
    }


def gilliam_job(
    verified: dict, pending: list[str] | None = None
) -> CitationJob:
    return CitationJob(
        unique_citations=["1 U.S. 1", GILLIAM, SLIP_OP],
        verified=verified,
        pending=pending or [],
        parallel_links=[[GILLIAM, SLIP_OP]],
    )


class TestParallelCitations:
    def test_links_citations_given_together(self):
        cites, resolutions = extracted(
            "Gilliam v. Uni Holdings, LLC, 201 A.D.3d 83, 2021 NY Slip Op "
            "06798 (1st Dept 2021). Brown v. Board of Education, 347 U.S. "
            "483, 495, 74 S. Ct. 686 (1954)."
        )
        job = CitationJob.from_resolutions(resolutions, cites)
        assert job.parallel_links == [
            [GILLIAM, SLIP_OP],
            ["347 U.S. 483", "74 S. Ct. 686"],
        ]

    def test_a_shared_case_name_is_not_a_link(self):
        cites, resolutions = extracted(
            "United States v. Jones, 564 U.S. 1 (2011). See also United "
            "States v. Jones, 999 F.4th 1 (2024)."
        )
        job = CitationJob.from_resolutions(resolutions, cites)
        assert job.parallel_links == []

    def test_a_job_stored_without_links_loads(self):
        assert (
            CitationJob.from_dict({"unique_citations": []}).parallel_links
            == []
        )

    def test_partial_verification_is_explicit(self):
        job = gilliam_job(
            {
                "1 U.S. 1": found_in(1),
                GILLIAM: {"status": 404, "clusters": []},
                SLIP_OP: found_in(7),
            }
        )
        result = analysis_result("abc123", job, EXTRACTION)
        cases = {case["citation"]: case for case in result["cases"]}
        assert "parallel_in_text" not in cases["1 U.S. 1"]
        assert cases[GILLIAM]["parallel_in_text"] == [SLIP_OP]
        assert cases[SLIP_OP]["parallel_in_text"] == [GILLIAM]
        assert (
            "parallel_in_text: the other citations the text gives for the "
            "same case. 1 case(s) were found through only some of them; the "
            "others are not confirmed."
        ) in result["notes"]

    def test_fully_found_group_is_not_partial(self):
        job = gilliam_job({GILLIAM: found_in(7), SLIP_OP: found_in(7)})
        notes = analysis_result("abc123", job, EXTRACTION)["notes"]
        assert (
            "parallel_in_text: the other citations the text gives for the "
            "same case."
        ) in notes
        assert not any("different CourtListener cases" in n for n in notes)

    def test_a_pending_citation_is_not_partial_yet(self):
        job = gilliam_job({SLIP_OP: found_in(7)}, pending=[GILLIAM])
        notes = analysis_result("abc123", job, EXTRACTION)["notes"]
        assert not any("only some of them" in n for n in notes)

    def test_different_cases_are_flagged(self):
        job = gilliam_job({GILLIAM: found_in(7), SLIP_OP: found_in(8)})
        notes = analysis_result("abc123", job, EXTRACTION)["notes"]
        assert any(
            n.startswith(
                "1 case(s) have parallel_in_text citations found "
                "as different CourtListener cases"
            )
            for n in notes
        )

    def test_resume_reports_groups_it_touches(self):
        job = gilliam_job(
            {
                "1 U.S. 1": found_in(1),
                GILLIAM: {"status": 404, "clusters": []},
                SLIP_OP: found_in(7),
            }
        )
        result = resume_result("abc123", job, {GILLIAM})
        assert result["cases"][0]["parallel_in_text"] == [SLIP_OP]
        assert any("only some of them" in n for n in result["notes"])
        untouched = resume_result("abc123", job, {"1 U.S. 1"})
        assert not any("parallel_in_text" in n for n in untouched["notes"])

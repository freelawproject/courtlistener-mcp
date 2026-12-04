from __future__ import annotations

from mcp.types import ToolAnnotations

from courtlistener_mcp.lib.citations.analysis import (
    MAX_TEXT_LENGTH,
    analyze_text,
)
from courtlistener_mcp.lib.citations.results import cluster_note
from courtlistener_mcp.lib.documents import fetch_opinion_text
from courtlistener_mcp.tools.base import MCPTool


class AnalyzeCitationsTool(MCPTool):
    """Verify the legal citations in a text or opinion against
    CourtListener.

    Finds every citation and checks each case citation against
    CourtListener's case law. It shows the text's case name next to
    CourtListener's when they differ. Each citation is checked on its
    own; a case cited in several reporters has one entry per citation.
    Returns JSON whose notes explain the statuses and fields present. In ``counts``, ``case_citations`` are the distinct
    ``volume reporter page`` citations (a slip opinion cited without a
    page counts once per case name) and ``clusters`` the distinct
    CourtListener cases they matched.

    Each call verifies up to 250 distinct case citations. If there are
    more, call resume_citation_analysis with the job_id to verify the
    rest. To list citations without verifying them, use
    extract_citations.

    To check a single citation, pass it as text, e.g. ``Brown v. Board
    of Education, 347 U.S. 483 (1954)``.

    Provide exactly one of text, opinion_id or cluster_id.
    """

    name: str = "analyze_citations"
    annotations: ToolAnnotations = ToolAnnotations(
        title="Analyze Citations",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )

    def get_input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": (
                        "Legal text to analyze. Citations will be "
                        "extracted locally and verified against "
                        f"CourtListener. Up to {MAX_TEXT_LENGTH:,} characters."
                    ),
                },
                "opinion_id": {
                    "type": "integer",
                    "description": (
                        "ID of an opinion (the `opinion_id` in search "
                        "results) whose citations to analyze."
                    ),
                },
                "cluster_id": {
                    "type": "integer",
                    "description": (
                        "ID of an opinion cluster (the `cluster_id` in "
                        "search results).  Analyzes the case's main "
                        "opinion; ids for any concurrences or dissents "
                        "are named in the output so they can be "
                        "analyzed separately."
                    ),
                },
            },
            "required": [],
            "additionalProperties": False,
        }

    async def call(self, arguments: dict) -> dict:
        self.require_one_of(arguments, "text", "opinion_id", "cluster_id")
        self.check_max_length(arguments, "text", MAX_TEXT_LENGTH)

        async with self.get_client() as client:
            text = arguments.get("text")
            if text is not None:
                return await analyze_text(text, client)
            opinion = await fetch_opinion_text(
                client,
                opinion_id=arguments.get("opinion_id"),
                cluster_id=arguments.get("cluster_id"),
            )
            note = cluster_note(
                opinion.opinion_id,
                arguments.get("cluster_id"),
                opinion.cluster_opinions,
            )
            notes = [note] if note else []
            result = await analyze_text(
                opinion.text,
                client,
                notes=notes,
                markup=opinion.text_source != "plain_text",
            )
            return {
                "opinion_id": opinion.opinion_id,
                "text_source": opinion.text_source,
                **result,
            }

from __future__ import annotations

from mcp.types import ToolAnnotations

from courtlistener_mcp.lib.citations.analysis import (
    MAX_TEXT_LENGTH,
    extract_citations,
)
from courtlistener_mcp.tools.base import MCPTool


class ExtractCitationsTool(MCPTool):
    """List the legal citations in a text without verifying them: case
    citations, statutes, short cites, id. and supra. With resolve, each
    short form is grouped under the case it refers to. Runs locally,
    with no API calls or rate limits.
    """

    name: str = "extract_citations"
    annotations: ToolAnnotations = ToolAnnotations(
        title="Extract Citations",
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
                        "Legal text to extract citations from, up to "
                        f"{MAX_TEXT_LENGTH:,} characters."
                    ),
                },
                "resolve": {
                    "type": "boolean",
                    "description": (
                        "Whether to resolve id./supra/short cites to "
                        "their antecedents. Defaults to true."
                    ),
                    "default": True,
                },
            },
            "required": ["text"],
            "additionalProperties": False,
        }

    async def call(self, arguments: dict) -> dict:
        self.check_max_length(arguments, "text", MAX_TEXT_LENGTH)
        return await extract_citations(
            arguments["text"], resolve=arguments.get("resolve", True)
        )

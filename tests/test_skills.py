"""Tests for the skills the server serves."""

import re

import pytest
from fastmcp import Client
from fastmcp.skills import SkillsClientExtension

from courtlistener_mcp.server.main import create_mcp_server
from courtlistener_mcp.tools import MCP_TOOLS

WIKI_SKILL = "skill://flp-wiki/SKILL.md"


@pytest.fixture
async def client():
    async with Client(
        create_mcp_server(), extensions=[SkillsClientExtension()]
    ) as client:
        yield client


async def test_the_wiki_skill_is_listed(client):
    [skill] = await client.list_skills()
    assert skill.uri == WIKI_SKILL
    assert skill.frontmatter.root["name"] == "flp-wiki"
    assert "wiki_propose_edit" in skill.frontmatter.root["description"]


async def test_the_wiki_skill_reads_as_a_resource():
    """Clients without the skills extension read it like any resource."""
    async with Client(create_mcp_server()) as client:
        resources = await client.list_resources()
        assert WIKI_SKILL in {str(resource.uri) for resource in resources}
        [content] = await client.read_resource(WIKI_SKILL)
    assert content.mime_type == "text/markdown"
    assert content.text.startswith("---\nname: flp-wiki\n")


async def test_the_wiki_skill_names_only_real_tools(client):
    [content] = await client.read_resource(WIKI_SKILL)
    named = set(re.findall(r"`(wiki_\w+)`", content.text))
    assert named
    assert named <= set(MCP_TOOLS)

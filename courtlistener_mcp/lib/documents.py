"""Document text: fetching it through the shared document cache, reading
it in chunks, and searching it for snippets."""

import math
import re
from dataclasses import dataclass

from courtlistener import AsyncCourtListener
from courtlistener.exceptions import CourtListenerAPIError

from courtlistener_mcp.exceptions import MissingDataError
from courtlistener_mcp.lib.opinions import (
    describe_opinions,
    resolve_cluster_opinions,
)
from courtlistener_mcp.session import get_session

OPINION_TEXT_FIELDS = [
    "html_with_citations",
    "xml_harvard",
    "xml_scan",
    "html_columbia",
    "html_lawbox",
    "html_anon_2020",
    "html",
    "plain_text",
]

DOCUMENT_TEXT_FIELDS = {
    "opinion": ("opinions", OPINION_TEXT_FIELDS),
    "recap_document": ("recap_documents", ["plain_text"]),
    "scotus_document": ("scotus_documents", ["plain_text"]),
}


async def fetch_document_text(
    document_type: str, document_id: int, client: AsyncCourtListener
) -> tuple[str, str] | None:
    """Return ``(text, text_source)`` from the first non-empty text field,
    fetching from the API on cache miss; None if every field is empty."""
    if document_type not in DOCUMENT_TEXT_FIELDS:
        raise ValueError(f"Unknown document_type: {document_type!r}")

    session = get_session()
    cached = await session.get_document(document_type, document_id)
    if cached is not None:
        return cached

    resource_name, fields = DOCUMENT_TEXT_FIELDS[document_type]
    resource = getattr(client, resource_name)
    preferred, *fallbacks = fields
    for batch in ([preferred], fallbacks):
        if not batch:
            break
        item = await resource.get(document_id, fields=batch)
        for field in batch:
            if text := item.get(field):
                await session.store_document(
                    document_type, document_id, text, field
                )
                return text, field
    return None


@dataclass
class OpinionText:
    """An opinion's text and the field it came from. ``cluster_opinions``
    lists its cluster's opinions, main first, when it was fetched by
    cluster id."""

    text: str
    text_source: str
    opinion_id: int
    cluster_opinions: list[dict]


async def fetch_opinion_text(
    client: AsyncCourtListener,
    *,
    opinion_id: int | None = None,
    cluster_id: int | None = None,
) -> OpinionText:
    """Fetch an opinion's text by its id, or a cluster's main opinion's
    by the cluster's id.

    Raises MissingDataError when the cluster or opinion doesn't exist,
    the cluster has no opinions, or the opinion has no text.
    """
    cluster_opinions: list[dict] = []
    if cluster_id is not None:
        cluster_opinions = await resolve_cluster_opinions(cluster_id, client)
        opinion_id = cluster_opinions[0]["id"]
    if opinion_id is None:
        raise ValueError("Provide opinion_id or cluster_id.")

    ids = {"opinion_id": opinion_id}
    if cluster_id is not None:
        ids = {"cluster_id": cluster_id, **ids}
    try:
        fetched = await fetch_document_text("opinion", opinion_id, client)
    except CourtListenerAPIError as exc:
        if exc.status_code != 404:
            raise
        raise MissingDataError(
            document_not_found("opinion", opinion_id), **ids
        ) from exc
    if fetched:
        text, text_source = fetched
        return OpinionText(text, text_source, opinion_id, cluster_opinions)
    message = no_text_message("opinion", opinion_id, cluster_id)
    if len(cluster_opinions) > 1:
        others = describe_opinions(cluster_opinions[1:])
        message += f" Its other opinions: {others}."
    raise MissingDataError(message, **ids)


def document_label(document_type: str) -> str:
    return {
        "recap_document": "RECAP document",
        "scotus_document": "Supreme Court document",
    }.get(document_type, document_type)


def document_not_found(document_type: str, document_id: int) -> str:
    """The error a document tool reports for a document CourtListener
    doesn't have."""
    return f"No {document_label(document_type)} found with id {document_id}."


def no_text_message(
    document_type: str, document_id: int, cluster_id: int | None = None
) -> str:
    """The error a document tool reports for a document with no text."""
    message = f"Text not available for {document_label(document_type)} "
    if cluster_id is not None:
        return message + f"{document_id} of cluster {cluster_id}."
    message += f"{document_id}."
    if document_type == "opinion":
        message += (
            " If this id came from a search result it may be a cluster_id, "
            "which is a separate id-space; pass it as cluster_id instead."
        )
    return message


DEFAULT_CHUNK_SIZE = 8000


def past_end_note(indexes: list[int], total_chunks: int) -> str:
    """Explain chunk indexes past the end of a document."""
    verb, pronoun = ("are", "them") if len(indexes) > 1 else ("is", "it")
    return (
        f"chunk_index {', '.join(map(str, indexes))} {verb} past the end "
        f"of this document, which has {total_chunks} chunk(s) "
        f"(0-{total_chunks - 1}). No text returned for {pronoun}."
    )


def chunk_text(
    text: str,
    chunk_index: int | list[int] | None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> dict:
    """The whole text, or the chunk(s) of it at *chunk_index*.

    Returns ``total_chars`` with either ``text`` (the whole document, or
    one chunk) or ``chunks`` (several), plus the paging fields and a
    ``note`` for indexes past the end.
    """
    total_chars = len(text)
    total_chunks = math.ceil(total_chars / chunk_size)
    result: dict = {"total_chars": total_chars}

    if chunk_index is None:
        result["text"] = text
    elif isinstance(chunk_index, list):
        out_of_range = [i for i in chunk_index if i >= total_chunks]
        result["chunk_size"] = chunk_size
        result["total_chunks"] = total_chunks
        result["chunks"] = [
            {
                "chunk_index": i,
                "text": text[i * chunk_size : (i + 1) * chunk_size],
            }
            for i in chunk_index
            if i < total_chunks
        ]
        if out_of_range:
            result["note"] = past_end_note(out_of_range, total_chunks)
    else:
        result["chunk_index"] = chunk_index
        result["chunk_size"] = chunk_size
        result["total_chunks"] = total_chunks
        if chunk_index >= total_chunks:
            result["note"] = past_end_note([chunk_index], total_chunks)
        else:
            start = chunk_index * chunk_size
            result["text"] = text[start : start + chunk_size]

    return result


DEFAULT_SNIPPET_SIZE = 300
MAX_SNIPPETS = 20


def find_snippets(
    text: str, query: str, snippet_size: int = DEFAULT_SNIPPET_SIZE
) -> tuple[int, list[dict]]:
    """Return (match_count, snippets) for a case-insensitive literal
    search of *text*, with up to ``MAX_SNIPPETS`` snippets."""
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    matches = list(pattern.finditer(text))
    snippets = []
    for m in matches[:MAX_SNIPPETS]:
        start = max(0, m.start() - snippet_size)
        end = min(len(text), m.end() + snippet_size)
        snippet_text = text[start:end]
        if start > 0:
            snippet_text = "..." + snippet_text
        if end < len(text):
            snippet_text = snippet_text + "..."
        snippets.append({"position": m.start(), "text": snippet_text})
    return len(matches), snippets


async def search_document_text(
    document_type: str,
    document_id: int,
    query: str,
    snippet_size: int,
    client: AsyncCourtListener,
    cluster_id: int | None = None,
) -> dict:
    """Search one document's text, reporting a missing document in an
    ``error`` field instead of raising, so it doesn't sink a batch."""
    # "opinion" -> "opinion_id", "recap_document" -> "recap_document_id"
    result: dict = {f"{document_type}_id": document_id, "query": query}

    try:
        fetched = await fetch_document_text(document_type, document_id, client)
    except CourtListenerAPIError as exc:
        if exc.status_code != 404:
            raise
        result["error"] = document_not_found(document_type, document_id)
        return result

    if fetched is None:
        result["error"] = no_text_message(
            document_type, document_id, cluster_id
        )
        return result

    text, text_source = fetched
    match_count, snippets = find_snippets(text, query, snippet_size)
    result.update(
        {
            "text_source": text_source,
            "total_chars": len(text),
            "match_count": match_count,
            "shown": len(snippets),
            "snippets": snippets,
        }
    )
    return result

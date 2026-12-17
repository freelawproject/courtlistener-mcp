"""Collect, paginate and shape the results of search and endpoint
calls."""

import re

from courtlistener.async_client.resource import AsyncResourceIterator
from courtlistener.models import ENDPOINTS

from courtlistener_mcp.session import get_session, make_id
from courtlistener_mcp.settings import DEFAULT_NUM_RESULTS

# Left out of docket and RECAP search results unless `include_parties`.
PARTY_LIST_FIELDS = (
    "attorney",
    "attorney_id",
    "firm",
    "firm_id",
    "party",
    "party_id",
)
PARTY_LIST_SEARCH_TYPES = ("d", "r")


def normalize_fields(fields):
    """Accept comma- or space-separated `fields` strings."""
    if isinstance(fields, str):
        return [f for f in re.split(r"[,\s]+", fields.strip(" ,")) if f]
    return fields


async def collect_results(
    response: AsyncResourceIterator, num_results: int = DEFAULT_NUM_RESULTS
) -> list[dict]:
    """Consume up to *num_results* items from an AsyncResourceIterator."""
    results: list[dict] = []
    if num_results <= 0:
        return results
    async for item in response:
        results.append(item)
        if len(results) >= num_results:
            break
    return results


async def prepare_query_id(
    response: AsyncResourceIterator,
    fields: list[str] | None = None,
    omit_fields: list[str] | None = None,
) -> str:
    """Store the query response and return a short UUID query ID."""
    query_id = make_id()
    data: dict = {"response": await response.dump()}
    if fields is not None:
        data["fields"] = fields
    if omit_fields:
        data["omit_fields"] = omit_fields
    await get_session().store_query(query_id, data)
    return query_id


def filter_results_by_fields(
    results: list[dict], fields: list[str] | None
) -> tuple[list[dict], bool]:
    """Apply client-side field filtering to a list of result dicts.

    Returns the (possibly filtered) results and a boolean indicating
    whether any requested fields were missing from the data.
    """
    if not fields:
        return results, False
    missing = any(k not in result for result in results for k in fields)
    filtered = [
        {
            k: v
            for k, v in r.items()
            # Always keep the opinion ids to avoid cluster_id confusion,
            # and a Supreme Court document's `uid`, since its `id` is null
            if k in fields
            or k in ("opinion_id", "cluster_opinions")
            or (k == "uid" and v is not None)
        }
        for r in results
    ]
    return filtered, missing


def search_omit_fields(
    search_type: str | None, fields: list[str] | None, include_parties: bool
) -> list[str]:
    """Return the fields to leave out of search results.

    *search_type* is the `type` the client accepted, which may be a
    display name such as "Docket".
    """
    if include_parties or fields:
        return []
    search = ENDPOINTS["search"].model_validate({"type": search_type})
    search_type = search.model_dump()["type"]
    if search_type not in PARTY_LIST_SEARCH_TYPES:
        return []
    return list(PARTY_LIST_FIELDS)


def omit_result_fields(
    results: list[dict], omit_fields: list[str] | None
) -> None:
    """Drop *omit_fields* from each result, in place."""
    for result in results:
        for key in omit_fields or ():
            result.pop(key, None)


def prepare_count(count: int | str | None, query_id: str) -> dict:
    """The ``count`` output, with a ``count_hint`` when it is deferred."""
    if isinstance(count, int):
        return {"count": count}
    if isinstance(count, str):
        return {
            "count": None,
            "count_hint": (
                f'Use the `get_counts` tool with query_id="{query_id}" '
                "to get the count."
            ),
        }
    return {"count": None}


async def prepare_has_more_str(
    response: AsyncResourceIterator, query_id: str
) -> str | None:
    if await response.has_more():
        return (
            f"More results are available. Use the `get_more_results` "
            f'tool with query_id="{query_id}" to retrieve them.'
        )
    return None

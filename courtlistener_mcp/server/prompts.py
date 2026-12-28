"""The server's instructions to the model (``GLOBAL_INSTRUCTIONS``), sent
when a client connects."""

GLOBAL_INSTRUCTIONS = """\
CourtListener MCP server: access to the CourtListener legal research API.

# Data
`search` covers RECAP (federal dockets, filings, parties and attorneys from
PACER, plus Supreme Court dockets and filings), opinions (case law), judges
and oral arguments. For more detail on an object (dockets, clusters,
opinions, parties, courts, judges' financial disclosures and more), check
its endpoint's schema with `get_endpoint_schema`, then fetch it with
`call_endpoint` or `get_endpoint_item`.

# Search
For opinions, keyword search (the default) suits known phrases, names and
citations; semantic search (`semantic=true`, `type=o`) matches meaning. For
open-ended research, start with one plain-language semantic query, then
narrow with keywords.

# Request only the fields you need
Responses can be very large. `search` and `get_endpoint_item` take `fields`
as a top-level argument; `call_endpoint` takes it inside `query`, like every
other endpoint parameter, e.g.
`{"endpoint_id": "dockets", "query": {"court": "scotus", "fields": ["id", "case_name"]}}`.

Field names differ: search returns camelCase (`caseName`, `dateFiled`,
`citation`), the API snake_case (`case_name`, `date_filed`, `citations`).
Check an endpoint's schema rather than copying names from search results.
Case metadata (`case_name`, `date_filed`, `citations`, `judges`) is on
`clusters`; an opinion holds one opinion's text and author, and links to its
cluster by `cluster_id`.

# Reading documents
Read opinion, RECAP and Supreme Court document text with `read_document` and
`search_document`, not by requesting text fields from the endpoints. When
fetching those records with `call_endpoint` or `get_endpoint_item`, leave out
the text fields (`html_with_citations`, `plain_text`, `html` and the like);
they can be enormous.

Opinion ids and cluster ids are separate id-spaces: a search result's
`cluster_id` is not an opinion id. Pass its `opinion_id`, or pass
`cluster_id` and let the tool resolve it. A decision may have several
opinions (majority, concurrences, dissents), listed main first in
`cluster_opinions`. Check that list before treating a case as fully read:
a concurrence may qualify the holding, while a dissent contests it.

Don't fetch PDFs directly: CourtListener's storage URLs aren't fetchable.

# Supreme Court filings
RECAP searches (`type` `r`, `rd` or `d`) return Supreme Court cases and
filings alongside PACER ones; `court=scotus` limits a search to them. The
Court's decisions are opinions (`type=o`).

Supreme Court dockets have ordinary docket ids, but their documents and
entries are kept apart from PACER's. In search results their `id` and
`docket_entry_id` are null; `uid` (e.g. `scotus_1255630`) and
`docket_entry_uid` identify them instead. Pass the `uid` to `read_document`
or `search_document` as `scotus_document_id`; if it isn't found, the entry
has no document. With `call_endpoint` and `get_endpoint_item`, use the number
in `uid` with `scotus-documents` and the number in `docket_entry_uid` with
`scotus-docket-entries`. Never use them with `recap-documents` or
`docket-entries`, where the same number is an unrelated PACER record.
To list entries in filing order, which `scotus-docket-entries` can't do, use
`search` with `type=rd`, `q=docket_id:<id>` and
`order_by=entry_date_filed desc` (or `asc`).
`scotus-docket-metadata` has a case's questions presented and whether it is
a capital case.

# Links
Docket and opinion URLs need a segment after the id or they 404. Without a
case-name slug, repeat the resource name:
https://www.courtlistener.com/docket/{docket_id}/docket/
https://www.courtlistener.com/opinion/{cluster_id}/opinion/
Opinion URLs take the cluster id, not an opinion id.

# Tags
Tags are users' own labels for collections of dockets, not court or PACER
data. Tags are private unless published, so the `tags` and `docket-tags`
endpoints also show other users' published tags. Use the tag tools when the
user wants to keep or organize their own collection of dockets.
"""

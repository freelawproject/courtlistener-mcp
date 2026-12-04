"""Finding citations in text with eyecite, and describing what it found:
citation types, keys, case names and reference counts."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, TypeAlias

from eyecite import clean_text, get_citations, resolve_citations
from eyecite.models import (
    CitationBase,
    FullCaseCitation,
    FullCitation,
    FullJournalCitation,
    FullLawCitation,
    IdCitation,
    ReferenceCitation,
    ShortCaseCitation,
    SupraCitation,
    UnknownCitation,
)

Resolutions: TypeAlias = dict[Any, list[CitationBase]]

TYPE_LABELS: dict[type[CitationBase], str] = {
    FullCaseCitation: "full",
    ShortCaseCitation: "short",
    IdCitation: "id.",
    ReferenceCitation: "reference",
    SupraCitation: "supra",
    FullLawCitation: "statute",
    FullJournalCitation: "journal",
    UnknownCitation: "unknown",
}

XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")

# Text that may sit between two parallel citations of one case.
PARALLEL_GAP = re.compile(r"[\s,]*")

SLIP_PAGE = " None"
SLIP_NAME = SLIP_PAGE + ", "


async def find_citations(
    text: str, *, resolve: bool = True, markup: bool = False
) -> tuple[list[CitationBase], Resolutions]:
    """Run eyecite's extraction (and resolution) in a worker thread.

    Both are CPU-bound and pure Python; on a long opinion they take long
    enough that running them on the event loop stalls every other request
    on the worker. In a thread the GIL still serializes the work, but the
    loop gets switched back in every few milliseconds, so other requests
    keep moving. Resolutions are empty when *resolve* is false or nothing
    was found. With *markup*, *text* is HTML or XML, and is reduced to
    its visible text first.
    """

    def work() -> tuple[list[CitationBase], Resolutions]:
        plain = (
            clean_text(
                XML_DECLARATION.sub("", text), ["html", "all_whitespace"]
            )
            if markup
            else text
        )
        cites = get_citations(plain)
        resolutions = resolve_citations(cites) if resolve and cites else {}
        return cites, resolutions

    return await asyncio.to_thread(work)


def citation_type_label(cite: CitationBase) -> str:
    """Human-readable label for a citation type."""
    return TYPE_LABELS.get(type(cite), type(cite).__name__)


def canonical_key(cite: FullCitation) -> str:
    """Canonical key for deduplication: 'volume reporter page', without
    the volume when the citation has none (a loose-leaf reporter).

    A slip opinion cited without a page gets the page ``None`` and,
    when the text names the case, the name after a comma
    (``"597 U. S. None, Smith v. Jones"``), so that each case cited in
    the same volume gets its own key.
    """
    g = cite.groups
    key = " ".join(str(g[k]) for k in ("volume", "reporter", "page") if k in g)
    if g.get("page") is None and isinstance(cite, FullCaseCitation):
        name = input_case_name(cite)
        if name:
            key += f", {name}"
    return key


def parallel_links(cites: list[CitationBase]) -> list[list[str]]:
    """Pairs of citation keys the text cites together as one case.

    Two full case citations are parallel when eyecite gives them the
    same full span ("Brown v. Board, 347 U.S. 483, 495, 74 S. Ct. 686"),
    or when only commas and spaces separate them. Citations that only
    share a case name are not linked.
    """
    full = sorted(
        (c for c in cites if isinstance(c, FullCaseCitation)),
        key=lambda c: c.span()[0],
    )
    links: list[list[str]] = []
    for a, b in zip(full, full[1:]):
        key_a, key_b = canonical_key(a), canonical_key(b)
        if key_a == key_b:
            continue
        text = a.document.plain_text if a.document is not None else None
        gap = text[a.span()[1] : b.span()[0]] if text is not None else None
        if a.full_span() == b.full_span() or (
            gap is not None and PARALLEL_GAP.fullmatch(gap)
        ):
            links.append([key_a, key_b])
    return links


def is_slip_key(key: str) -> bool:
    """Whether *key* is a slip opinion citation without a page."""
    return key.endswith(SLIP_PAGE) or SLIP_NAME in key


def display_citation(key: str) -> str:
    """*key* as shown to the model: a slip opinion's missing page is
    ``___``, as courts write it, not ``None``, and its case name is
    left out."""
    if is_slip_key(key):
        return key.partition(SLIP_NAME)[0].removesuffix(SLIP_PAGE) + " ___"
    return key


def input_case_name(cite: FullCaseCitation) -> str | None:
    """Extract the input case name from an eyecite FullCaseCitation.

    Returns ``"Plaintiff v. Defendant"`` when both are present, otherwise
    whichever single party name is available, or None. Runs of whitespace
    become single spaces.
    """
    meta = cite.metadata
    plaintiff = getattr(meta, "plaintiff", None)
    defendant = getattr(meta, "defendant", None)
    if plaintiff and defendant:
        name = f"{plaintiff} v. {defendant}"
    else:
        name = plaintiff or defendant
    return " ".join(name.split()) if name else None


def split_resolutions(
    resolutions: Resolutions,
) -> tuple[
    list[tuple[FullCaseCitation, list[CitationBase]]],
    list[tuple[FullCitation, list[CitationBase]]],
]:
    """Eyecite's resources as cases and everything else (statutes,
    journals), each with its full citation and its references."""
    cases = []
    others = []
    for resource, cite_list in resolutions.items():
        primary = resource.citation
        if isinstance(primary, FullCaseCitation):
            cases.append((primary, cite_list))
        else:
            others.append((primary, cite_list))
    return cases, others


def unresolved_citations(
    cites: list[CitationBase], resolutions: Resolutions
) -> list[CitationBase]:
    """The citations eyecite couldn't tie to any resource."""
    resolved_ids = {
        id(c) for cite_list in resolutions.values() for c in cite_list
    }
    return [c for c in cites if id(c) not in resolved_ids]


def count_by_type(cites: list[CitationBase]) -> dict[str, int]:
    """Citations as ``{type: count}``."""
    return dict(Counter(citation_type_label(c) for c in cites))


def count_texts(cites: list[CitationBase]) -> dict[str, int]:
    """Citations as ``{matched text: count}``."""
    return dict(Counter(c.matched_text() or "" for c in cites))


def group_by_type(cites: list[CitationBase]) -> dict[str, dict[str, int]]:
    """Citations as ``{type: {matched text: count}}``.

    Eyecite emits every occurrence of short forms (``id.``, ``supra``,
    repeated short cites), so identical ones are counted, not repeated.
    """
    grouped: dict[str, list[CitationBase]] = {}
    for c in cites:
        grouped.setdefault(citation_type_label(c), []).append(c)
    return {label: count_texts(group) for label, group in grouped.items()}


@dataclass
class ExtractionSummary:
    """What both citation tools report about a text besides its cases:
    how many citations it has, its statutes and other non-case
    citations with their reference counts, and the citations eyecite
    couldn't resolve, by type and text."""

    occurrences: int
    statutes: dict[str, int]
    unresolved: dict[str, dict[str, int]]

    @classmethod
    def of(
        cls, cites: list[CitationBase], resolutions: Resolutions
    ) -> ExtractionSummary:
        statutes: Counter[str] = Counter()
        for primary, cite_list in split_resolutions(resolutions)[1]:
            statutes[primary.matched_text()] += len(cite_list)
        unresolved = unresolved_citations(cites, resolutions)
        return cls(len(cites), dict(statutes), group_by_type(unresolved))

    @property
    def unresolved_count(self) -> int:
        return sum(sum(texts.values()) for texts in self.unresolved.values())

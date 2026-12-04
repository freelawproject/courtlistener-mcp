"""Compare the case names citations give in the text with
CourtListener's."""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from eyecite.utils import DISALLOWED_NAMES

# Similarity below which the text's case name is shown next to
# CourtListener's (volume, reporter and page match, but the name does not).
CASE_NAME_MATCH_THRESHOLD = 0.8


_VS_PATTERN = re.compile(r"\b(vs?\.?|versus)\b", re.IGNORECASE)
_NON_WORD_PATTERN = re.compile(r"[^\w\s]")
_WHITESPACE_PATTERN = re.compile(r"\s+")


# Generic party-name phrases drawn from eyecite's DISALLOWED_NAMES list.
# Only the lowercase-in-source entries are party terms worth stripping
# ("state", "united states", etc.); the capitalized AG-surname entries in
# that list exist for eyecite's own extraction filter, not for
# name-weight adjustment. Sorted longest-first so multi-word phrases
# (e.g. "united states") match before their single-word overlaps.
_STOP_PHRASES: tuple[tuple[str, ...], ...] = tuple(
    sorted(
        (tuple(p.split()) for p in DISALLOWED_NAMES if p == p.lower()),
        key=len,
        reverse=True,
    )
)


def normalize_case_name(name: str | None) -> str:
    """Normalize a case name for comparison.

    Lowercases, collapses ``v.``/``vs.``/``versus`` to ``v``, strips
    punctuation, and collapses whitespace. Returns empty string for
    None/empty input.
    """
    if not name:
        return ""
    s = name.lower()
    s = _VS_PATTERN.sub("v", s)
    s = _NON_WORD_PATTERN.sub(" ", s)
    s = _WHITESPACE_PATTERN.sub(" ", s).strip()
    return s


def _strip_generic_party_terms(normalized: str) -> str:
    """Drop tokens matching generic party phrases (e.g. "united states").

    Operates on an already-normalized string (lowercase, punctuation
    stripped). Multi-word phrases are matched greedily against contiguous
    token runs.
    """
    tokens = normalized.split()
    out: list[str] = []
    i = 0
    while i < len(tokens):
        for phrase in _STOP_PHRASES:
            n = len(phrase)
            if tuple(tokens[i : i + n]) == phrase:
                i += n
                break
        else:
            out.append(tokens[i])
            i += 1
    return " ".join(out)


def case_name_similarity(a: str | None, b: str | None) -> float:
    """Return a 0.0-1.0 similarity score between two case names.

    Generic party phrases from eyecite's DISALLOWED_NAMES (e.g.
    ``"united states"``, ``"state"``, ``"people"``) are stripped before
    token comparison so the signal comes from the discriminating parts
    of the name, not shared prosecutorial prefixes. Combines token-set
    Jaccard with a subset boost (short form contained in long form
    scores 1.0) and falls back to character-level ``difflib`` ratio for
    non-tokenizable edge cases. Returns 0.0 if either side normalizes
    to empty.
    """
    na, nb = normalize_case_name(a), normalize_case_name(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    # Prefer comparing the discriminating tokens. Fall back to the
    # unstripped forms when stripping empties one side (e.g. a name made
    # entirely of generic terms).
    sa, sb = _strip_generic_party_terms(na), _strip_generic_party_terms(nb)
    if not sa or not sb:
        sa, sb = na, nb
    ta, tb = set(sa.split()), set(sb.split())
    if ta and tb:
        smaller, larger = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
        if smaller.issubset(larger):
            return 1.0
        jaccard = len(ta & tb) / len(ta | tb)
    else:
        jaccard = 0.0
    return max(jaccard, SequenceMatcher(None, sa, sb).ratio())


def auto_resolve_identical_clusters(
    clusters: list[dict],
) -> dict | None:
    """If all candidate clusters have the same normalized name, pick one.

    Selection: highest ``citation_count`` (tie-break: earliest
    ``date_filed``). Returns the chosen cluster, or None if names differ.
    """
    if len(clusters) < 2:
        return None
    names = {normalize_case_name(c.get("case_name")) for c in clusters}
    names.discard("")
    if len(names) != 1:
        return None

    def sort_key(c: dict) -> tuple[int, str]:
        # Negative citation_count so higher counts sort first; ascending
        # date_filed so the earliest wins on ties.
        return (-(c.get("citation_count") or 0), c.get("date_filed") or "")

    return sorted(clusters, key=sort_key)[0]

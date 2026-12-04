# Citation statuses and report format

## What each status means

Each entry in the `cases` list of the JSON result has a `status`.

| `status` | Meaning | What to do |
| --- | --- | --- |
| `found` | The citation resolves to a case on CourtListener. | Report as verified, with the `case_name`, `date_filed`, and a link built from `cluster_id`. |
| `found` with `name_in_text` | The reporter citation is real, but the case name in the text (`name_in_text`) differs significantly from the case at that citation (`case_name`). A note points these out. | Flag it and show both names. Often the citation is wrong or mixed up, but CourtListener's name can be incomplete or differ from the opinion's caption, so don't call it fabricated on the name alone. |
| `not_found` | No case at that citation on CourtListener. This also happens to real cases whose citation CourtListener doesn't list. | Search for the case once by distinctive words from its name. Report as "not found on CourtListener", not as "fake", unless the follow-up also finds nothing and the user understands the limit. |
| `ambiguous` | The citation matches more than one case, listed in `candidates`. | Use the case name or year in the text to pick the right one. If you can't, list the candidates. |
| `invalid` | The citation could not be parsed. | Show the text as written and ask the user to check the format. |
| `unresolvable` | The citation could not be tied to a case, for example a slip opinion cited without a page. | Report it and give the `reason`. |
| `error` | The lookup returned an unexpected status (`api_status`). | Report it as not checked. |
| `pending` | Not yet verified; the job hit its batch limit. | Continue with `resume_citation_analysis`. |

A `found` entry whose `auto_resolved_from` lists other cluster ids matched
several copies of the same case; the most-cited one is shown.

## Links

A case's page is `https://www.courtlistener.com/opinion/<cluster_id>/<slug>/`.
Any slug of letters, digits and hyphens works, such as the case name in
lowercase with hyphens, or just `x`.

## Counts in the output

`counts` in the result gives:

- `occurrences`: each time a citation appears in the text.
- `case_citations`: distinct volume, reporter, and page strings. One case
  cited three times is one string.
- `clusters`: distinct CourtListener cases matched. Several strings can point
  to the same case.

Use these terms when you give counts, so the numbers match the tool output.

## Only case citations are verified

`analyze_citations` verifies case citations against CourtListener's case law.
Statutes, regulations, and secondary sources are extracted but not verified;
they are listed under `statutes`. Say so in the report if the text contains
them.

## Report template

Start with one sentence: how many unique case citations were checked and how
many need attention. Then the table, problems first.

| # | Citation as written | Result | Case on CourtListener | Note |
| --- | --- | --- | --- | --- |
| 1 | *Smith v. Jones*, 123 F.3d 456 | Name mismatch | [*Doe v. Roe*](https://www.courtlistener.com/...) (9th Cir. 1997) | The citation exists but belongs to a different case. |
| 2 | 999 U.S. 999 | Not found | None | No case at this citation; name search also found nothing. |
| 3 | 573 U.S. 208 | Found | [*Alice Corp. v. CLS Bank*](https://www.courtlistener.com/...) (U.S. 2014) | |

The rows above show the format only. Fill the table from the tool output, never
from memory, and build each link from the case's `cluster_id`.

End with what the check does not cover: it confirms each case exists at its
citation, not that the case supports the proposition it is cited for.

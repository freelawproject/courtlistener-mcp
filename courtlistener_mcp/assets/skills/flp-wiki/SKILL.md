---
name: flp-wiki
description: >-
  How the Free Law Project wiki (wiki.free.law) is organized, how to find and
  read its pages, and how to write them: its Markdown extensions (wiki links,
  alerts, tabs, buttons, collapsible sections, lead paragraphs, @mentions) and
  data sources that fill `[[ key ]]` placeholders from a JSON URL. Use before
  proposing a new wiki page or an edit with `wiki_propose_new_page` or
  `wiki_propose_edit`, or when a page's source has syntax you don't recognize.
---

# Free Law Project wiki

## How it's organized

- Every page sits in a directory. A page's **path** is its directory path
  plus its slug, such as `help/markdown-syntax`, and its URL is
  `https://wiki.free.law/c/<path>`.
- Directories can nest. A directory sets who can read and edit the pages in
  it, and a new page takes those settings from its directory. Pages can't be
  created at the top level.
- The slug comes from the title, so renaming a page changes its path. Old
  paths and old links keep working through redirects.
- Some pages are public; others are visible only to Free Law Project staff
  or to the people they're shared with. The tools show only what the user
  can read.

## Finding and reading pages

- `wiki_search` is the usual starting point. Its query takes quoted phrases,
  `-word` to exclude a word, `title:word`, and `in:<directory path>` to stay
  in one directory.
- `wiki_list_pages` lists every page the user can read, by directory. Use it
  to see the wiki's layout, not to find a topic.
- `wiki_read_page` takes a path, a page URL, or a link from page content.
  By default it returns the page as readers see it: placeholders filled in
  and wiki links resolved. With `raw: true` it returns the source.
- Directories aren't pages. To see what's in one, search with
  `in:<directory path>`.

## Writing pages

- **Start from the source.** Before editing, read the page with
  `raw: true`. Never build an edit from a normal read: it would replace
  `[[ key ]]` placeholders with today's values and `#path` links with
  plain links.
- **Prefer small edits.** For a change to part of a page, send `edits`
  (`{old, new}` pairs, each `old` unique in the source) rather than the
  whole `content`. Pass the read's `revision` as `base_revision`.
- **The user saves, not you.** If `wiki_propose_edit` and
  `wiki_propose_new_page` aren't available, this sign-in can only read;
  the user has to connect with OAuth to edit.
- **Locks.** Opening a page in the wiki's own editor locks it for up to 30
  minutes, and saving a proposed edit fails while it's locked; the review
  view says who holds the lock and until when. Leaving the editor without
  saving doesn't release the lock, and the user's own open editor counts.
  The proposal is kept, so the user can click Save again once the lock
  lapses. If the editor is saved instead, the page has a new revision and
  the proposal can't be saved: read the page again with `raw: true` and
  propose the edit again.
- **Images and files** can't be uploaded through these tools. An image can
  only be linked by URL: `![Alt text](https://...)`.
- Raw HTML is limited to a small set of tags and the rest is stripped when
  the page renders. Use
  Markdown and the syntax below, not HTML, apart from `<details>` and the
  lead paragraph.

## Wiki syntax

Standard Markdown works: headings (`##` to `####`; the page title is the
H1, so don't add one), bold, italics, `~~strikethrough~~`, lists,
`- [ ]` task lists, tables, blockquotes, `---` rules and fenced code with a
language name for highlighting. The wiki adds the following.

### Links to other pages

Write `#` and the page's path: `#help/markdown-syntax`. The directory can be
left off when the slug is unique: `#markdown-syntax`. Add a section anchor
with a second `#`: `#help/markdown-syntax#code-blocks`. Each renders as a
link titled with the page's title. To choose the text, use
`[link text](#help/markdown-syntax)`.

- A path that doesn't exist, or that the reader can't see, renders as a
  red link. Check paths with
  `wiki_search` before using them.
- Pasted page URLs (`https://wiki.free.law/c/...` or `/c/...`) are rewritten
  to `#path` form on save.
- A `#` followed directly by lowercase letters or digits is read as a
  link, so don't write hashtags or `#123`-style numbers in prose. Text in
  code spans and code blocks is never treated as a link.

### @mentions

`@username` in a page or its change message emails that user. Every save
emails everyone mentioned anywhere in the page, even inside code, so an
edit to a page that already has mentions emails those people again; tell
the user before proposing one. Only add a mention when the user asks for
one.

### Alerts

A blockquote whose first line is `[!NOTE]`, `[!TIP]`, `[!IMPORTANT]`,
`[!WARNING]` or `[!CAUTION]`:

```markdown
> [!WARNING]
> Deploys are frozen until Monday.
```

### Button links

Put `{button}`, `{button-outline}` or `{button-danger}` straight after a
link: `[Get started](https://example.com){button}`.

### Lead paragraph

A larger opening summary. It only applies as the very first thing in the
page:

```html
<p class="lead">
One or two sentences that introduce the page.
</p>
```

### Tabs

For alternatives side by side, such as one step per platform or one call
per language. Between `{% tabs %}` and `{% endtabs %}`, each level-one
heading starts a tab and names it:

````markdown
{% tabs %}

# macOS

```bash
brew install foo
```

# Linux

```bash
sudo apt install foo
```

{% endtabs %}
````

- The content must start with a `#` heading, or the group is left as
  plain text.
- Tab names are plain text, and names must be unique within a group.
  Groups that share a name switch together, so reuse names such as
  "macOS" across a page's groups.
- Inside a list item, indent the whole group to the item's text.

### Collapsible sections

````markdown
<details>
<summary>Full error log</summary>

Any **Markdown** here, including code blocks.

</details>
````

Put each tag on its own line, with a blank line after `</summary>` and
before `</details>`. The summary is plain text. Add `open` to start
expanded: `<details open>`. Sections can nest.

## Data sources

A page can name a JSON URL as its data source. When the page is viewed, the
wiki fetches the URL and replaces `[[ key ]]` placeholders with values from
the response.

- **Setting one:** pass `data_source_url` and, optionally,
  `data_source_ttl` (seconds to cache, 10 to 86400; the default is 300) to
  `wiki_propose_new_page` or `wiki_propose_edit`. Reading a page you can
  edit shows its current ones.
- **Allowed domains only.** The wiki fetches only from domains on its
  allowlist, which by default is just `www.courtlistener.com`, matched
  exactly (`courtlistener.com` is refused). A proposal with any other
  domain is refused. Don't try to work around it; tell the user the domain
  has to be approved.
- **The URL must work without signing in.** The wiki fetches it
  anonymously, so it has to be a public JSON endpoint that answers within
  5 seconds with at most 100 KB. Most of CourtListener's REST API (search,
  dockets, opinions and so on) needs a token, so it can't be a data
  source. A failed fetch doesn't show an error: every placeholder is just
  left as written.
- **Placeholders:** `[[ total ]]`, or dot notation for nested objects:
  `[[ stats.open ]]`. Dot notation only goes into objects: arrays can't be
  indexed, so `[[ count ]]` works but `[[ results.0.name ]]` doesn't.
  Integers get thousands separators, years and IDs included (`2,026`).
- **Values are Markdown.** They're substituted before the page renders, so
  `*`, `_` and links in a value take effect. To show a value literally, put
  its placeholder in a code span.
- **Misses show.** A key that's missing or `null` leaves the placeholder as
  written, which makes typos easy to spot. Placeholders in code are never
  replaced, so you can document the syntax itself.
- The response is cached for the TTL and shared by every page using the same
  URL. If the source goes down, the last values are shown for up to three
  times the TTL.

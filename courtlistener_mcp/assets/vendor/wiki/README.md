# The wiki's stylesheets and scripts

Copies of files the [wiki](https://wiki.free.law) serves in production, unchanged. The wiki edit review view (`html/wiki-edit.html`) shows previews the wiki renders, and inlines these so a preview looks and behaves as the page does on the wiki:

- `css/tailwind_styles.css`: the wiki's whole built stylesheet. Page content is styled by its `.wiki-content` rules. It carries Tailwind's MIT notice.
- `css/highlight.css`: token colors for highlighted code.
- `js/highlight.min.js`: highlight.js, with its BSD-3-Clause notice.
- `js/code-blocks.js`: the wiki's script that highlights code blocks and builds the tab bars of `{% tabs %}` groups.

`sources.json` records the production URL and SHA-256 of each.

Don't edit them here. `scripts/sync_wiki_assets.py` copies them from production, and lists which files to copy; run it to update them or to add one, read the diff, and commit it. The scripts run in the view that holds the Save button, so an update deserves a look. CI runs the script with `--check` on a schedule and opens an issue when production has moved on.

The files are kept byte for byte: `.gitattributes` turns off line-ending conversion for this directory, and pre-commit skips it.

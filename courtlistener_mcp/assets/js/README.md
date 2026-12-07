# Vendored scripts

## `ext-apps-2.1.0.js`

The MCP Apps SDK, `@modelcontextprotocol/ext-apps` 2.1.0: its self-contained build, `dist/src/app-with-deps.js` in the [npm package](https://www.npmjs.com/package/@modelcontextprotocol/ext-apps/v/2.1.0), unmodified (sha256 `3658a17c8bd745361ed02aabc5eaacad27c13b2d39cba27c9773900e0a8e727f`). It's inlined into the review view, so the view loads nothing from elsewhere. Its license, from the same package, is in `ext-apps-2.1.0.LICENSE`. It bundles zod and content-type, whose MIT licenses are in `ext-apps-2.1.0.THIRD-PARTY.txt`.

To update it, replace the file with the new version's `app-with-deps.js`, rename it and its license, and change the `{{ js/... }}` placeholder in `html/wiki-edit.html`.

"""Tests for the wiki edit review view, run in a headless browser with a
stand-in for the MCP Apps SDK's ``App``: the preview sanitizer, links, and
what the user and the model are told after each save and discard.

They need Chromium (``playwright install chromium``). Without it they're
skipped, unless ``REQUIRE_BROWSER`` is set, as in CI's view job, where a
missing browser fails them instead."""

import os
import re

import pytest

from courtlistener_mcp.lib.views import WIKI_EDIT_VIEW
from courtlistener_mcp.lib.wiki_edits import (
    GONE_MESSAGE,
    MAYBE_SAVED_MESSAGE,
    PROPOSAL_META_KEY,
    PROPOSE_AGAIN,
    RETRY_HINT,
)
from courtlistener_mcp.server.middleware import RECONNECT_MESSAGE

playwright = pytest.importorskip("playwright.sync_api")

# Stands in for the SDK: records what the view asks of the host, and
# answers tool calls from window.answers, a list per tool of results, or
# {reject: message} to fail the call, {hang: true} never to answer, or
# {delay: ms, result} to answer late.
STUB_APP = """
window.calls = []; window.model = []; window.opened = []; window.answers = {};
globalThis.App = class {
  constructor() { window.app = this; }
  async connect() {}
  getHostContext() { return null; }
  async callServerTool({ name, arguments: args }) {
    window.calls.push({ name, args });
    const answer = (window.answers[name] || []).shift();
    if (!answer) throw new Error("no answer");
    if (answer.hang) return new Promise(() => {});
    if (answer.delay) {
      return new Promise((resolve) => setTimeout(() => resolve(answer.result), answer.delay));
    }
    if (answer.reject) throw new Error(answer.reject);
    return answer;
  }
  async updateModelContext({ content }) { window.model.push(content[0].text); }
  async openLink({ url }) { window.opened.push(url); }
};
"""

SDK_SCRIPT = re.compile(r'<script type="module">.*?</script>', re.S)


def view_html() -> str:
    """The view as served, with the stand-in in place of the SDK."""
    html = WIKI_EDIT_VIEW.html()
    stub = f'<script type="module">{STUB_APP}</script>'
    return SDK_SCRIPT.sub(lambda m: stub, html, count=1)


def proposal(**changes) -> dict:
    return {
        "action": "edit",
        "token": "t" * 32,
        "path": "eng/deploys",
        "url": "https://wiki.free.law/c/eng/deploys",
        "title": "Deploys",
        "new_title": "Deploys",
        "base_revision": 3,
        "change_message": "x",
        "new_source": "new\n",
        "old_source": "old\n",
        "new_preview": "<p>new</p>",
        "old_preview": "<p>old</p>",
        "diff": "--- a\n+++ b\n@@ -1 +1 @@\n-old\n+new",
        "data_source": {},
    } | changes


def text(value: str) -> dict:
    return {"content": [{"type": "text", "text": value}]}


def error(value: str) -> dict:
    return text(value) | {"isError": True}


SAVED = text('{"path": "eng/deploys", "title": "Deploys", "revision": 4}')
GONE = error(f"{GONE_MESSAGE}: it expired, or was already saved.")
DISCARDED = text(
    '{"message": "Discarded. Nothing was saved.", "discarded": true, '
    '"maybe_saved": false}'
)


@pytest.fixture(scope="module")
def browser():
    try:
        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch()
            yield browser
            browser.close()
    except playwright.Error as exc:
        if os.environ.get("REQUIRE_BROWSER"):
            raise
        pytest.skip(f"no browser: {exc}")


class View:
    def __init__(self, page):
        self.page = page
        self.requests = []
        page.on("request", lambda r: self.requests.append(r.url))

    def show(self, p=None, answers=None):
        self.page.evaluate("a => { window.answers = a; }", answers or {})
        self.page.evaluate(
            "([key, p]) => app.ontoolresult({ _meta: { [key]: p } })",
            [PROPOSAL_META_KEY, p or proposal()],
        )

    def click(self, button):
        self.page.click(f"#{button}")
        self.page.wait_for_function(
            "() => !document.querySelector('#status').textContent"
            ".endsWith('…')"
        )

    def status(self) -> str:
        return self.page.inner_text("#status")

    def model(self) -> list[str]:
        return self.page.evaluate("window.model")

    def enabled(self, button) -> bool:
        return self.page.is_enabled(f"#{button}")


@pytest.fixture
def view(browser):
    page = browser.new_page()
    page.clock.install()
    page.set_content(view_html())
    page.wait_for_function("() => window.app !== undefined")
    yield View(page)
    page.close()


HOSTILE = [
    "<script>window.pwned = 1</script>",
    '<img src="https://evil.test/i.png" onerror="window.pwned = 2">',
    '<svg onload="window.pwned = 3"><image href="https://evil.test/s"/></svg>',
    '<iframe src="https://evil.test/f"></iframe>',
    '<a id="js" href="javascript:window.pwned = 4">x</a>',
    '<a id="tab" href="java\tscript:window.pwned = 5">x</a>',
    '<a id="data" href="data:text/html,hi">x</a>',
    '<style>* { display: none }</style><link rel="stylesheet" '
    'href="https://evil.test/c.css">',
    '<object data="https://evil.test/o"></object>',
    '<form action="https://evil.test"><button>Save edit</button></form>',
    '<meta http-equiv="refresh" content="0;url=https://evil.test">',
    '<base href="https://evil.test/">',
    '<video src="https://evil.test/v.mp4" autoplay></video>',
    '<input type="image" src="https://evil.test/b.png">',
    "<dialog open>Click Save</dialog>",
    '<div popover="manual" id="p">over</div>',
    '<img srcset="https://evil.test/1x.png 1x">',
    '<table background="https://evil.test/t.png"><tr><td>x</td></tr></table>',
    '<div style="position: fixed; inset: 0; z-index: 9">cover</div>',
    # The wiki's stylesheet is in the preview, and so are its utility
    # classes, which the wiki lets a page put on a span.
    '<span class="fixed inset-0 z-50 block">cover</span>',
    '<p onclick="window.pwned = 6" onmouseover="window.pwned = 7">p</p>',
    '<math><mi xlink:href="javascript:window.pwned = 8">m</mi></math>',
    '<template><img src=x onerror="window.pwned = 9"></template>',
    '<noscript><p title="</noscript><img src=x onerror=window.pwned=10>">'
    "</p></noscript>",
]


# As the wiki renders a page: a heading, an alert, a {% tabs %} group of two
# panels, a code block and a button link.
WIKI_PAGE = """
<h2 id="steps">Steps</h2>
<div class="markdown-alert markdown-alert-note">
<p class="markdown-alert-title">Note</p>
<p>Takes five minutes.</p>
</div>
<div class="content-tabs">
<div class="content-tab-panel" data-label="macOS"><p>Use Homebrew.</p></div>
<div class="content-tab-panel" data-label="Linux"><p>Use apt.</p></div>
</div>
<pre><code class="language-python">def deploy(): return 1</code></pre>
<p><a href="https://free.law/x" class="btn btn-primary">Open</a></p>
"""

# What the new preview shows of WIKI_PAGE.
INSPECT_PREVIEW = """() => {
  const root = document.querySelector('#new-preview').shadowRoot;
  const style = (selector) => getComputedStyle(root.querySelector(selector));
  return {
    headingRule: style('h2').borderBottomWidth,
    alertRule: style('.markdown-alert-note').borderLeftWidth,
    highlighted: root.querySelectorAll('pre code [class^="hljs-"]').length,
    tabs: [...root.querySelectorAll('[role="tab"]')].map(t => t.textContent),
    hidden: [...root.querySelectorAll('.content-tab-panel')]
      .map(panel => panel.hidden),
    copyButton: style('.copy-code-btn').display,
  };
}"""


class TestPreview:
    def test_a_preview_is_styled_and_enhanced_as_on_the_wiki(self, view):
        """The wiki's stylesheet and scripts, copied into the view, do to a
        preview what they do to the page."""
        view.show(proposal(new_preview=WIKI_PAGE))
        view.page.click('.tab[data-tab="new-preview"]')
        found = view.page.evaluate(INSPECT_PREVIEW)
        # Rules only the wiki's stylesheet has.
        assert found["headingRule"] == "1px"
        assert found["alertRule"] == "4px"
        # Its script highlighted the code and built the tab bar.
        assert found["highlighted"] > 0
        assert found["tabs"] == ["macOS", "Linux"]
        assert found["hidden"] == [False, True]
        assert found["copyButton"] == "none"
        view.page.evaluate(
            """() => document.querySelector('#new-preview').shadowRoot
              .querySelectorAll('[role="tab"]')[1].click()"""
        )
        assert view.page.evaluate(INSPECT_PREVIEW)["hidden"] == [True, False]

    def test_the_wikis_styles_stay_in_the_preview(self, view):
        """Its stylesheet resets every element's border and sets its own
        fonts; none of that reaches the view's own elements."""
        view.show(proposal(new_preview=WIKI_PAGE))
        outside = view.page.evaluate(
            """() => ({
              saveBorder: getComputedStyle(
                document.querySelector('#save')).borderTopWidth,
              heading: getComputedStyle(
                document.querySelector('#heading')).fontFamily,
            })"""
        )
        assert outside["saveBorder"] == "1px"
        assert "Charter" not in outside["heading"]

    def test_a_preview_the_wikis_script_chokes_on_still_shows(self, view):
        view.page.evaluate(
            "() => { globalThis.enhanceCodeBlocks = () => { throw 1; }; }"
        )
        view.show(proposal(new_preview="<p>still here</p>"))
        assert "still here" in view.page.evaluate(
            """() => document.querySelector('#new-preview').shadowRoot
              .querySelector('.content').textContent"""
        )

    def test_hostile_html_runs_loads_and_covers_nothing(self, view):
        view.show(proposal(new_preview="".join(HOSTILE)))
        view.page.click('.tab[data-tab="new-preview"]')
        assert view.page.evaluate("window.pwned") is None
        assert not [url for url in view.requests if url.startswith("http")]
        found = view.page.evaluate(
            """() => {
              // The page's content, apart from the view's own styles.
              const root = document.querySelector('#new-preview').shadowRoot
                .querySelector('.content');
              const all = [...root.querySelectorAll('*')];
              return {
                handlers: all.flatMap(el => [...el.attributes])
                  .filter(a => a.name.startsWith('on')).length,
                tags: [...new Set(all.map(el => el.localName))].sort(),
                hrefs: all.map(el => el.getAttribute('href'))
                  .filter(Boolean),
                styled: all.filter(el => el.hasAttribute('style')).length,
              };
            }"""
        )
        assert found["handlers"] == 0
        assert found["styled"] == 0
        for tag in ("script", "iframe", "svg", "style", "form", "dialog"):
            assert tag not in found["tags"]
        assert all(
            h.startswith(("https:", "http:", "#")) for h in found["hrefs"]
        )
        # Save is still what's under the pointer where it is.
        assert view.page.evaluate(
            """() => {
              const save = document.querySelector('#save');
              const box = save.getBoundingClientRect();
              return document.elementFromPoint(
                box.x + box.width / 2, box.y + box.height / 2) === save;
            }"""
        )

    def test_a_task_list_checkbox_is_kept_disabled(self, view):
        view.show(
            proposal(new_preview='<li><input type="checkbox" checked> a</li>')
        )
        assert view.page.evaluate(
            """() => document.querySelector('#new-preview').shadowRoot
              .querySelector('input').disabled"""
        )


class TestLinks:
    def show_link(self, view):
        view.show(proposal(new_preview='<p><a id="l" href="other">o</a></p>'))
        view.page.click('.tab[data-tab="new-preview"]')
        return view.page.locator("#new-preview a#l")

    def test_a_click_opens_it_through_the_host(self, view):
        self.show_link(view).click()
        assert view.page.evaluate("window.opened") == [
            "https://wiki.free.law/c/eng/other"
        ]

    def test_a_middle_click_does_too(self, view):
        self.show_link(view).click(button="middle")
        assert len(view.page.evaluate("window.opened")) == 1

    def test_a_right_click_doesnt(self, view):
        self.show_link(view).click(button="right")
        assert view.page.evaluate("window.opened") == []


class TestSave:
    def test_a_save(self, view):
        view.show(answers={"wiki_confirm_edit": [SAVED]})
        view.click("save")
        assert view.status() == "Saved as revision 4."
        assert "revision 4" in view.model()[-1]
        assert not view.enabled("save")

    def test_a_save_after_it_expired(self, view):
        view.show(answers={"wiki_confirm_edit": [GONE]})
        view.click("save")
        assert view.status().startswith(
            "This change is no longer waiting to be saved. It expired,"
        )
        assert "no longer waiting" in view.model()[-1]
        assert not view.enabled("save")

    def test_a_kept_save_that_expires_before_the_next_try(self, view):
        kept = error(
            f"{MAYBE_SAVED_MESSAGE}. The wiki couldn't take the change (HTTP "
            f"502): Bad Gateway. If it was, saving again will say so. "
            f"{RETRY_HINT}"
        )
        view.show(answers={"wiki_confirm_edit": [kept, GONE]})
        view.click("save")
        assert view.enabled("save")
        view.click("save")
        assert "may have gone through" in view.status()
        assert "may have gone through" in view.model()[-1]
        assert not view.enabled("save")

    def test_a_lost_answer_then_gone_may_have_saved(self, view):
        view.show(
            answers={"wiki_confirm_edit": [{"reject": "timed out"}, GONE]}
        )
        view.click("save")
        assert "It may have been saved" in view.status()
        view.click("save")
        assert "may have gone through" in view.status()
        assert "may have gone through" in view.model()[-1]

    def test_a_refusal_before_the_take_keeps_save(self, view):
        refusal = f"{RECONNECT_MESSAGE} to use `wiki_confirm_edit`."
        view.show(answers={"wiki_confirm_edit": [error(refusal), GONE]})
        view.click("save")
        assert view.status() == refusal
        assert view.enabled("save")
        view.click("save")
        assert "may have gone through" not in view.status()

    def test_an_unknown_error_keeps_save_but_hedges_after(self, view):
        view.show(answers={"wiki_confirm_edit": [error("Unknown tool"), GONE]})
        view.click("save")
        assert view.enabled("save")
        view.click("save")
        assert "may have gone through" in view.status()

    def test_a_final_failure(self, view):
        final = error(
            f"The wiki refused the change (HTTP 409): changed. {PROPOSE_AGAIN}"
        )
        view.show(answers={"wiki_confirm_edit": [final]})
        view.click("save")
        assert view.status().endswith(PROPOSE_AGAIN)
        assert not view.enabled("save")
        assert "nothing was saved" in view.model()[-1]


class TestDiscard:
    def test_a_discard(self, view):
        view.show(answers={"wiki_discard_edit": [DISCARDED]})
        view.click("discard")
        assert view.status() == "Discarded. Nothing was saved."

    def test_a_discard_the_server_refused(self, view):
        view.show(answers={"wiki_discard_edit": [error("store down")]})
        view.click("discard")
        assert "the server couldn't be told (store down)" in view.status()
        assert "no longer waiting" not in view.status()

    def test_a_discard_that_never_hears_back(self, view):
        view.show(answers={"wiki_discard_edit": [{"hang": True}]})
        view.page.click("#discard")
        view.page.clock.run_for(21_000)
        view.page.wait_for_function(
            "() => !document.querySelector('#status').textContent"
            ".endsWith('…')"
        )
        assert "couldn't be told" in view.status()

    def test_after_a_lost_answer(self, view):
        view.show(
            answers={
                "wiki_confirm_edit": [{"reject": "timed out"}],
                "wiki_discard_edit": [{"reject": "timed out"}],
            }
        )
        view.click("save")
        view.click("discard")
        assert "may have gone through" in view.status()

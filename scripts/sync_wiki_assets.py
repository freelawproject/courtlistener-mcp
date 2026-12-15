"""Copy the wiki's built stylesheets and scripts into this repo.

The wiki edit review view shows previews the wiki renders, so it styles
them with the wiki's own files. A view can't load them from the wiki (hosts
show it in a sandboxed frame), so they're copied here, unchanged, and
inlined into the page. This script makes the copies:

    python scripts/sync_wiki_assets.py          # copy them
    python scripts/sync_wiki_assets.py --check  # only compare

To copy another file, add its path to ``FILES``, run the script, and use
the copy in the view with a ``{{ vendor/wiki/... }}`` placeholder.

The files come from production. Its file names carry a hash of their
content that changes when they do (``tailwind_styles.38ebcdbac794.css``),
so each registered path is looked up in the wiki's static manifest first.
``sources.json``, written beside the copies, records the URL and SHA-256 of
each, so a copy edited by hand fails the tests without the network.

``--check`` writes nothing and exits 1 if a copy differs from production.
Either way, the script exits 2 if production can't be reached.
CI runs it on a schedule and on changes to the copies. Updating them is a
pull request like any other, so what changed gets read: the scripts run in
the view that holds the Save button.

Only the standard library is used, so the script runs without the project
installed.
"""

import argparse
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin
from urllib.request import Request, urlopen

BASE_DIR = Path(__file__).parents[1]
VENDOR_DIR = BASE_DIR / "courtlistener_mcp" / "assets" / "vendor" / "wiki"
SOURCES = "sources.json"
# Written by hand, and left alone.
KEPT = {"README.md"}

STATIC_URL = "https://storage.wiki.free.law/static/"
MANIFEST_URL = urljoin(STATIC_URL, "staticfiles.json")

# The wiki's static files to copy, by the path its templates name them by
# (``{% static 'css/highlight.css' %}``). Each is copied to the same path
# under VENDOR_DIR.
FILES = (
    # The whole built stylesheet; page content is styled by its
    # .wiki-content rules.
    "css/tailwind_styles.css",
    # Token colors for highlighted code.
    "css/highlight.css",
    "js/highlight.min.js",
    # Highlights code blocks and builds {% tabs %} groups' tab bars.
    "js/code-blocks.js",
)

USER_AGENT = "courtlistener-mcp sync_wiki_assets"

# Each registered file's production URL and content, by its path.
Fetched = dict[str, tuple[str, bytes]]


def http_get(url: str) -> bytes:
    """The body at *url*. An error status raises."""
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=30) as response:
        return response.read()


def fetch(get: Callable[[str], bytes] = http_get) -> Fetched:
    """The registered files as production serves them now."""
    hashed_names = json.loads(get(MANIFEST_URL))["paths"]
    fetched = {}
    for path in FILES:
        if path not in hashed_names:
            raise SystemExit(f"The wiki's manifest has no {path!r}.")
        url = urljoin(STATIC_URL, hashed_names[path])
        # The manifest names files under the static root. Anything else
        # isn't one of the wiki's own files.
        if not url.startswith(STATIC_URL):
            raise SystemExit(f"The manifest points {path!r} at {url!r}.")
        fetched[path] = (url, get(url))
    return fetched


def sources_text(fetched: Fetched) -> str:
    """What ``sources.json`` should say for *fetched*."""
    sources = {
        path: {"sha256": hashlib.sha256(content).hexdigest(), "url": url}
        for path, (url, content) in fetched.items()
    }
    return json.dumps(sources, indent=2, sort_keys=True) + "\n"


def expected_files(fetched: Fetched) -> dict[str, bytes]:
    """Every file the script keeps in the vendor directory, by its path
    there."""
    files = {path: content for path, (_, content) in fetched.items()}
    files[SOURCES] = sources_text(fetched).encode()
    return files


def copies(vendor_dir: Path) -> dict[str, Path]:
    """The files in *vendor_dir* the script answers for, by their path
    there."""
    if not vendor_dir.is_dir():
        return {}
    found = {
        copy.relative_to(vendor_dir).as_posix(): copy
        for copy in sorted(vendor_dir.rglob("*"))
        if copy.is_file()
    }
    return {path: copy for path, copy in found.items() if path not in KEPT}


def stale(fetched: Fetched, vendor_dir: Path) -> list[str]:
    """What differs between *vendor_dir* and production, one line each."""
    expected = expected_files(fetched)
    found = copies(vendor_dir)
    problems = []
    for path, content in expected.items():
        if path not in found:
            problems.append(f"{path}: missing")
        elif found[path].read_bytes() != content:
            problems.append(f"{path}: differs from production")
    for path in found:
        if path not in expected:
            problems.append(f"{path}: not a registered file")
    return problems


def write(fetched: Fetched, vendor_dir: Path) -> None:
    """Make *vendor_dir* hold exactly the registered files."""
    expected = expected_files(fetched)
    for path, copy in copies(vendor_dir).items():
        if path not in expected:
            copy.unlink()
    for path, content in expected.items():
        copy = vendor_dir / path
        copy.parent.mkdir(parents=True, exist_ok=True)
        # Bytes, so nothing about the file changes on the way in.
        copy.write_bytes(content)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Copy the wiki's built stylesheets and scripts into "
        "this repo, or check that the copies match production."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="write nothing; exit 1 if a copy differs from production",
    )
    args = parser.parse_args(argv)
    try:
        fetched = fetch()
    except OSError as exc:
        print(f"Couldn't fetch the wiki's files from production: {exc}")
        return 2
    problems = stale(fetched, VENDOR_DIR)
    if args.check:
        if not problems:
            print("The copies of the wiki's files match production.")
            return 0
        print("The copies of the wiki's files are out of date:")
        for problem in problems:
            print(f"  {problem}")
        print(
            "Run 'python scripts/sync_wiki_assets.py', read the diff, and "
            "commit the changes."
        )
        return 1
    write(fetched, VENDOR_DIR)
    if not problems:
        print("Nothing to update.")
    for problem in problems:
        print(f"Updated {problem.partition(':')[0]}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

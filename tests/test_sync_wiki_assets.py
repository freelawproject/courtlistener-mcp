"""Tests for the copies of the wiki's stylesheets and scripts, and the
script that makes them, ``scripts/sync_wiki_assets.py``. None use the
network: the script's fetches are answered by a stand-in for production."""

import hashlib
import importlib.util
import json
from pathlib import Path
from urllib.error import URLError

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "sync_wiki_assets.py"


@pytest.fixture(scope="module")
def sync():
    spec = importlib.util.spec_from_file_location("sync_wiki_assets", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Production:
    """Stands in for the wiki's static files: a manifest and the files it
    names, by URL."""

    def __init__(self, sync, contents: dict[str, bytes]):
        self.requested: list[str] = []
        self.pages: dict[str, bytes] = {}
        paths = {}
        for path, content in contents.items():
            stem, _, suffix = path.rpartition(".")
            digest = hashlib.md5(content).hexdigest()[:12]
            paths[path] = f"{stem}.{digest}.{suffix}"
            self.pages[sync.STATIC_URL + paths[path]] = content
        self.manifest = {"paths": paths}
        self.manifest_url = sync.MANIFEST_URL

    def get(self, url: str) -> bytes:
        self.requested.append(url)
        if url == self.manifest_url:
            return json.dumps(self.manifest).encode()
        return self.pages[url]


@pytest.fixture
def production(sync):
    return Production(
        sync, {path: f"/* {path} */\n".encode() for path in sync.FILES}
    )


class TestTheCopies:
    """The copies in the repo, as they are."""

    def test_each_matches_its_recorded_hash(self, sync):
        sources = json.loads((sync.VENDOR_DIR / sync.SOURCES).read_text())
        assert set(sources) == set(sync.FILES)
        for path, source in sources.items():
            content = (sync.VENDOR_DIR / path).read_bytes()
            assert hashlib.sha256(content).hexdigest() == source["sha256"], (
                f"{path} isn't the file production served. Don't edit the "
                "copies; run scripts/sync_wiki_assets.py."
            )
            assert source["url"].startswith(sync.STATIC_URL)

    def test_nothing_else_is_kept_with_them(self, sync):
        assert set(sync.copies(sync.VENDOR_DIR)) == {*sync.FILES, sync.SOURCES}

    def test_each_can_be_inlined_in_a_page(self, sync):
        """A copy goes inside a ``<style>`` or ``<script>``, so it can't
        hold what would end one early."""
        for path in sync.FILES:
            text = (sync.VENDOR_DIR / path).read_text().lower()
            closing = "</style" if path.endswith(".css") else "</script"
            assert closing not in text, path


class TestFetch:
    def test_a_file_is_found_through_the_manifest(self, sync, production):
        fetched = sync.fetch(production.get)
        assert list(fetched) == list(sync.FILES)
        url, content = fetched["css/highlight.css"]
        assert url == (
            sync.STATIC_URL + production.manifest["paths"]["css/highlight.css"]
        )
        assert content == b"/* css/highlight.css */\n"
        assert production.requested[0] == sync.MANIFEST_URL

    def test_a_file_the_manifest_lacks_stops_it(self, sync, production):
        del production.manifest["paths"]["js/code-blocks.js"]
        with pytest.raises(SystemExit, match="no 'js/code-blocks.js'"):
            sync.fetch(production.get)

    @pytest.mark.parametrize(
        "elsewhere",
        ["https://evil.test/code-blocks.js", "//evil.test/x.js", "../x.js"],
    )
    def test_a_file_outside_the_static_root_stops_it(
        self, sync, production, elsewhere
    ):
        production.manifest["paths"]["js/code-blocks.js"] = elsewhere
        with pytest.raises(SystemExit, match="points 'js/code-blocks.js'"):
            sync.fetch(production.get)
        assert not [url for url in production.requested if "evil" in url]


class TestWriteAndCheck:
    def test_writing_makes_the_copies_match(self, sync, production, tmp_path):
        fetched = sync.fetch(production.get)
        assert sync.stale(fetched, tmp_path) == [
            *(f"{path}: missing" for path in sync.FILES),
            "sources.json: missing",
        ]
        sync.write(fetched, tmp_path)
        assert sync.stale(fetched, tmp_path) == []
        for path in sync.FILES:
            assert (tmp_path / path).read_bytes() == fetched[path][1]
        sources = json.loads((tmp_path / sync.SOURCES).read_text())
        assert sources["js/highlight.min.js"] == {
            "sha256": hashlib.sha256(
                b"/* js/highlight.min.js */\n"
            ).hexdigest(),
            "url": fetched["js/highlight.min.js"][0],
        }

    def test_a_copy_is_written_byte_for_byte(self, sync, tmp_path):
        content = b"a {\r\n  color: red;  \r\n}\xef\xbb\xbf"
        contents = dict.fromkeys(sync.FILES, b"x")
        contents["css/highlight.css"] = content
        fetched = sync.fetch(Production(sync, contents).get)
        sync.write(fetched, tmp_path)
        assert (tmp_path / "css/highlight.css").read_bytes() == content

    def test_a_change_in_production_is_reported(
        self, sync, production, tmp_path
    ):
        sync.write(sync.fetch(production.get), tmp_path)
        changed = Production(
            sync,
            dict.fromkeys(sync.FILES, b"/* same */")
            | {"css/tailwind_styles.css": b"/* new */"},
        )
        problems = sync.stale(sync.fetch(changed.get), tmp_path)
        assert "css/tailwind_styles.css: differs from production" in problems
        # Its new URL and hash are recorded, so sources.json changes too.
        assert "sources.json: differs from production" in problems

    def test_an_edited_copy_is_reported(self, sync, production, tmp_path):
        fetched = sync.fetch(production.get)
        sync.write(fetched, tmp_path)
        (tmp_path / "js/code-blocks.js").write_text("alert(1)")
        assert sync.stale(fetched, tmp_path) == [
            "js/code-blocks.js: differs from production"
        ]

    def test_a_file_nobody_registered_is_reported_and_removed(
        self, sync, production, tmp_path
    ):
        fetched = sync.fetch(production.get)
        sync.write(fetched, tmp_path)
        (tmp_path / "js" / "old.js").write_text("old")
        (tmp_path / "README.md").write_text("By hand.")
        assert sync.stale(fetched, tmp_path) == [
            "js/old.js: not a registered file"
        ]
        sync.write(fetched, tmp_path)
        assert not (tmp_path / "js" / "old.js").exists()
        # The README is written by hand, and stays.
        assert (tmp_path / "README.md").read_text() == "By hand."


class TestMain:
    @pytest.fixture
    def main(self, sync, production, tmp_path, monkeypatch):
        monkeypatch.setattr(sync, "http_get", production.get)
        monkeypatch.setattr(sync, "VENDOR_DIR", tmp_path)
        # fetch()'s default was bound when the script loaded.
        monkeypatch.setattr(sync.fetch, "__defaults__", (production.get,))
        return sync.main

    def test_check_fails_until_the_copies_are_made(
        self, main, tmp_path, capsys
    ):
        assert main(["--check"]) == 1
        assert "out of date" in capsys.readouterr().out
        assert not list(tmp_path.iterdir())
        assert main([]) == 0
        assert "Updated css/tailwind_styles.css." in capsys.readouterr().out
        assert main(["--check"]) == 0
        assert "match production" in capsys.readouterr().out
        assert main([]) == 0
        assert "Nothing to update." in capsys.readouterr().out

    def test_production_out_of_reach_is_not_drift(
        self, main, sync, tmp_path, monkeypatch, capsys
    ):
        """CI opens an issue on exit 1 only, so an outage must not be 1."""

        def unreachable(url: str) -> bytes:
            raise URLError("connection refused")

        monkeypatch.setattr(sync.fetch, "__defaults__", (unreachable,))
        assert main(["--check"]) == 2
        assert main([]) == 2
        assert "Couldn't fetch" in capsys.readouterr().out
        assert not list(tmp_path.iterdir())

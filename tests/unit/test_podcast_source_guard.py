"""Unit tests for ``scripts/podcast_source_guard.py``.

A captcha or bot-wall page must never survive as a NotebookLM source: the
guard detects it in what NotebookLM indexed, deletes it, and recovers the
paper through stealth-scraper or rejects it.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

if sys.version_info < (3, 15):  # noqa: UP036 -- CI also runs 3.10-3.14 legs
    pytest.skip("podcast tooling targets Python 3.15", allow_module_level=True)

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import podcast_source_guard as guard  # noqa: E402
from podcast_source_guard import (  # noqa: E402
    Clean,
    Imported,
    Rejected,
    Scraped,
    Thin,
    Walled,
    assess,
    parse_scraped,
)

PAPER = "Background. Acute mesenteric ischaemia carries high mortality. " * 80
WALLS = {
    "cloudflare": "Just a moment...\nChecking if the site connection is secure\nRay ID: 8f2",
    "recaptcha": "Please complete the reCAPTCHA below to verify you are human. " * 3,
    "google": "Our systems have detected unusual traffic from your computer network.",
    "perimeterx": "Press & Hold to confirm you are a human (and not a bot). PerimeterX",
}


@pytest.mark.parametrize("name", sorted(WALLS))
def test_wall_pages_are_walled(name: str) -> None:
    assert isinstance(assess(WALLS[name]), Walled)


def test_real_paper_is_clean() -> None:
    assert assess(PAPER) == Clean(len(PAPER.strip()))


def test_long_paper_mentioning_captcha_is_still_clean() -> None:
    text = "CAPTCHA usability study. " + PAPER * 10
    assert isinstance(assess(text), Clean)


def test_stub_is_thin() -> None:
    assert assess("Abstract unavailable.") == Thin(len("Abstract unavailable."))


class FakeSources:
    """Indexes whatever text each URL maps to; records deletions."""

    def __init__(self, url_text: dict[str, str | None]) -> None:
        self.url_text = url_text  # None: Google refuses the add but leaves a ghost
        self.texts: dict[str, str] = {}
        self.urls: dict[str, str] = {}
        self.deleted: list[str] = []

    async def list(self, notebook_id):
        return [
            SimpleNamespace(id=sid, url=self.urls.get(sid), title=self.urls.get(sid, "t"))
            for sid in self.texts
            if sid not in self.deleted
        ]

    async def add_url(self, notebook_id, url, *, wait, wait_timeout):
        sid = f"u{len(self.texts)}"
        self.texts[sid], self.urls[sid] = self.url_text[url] or "", url
        if self.url_text[url] is None:
            raise RuntimeError("RPC ADD_SOURCE failed: rpc_code=9")
        return SimpleNamespace(id=sid)

    async def add_text(self, notebook_id, title, content, *, wait, wait_timeout):
        sid = f"t{len(self.texts)}"
        self.texts[sid] = content
        return SimpleNamespace(id=sid)

    async def get_fulltext(self, notebook_id, source_id):
        return SimpleNamespace(content=self.texts[source_id])

    async def delete(self, notebook_id, source_id):
        self.deleted.append(source_id)


def _client(url_text: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(sources=FakeSources(url_text))


@pytest.mark.asyncio
async def test_clean_url_is_kept_without_fallback(monkeypatch) -> None:
    async def no_fetch(url):
        raise AssertionError("stealth fallback must not run for a clean source")

    monkeypatch.setattr(guard, "stealth_fetch", no_fetch)
    client = _client({"https://p": PAPER})
    result = await guard.add_paper_source(client, "nb", "https://p")
    assert result == Imported("https://p", "u0", "url", len(PAPER.strip()))
    assert client.sources.deleted == []


@pytest.mark.asyncio
async def test_walled_url_is_deleted_and_replaced_by_stealth_text(monkeypatch) -> None:
    async def fetch(url):
        return "The paper", PAPER

    monkeypatch.setattr(guard, "stealth_fetch", fetch)
    client = _client({"https://p": WALLS["recaptcha"]})
    result = await guard.add_paper_source(client, "nb", "https://p")
    assert isinstance(result, Imported) and result.via == "stealth-text"
    assert client.sources.deleted == ["u0"]
    assert set(client.sources.texts) - set(client.sources.deleted) == {result.source_id}


@pytest.mark.asyncio
async def test_walled_everywhere_is_rejected_and_nothing_kept(monkeypatch) -> None:
    async def fetch(url):
        return None

    monkeypatch.setattr(guard, "stealth_fetch", fetch)
    client = _client({"https://p": WALLS["cloudflare"]})
    result = await guard.add_paper_source(client, "nb", "https://p")
    assert isinstance(result, Rejected) and "bot wall" in result.reason
    assert client.sources.deleted == ["u0"]


@pytest.mark.asyncio
async def test_failed_add_ghost_is_removed_and_paper_recovered(monkeypatch) -> None:
    """Live finding: a refused ADD_SOURCE still leaves an empty source titled with the URL."""

    async def fetch(url):
        return "The paper", PAPER

    monkeypatch.setattr(guard, "stealth_fetch", fetch)
    client = _client({"https://pre": PAPER, "https://p": None})
    await guard.add_paper_source(client, "nb", "https://pre")  # pre-existing, must survive
    result = await guard.add_paper_source(client, "nb", "https://p")
    assert isinstance(result, Imported) and result.via == "stealth-text"
    assert client.sources.deleted == ["u1"]  # the ghost only; u0 untouched


def test_ghost_ids_ignores_preexisting_and_unrelated_sources() -> None:
    after = [
        SimpleNamespace(id="old", url="https://p", title="x"),
        SimpleNamespace(id="new", url=None, title="https://p"),
        SimpleNamespace(id="other", url="https://q", title="y"),
    ]
    assert guard.ghost_ids(frozenset({"old"}), after, "https://p") == ("new",)


def test_parse_scraped_reads_text_title_and_success() -> None:
    raw = {"success": True, "markdown": "body", "metadata": {"title": "Paper"}}
    assert parse_scraped(raw, "markdown") == Scraped(success=True, text="body", title="Paper")


def test_parse_scraped_treats_malformed_reply_as_empty() -> None:
    assert parse_scraped(["not", "a", "dict"], "markdown") == Scraped(False, "", None)
    assert parse_scraped({"success": "yes", "content": 3, "metadata": "x"}, "content") == Scraped(
        False, "", None
    )

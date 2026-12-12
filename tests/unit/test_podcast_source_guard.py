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
from podcast_source_guard import Clean, Imported, Rejected, Thin, Walled, assess  # noqa: E402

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

    def __init__(self, url_text: dict[str, str]) -> None:
        self.url_text = url_text
        self.texts: dict[str, str] = {}
        self.deleted: list[str] = []

    async def add_url(self, notebook_id, url, *, wait, wait_timeout):
        sid = f"u{len(self.texts)}"
        self.texts[sid] = self.url_text[url]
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

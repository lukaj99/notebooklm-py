"""Import paper URLs into NotebookLM without ever keeping a bot-wall page.

NotebookLM fetches a URL source from Google's servers. A publisher that answers
with a captcha or anti-bot interstitial then becomes a "source" whose text is
"Verify you are human" — and grounding, Q&A and audio silently build on it.

`add_paper_source` therefore:
1. adds the URL and waits for it to finish processing;
2. reads back what NotebookLM actually indexed and checks it (`assess`);
3. on a wall, error or thin page, deletes that source, fetches the paper through
   stealth-scraper (anti-bot escalation, local MCP at 127.0.0.1:8091) and adds
   the clean Markdown as a text source;
4. re-checks the text source; if every route is walled, the source is removed
   and a `Rejected` comes back with the reason. A walled page is never kept.
"""

import asyncio
import json
import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, assert_never

lazy from mcp import ClientSession
lazy from mcp.client.streamable_http import streamable_http_client

lazy from notebooklm import NotebookLMClient

logger = logging.getLogger(__name__)

STEALTH_MCP_URL = os.environ.get("STEALTH_SCRAPER_MCP_URL", "http://127.0.0.1:8091/mcp")
MIN_CHARS = 1_500  # below this an "article" is a stub, landing page or error page
HEAD_CHARS = 4_000  # walls state themselves up front; papers may mention captchas later
WALL_MAX_CHARS = 20_000  # a page this long with a marker is a real document, not a wall
STEALTH_RETRY_DELAY_S = 5.0
TEXT_SOURCE_MAX_CHARS = 400_000  # stay well under NotebookLM's per-source limit

# Lower-case phrases that identify a bot wall, captcha or block page.
CHALLENGE_MARKERS = frozenset(
    {
        "captcha",
        "verify you are human",
        "verify you are a human",
        "are you a robot",
        "not a robot",
        "just a moment...",
        "checking your browser",
        "checking if the site connection is secure",
        "enable javascript and cookies",
        "please enable javascript",
        "unusual traffic",
        "access denied",
        "request blocked",
        "you have been blocked",
        "attention required! | cloudflare",
        "ddos protection by",
        "perimeterx",
        "datadome",
        "press & hold",
        "page not found",
    }
)


@dataclass(frozen=True, slots=True)
class Clean:
    chars: int


@dataclass(frozen=True, slots=True)
class Walled:
    marker: str


@dataclass(frozen=True, slots=True)
class Thin:
    chars: int


type Verdict = Clean | Walled | Thin


def assess(text: str) -> Verdict:
    """Classify fetched or indexed text: a real document, a bot wall, or too thin."""
    body = text.strip()
    if len(body) <= WALL_MAX_CHARS:
        head = body[:HEAD_CHARS].lower()
        marker = next((m for m in sorted(CHALLENGE_MARKERS) if m in head), None)
        if marker is not None:
            return Walled(marker)
    if len(body) < MIN_CHARS:
        return Thin(len(body))
    return Clean(len(body))


def describe(verdict: Verdict) -> str:
    match verdict:
        case Clean(chars=n):
            return f"clean ({n} chars)"
        case Walled(marker=m):
            return f"bot wall ({m!r})"
        case Thin(chars=n):
            return f"too thin ({n} chars)"
        case _:
            assert_never(verdict)


@dataclass(frozen=True, slots=True)
class Imported:
    url: str
    source_id: str
    via: Literal["url", "stealth-text"]
    chars: int


@dataclass(frozen=True, slots=True)
class Rejected:
    url: str
    reason: str


type ImportResult = Imported | Rejected


# (tool, extra args, response field). scrape_markdown keeps only the article
# body but can exceed the MCP client's 1 MB message limit on huge pages
# (seen live: Springer, 3.7 MB); scrape_url caps the size server-side.
STEALTH_ROUTES = (
    ("scrape_markdown", {"only_main_content": True}, "markdown"),
    ("scrape_url", {"output": "markdown", "max_chars": TEXT_SOURCE_MAX_CHARS}, "content"),
)


async def stealth_fetch(url: str) -> tuple[str, str] | None:
    """Fetch `url` through stealth-scraper; (title, markdown) only if it is a real document."""
    for tool, extra, field in STEALTH_ROUTES:
        try:
            payload = await _call_stealth(tool, {"url": url, "protection_level": "high"} | extra)
        except Exception as exc:  # noqa: BLE001 - scraper down is a fallback miss, not a crash
            logger.warning("stealth-scraper %s failed for %s: %r", tool, url, exc)
            await asyncio.sleep(STEALTH_RETRY_DELAY_S)
            continue
        markdown = str(payload.get(field) or "")
        verdict = assess(markdown)
        if payload.get("success") and isinstance(verdict, Clean):
            return str((payload.get("metadata") or {}).get("title") or url), markdown
        logger.warning("stealth-scraper could not get past %s: %s", url, describe(verdict))
        return None
    return None


async def _call_stealth(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    async with (
        streamable_http_client(STEALTH_MCP_URL) as (read, write, *_),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        result = await session.call_tool(tool, args)
    if result.is_error or not result.content:
        raise RuntimeError(f"{tool} returned an MCP error")
    return json.loads(getattr(result.content[0], "text", "") or "{}")


async def _indexed_verdict(client: NotebookLMClient, notebook_id: str, source_id: str) -> Verdict:
    fulltext = await client.sources.get_fulltext(notebook_id, source_id)
    return assess(fulltext.content)


async def _discard(client: NotebookLMClient, notebook_id: str, source_id: str) -> None:
    try:
        await client.sources.delete(notebook_id, source_id)
    except Exception as exc:  # noqa: BLE001 - log loudly; caller still gets Rejected/fallback
        logger.error("could not delete walled source %s: %s", source_id, exc)


def ghost_ids(before: frozenset[str], after: Iterable[Any], url: str) -> tuple[str, ...]:
    """Sources that appeared since `before` and are attributable to `url`.

    A failed ADD_SOURCE still leaves an empty placeholder titled with the URL;
    matching on new id plus url/title never touches a pre-existing source.
    """
    return tuple(
        s.id for s in after if s.id not in before and url in (getattr(s, "url", None), s.title)
    )


async def _try_url(
    client: NotebookLMClient, notebook_id: str, url: str, wait_timeout: float
) -> Imported | str:
    """Let NotebookLM fetch `url`; keep it only if the indexed text is clean.

    Returns the problem description otherwise, having removed whatever it left.
    """
    before = frozenset(s.id for s in await client.sources.list(notebook_id))
    try:
        source = await client.sources.add_url(
            notebook_id, url, wait=True, wait_timeout=wait_timeout
        )
    except Exception as exc:  # noqa: BLE001 - any ingest failure routes to the fallback
        for ghost in ghost_ids(before, await client.sources.list(notebook_id), url):
            logger.warning("removing ghost source %s left by failed add of %s", ghost, url)
            await _discard(client, notebook_id, ghost)
        return f"add failed: {exc}".split("\n", 1)[0]
    verdict = await _indexed_verdict(client, notebook_id, source.id)
    if isinstance(verdict, Clean):
        return Imported(url, source.id, "url", verdict.chars)
    logger.warning("NotebookLM ingested %s for %s; replacing", describe(verdict), url)
    await _discard(client, notebook_id, source.id)
    return describe(verdict)


async def add_paper_source(
    client: NotebookLMClient,
    notebook_id: str,
    url: str,
    *,
    wait_timeout: float = 180.0,
) -> ImportResult:
    """Add `url` as a verified source; never leaves a captcha/bot-wall page behind."""
    direct = await _try_url(client, notebook_id, url, wait_timeout)
    if isinstance(direct, Imported):
        return direct
    problem = direct

    fetched = await stealth_fetch(url)
    if fetched is None:
        return Rejected(url, f"{problem}; stealth-scraper fallback also failed")
    title, markdown = fetched
    text_source = await client.sources.add_text(
        notebook_id,
        title,
        f"Source: {url}\n\n{markdown[:TEXT_SOURCE_MAX_CHARS]}",
        wait=True,
        wait_timeout=wait_timeout,
    )
    verdict = await _indexed_verdict(client, notebook_id, text_source.id)
    if isinstance(verdict, Clean):
        return Imported(url, text_source.id, "stealth-text", verdict.chars)
    await _discard(client, notebook_id, text_source.id)
    return Rejected(url, f"{problem}; stealth text indexed as {describe(verdict)}")

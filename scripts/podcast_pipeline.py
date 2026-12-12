#!/usr/bin/env python3
"""End-to-end podcast orchestrator: notebook -> sources -> audio overview -> download.

This is the "orchestrator" half of the researcher/curator/orchestrator pipeline.
It takes an already-curated list of source URLs (research and curation happen
upstream — see the scheduled agent prompt in ``scripts/podcast_researcher_agent.md``)
and drives NotebookLM mechanically and reliably: create the notebook, ingest and
wait for every source, generate the audio overview with a style prompt, poll to
completion, and download the finished file.

Usage:
    uv run scripts/podcast_pipeline.py \\
        --title "CCB/Beta-Blocker Overdose — What's New" \\
        --source https://example.com/paper1 \\
        --source https://example.com/paper2 \\
        --style deranged-physiology \\
        --format debate \\
        --length long \\
        --out-dir ~/podcasts

Exits non-zero (with a message on stderr) on any source or generation failure —
designed to be run unattended from a scheduled agent or cron job.
"""

import argparse
import asyncio
import sys
from pathlib import Path
from typing import assert_never

from podcast_source_guard import Imported, Rejected, add_paper_source

lazy from notebooklm import NotebookLMClient
lazy from notebooklm.rpc import AudioFormat, AudioLength

EM_CASES_STYLE = (
    "Frame this as a case-based discussion in the style of the EM Cases podcast: "
    "two co-hosts working through the material together, with 'what would you "
    "actually do at the bedside' framing rather than a textbook read-through. "
    "Include moments of genuine disagreement that get resolved by citing the "
    "evidence. Keep it conversational and energetic, but always land on clear, "
    "actionable pearls."
)

DERANGED_PHYSIOLOGY_STYLE = (
    "Adopt the voice of Deranged Physiology, applied to whatever this episode is "
    "about: two hosts who treat received wisdom as a claim to be audited rather "
    "than a fact to be taught. "
    "Reason from mechanism first — how the thing actually works, and the actual "
    "numbers — and only then ask what the evidence showed. When the topic is "
    "clinical, mechanism means the physiology and the pharmacology, and evidence "
    "means the trials, their size and their population. When it is not, mechanism "
    "means whatever that domain really runs on: the institution's incentives and "
    "who holds which lever, the engineering constraint, the money, the optics, the "
    "standard. The move is identical; only the substrate changes. "
    "Trace where each practice, threshold, rule or number came from. Name the "
    "original source — the paper, the trial, the committee minute, the legislation, "
    "the specification, the person — with its year, and say plainly when the trail "
    "ends in something small, old, badly designed, or merely asserted by someone "
    "who had the authority to assert it. "
    "Appraise the evidence out loud and without deference. Distinguish what is "
    "demonstrated from what is merely conventional, and say 'nobody actually knows' "
    "when that is the honest answer, rather than manufacturing a conclusion to fill "
    "the silence. "
    "Be dry, deadpan and lightly sardonic about dogma, ritual and "
    "decision-by-committee. The register is unimpressed rather than indignant: "
    "prefer understatement and the flatly-delivered damning detail to outrage. "
    "Never sneer at patients, at users, or at the people doing the work — only at "
    "weak reasoning and at institutions that should have known better. "
    "Prefer specifics to hedging: no 'some authors recommend', no padding, no false "
    "balance between a good study and a bad one, and no distributing blame evenly "
    "for the sake of even-handedness when the evidence points harder at one party. "
    "Enumerate when a list is the clearest form. Digress into the underlying "
    "mechanism whenever it genuinely illuminates, then come back. "
    "Close by separating three things explicitly: what the evidence actually "
    "supports, what is defensible habit, and what is pure ritual."
)

STYLE_PRESETS: frozendict[str, str | None] = frozendict(
    {  # pyright: ignore[reportCallIssue]  # typeshed frozendict stub has no __new__
        "em-cases": EM_CASES_STYLE,
        "deranged-physiology": DERANGED_PHYSIOLOGY_STYLE,
        "plain": None,
    }
)

# Values are AudioFormat/AudioLength member names, resolved at the call site so
# importing this module does not load notebooklm (lazy import).
AUDIO_FORMAT_CHOICES: frozendict[str, str] = frozendict(
    {  # pyright: ignore[reportCallIssue]  # typeshed frozendict stub has no __new__
        "deep-dive": "DEEP_DIVE",
        "brief": "BRIEF",
        "critique": "CRITIQUE",
        "debate": "DEBATE",
    }
)
AUDIO_LENGTH_CHOICES: frozendict[str, str] = frozendict(
    {  # pyright: ignore[reportCallIssue]  # typeshed frozendict stub has no __new__
        "short": "SHORT",
        "default": "DEFAULT",
        "long": "LONG",
    }
)


class PodcastPipelineError(RuntimeError):
    """Raised when the pipeline cannot produce a finished podcast."""


async def build_podcast(
    client: NotebookLMClient,
    *,
    title: str,
    source_urls: list[str],
    instructions: str | None,
    audio_format: AudioFormat,
    audio_length: AudioLength,
    out_dir: Path,
    source_wait_timeout: float = 180.0,
    poll_interval: float = 5.0,
    poll_timeout: float = 1800.0,
    min_sources: int = 3,
) -> Path:
    """Create a notebook, ingest sources, generate audio, and download it.

    Individual source failures are tolerated: publishers behind bot
    protection intermittently reject NotebookLM's fetcher, and this runs
    unattended, so an episode built from most of its sources beats no episode
    at all. Aborts only if fewer than ``min_sources`` ingest successfully.

    Returns the path to the downloaded audio file. Raises
    ``PodcastPipelineError`` if too few sources survive, or if generation
    fails or times out.
    """

    if not source_urls:
        raise PodcastPipelineError("at least one source URL is required")

    notebook = await client.notebooks.create(title)
    notebook_id = notebook.id
    ingested_ids, failures = await _ingest_sources(
        client, notebook_id, source_urls, wait_timeout=source_wait_timeout
    )
    warning = check_ingest(len(source_urls), len(ingested_ids), failures, min_sources)
    if warning:
        print(warning, file=sys.stderr)

    task_id = await _generate_and_wait(
        client,
        notebook_id,
        source_ids=ingested_ids,
        instructions=instructions,
        audio_format=audio_format,
        audio_length=audio_length,
        poll_interval=poll_interval,
        poll_timeout=poll_timeout,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    output_path = out_dir / f"{safe_filename(title, notebook_id)}.mp3"
    downloaded = await client.artifacts.download_audio(
        notebook_id, str(output_path), artifact_id=task_id
    )
    return Path(downloaded)


async def _ingest_sources(
    client: NotebookLMClient, notebook_id: str, source_urls: list[str], *, wait_timeout: float
) -> tuple[list[str], list[tuple[str, str]]]:
    """Add each URL through the paper guard; return ingested ids and (url, reason) failures."""
    ingested_ids: list[str] = []
    failures: list[tuple[str, str]] = []
    for url in source_urls:
        try:
            outcome = await add_paper_source(client, notebook_id, url, wait_timeout=wait_timeout)
        except Exception as exc:  # noqa: BLE001 - collected and reported together below
            failures.append((url, str(exc)))
            continue
        match outcome:
            case Imported(source_id=source_id):
                ingested_ids.append(source_id)
            case Rejected(reason=reason):
                failures.append((url, reason))
            case _:
                assert_never(outcome)
    return ingested_ids, failures


def check_ingest(
    requested: int, ingested: int, failures: list[tuple[str, str]], min_sources: int
) -> str | None:
    """Raise if too few sources survived; otherwise return a warning line, or None."""
    if not failures:
        return None
    detail = "; ".join(f"{url}: {err}" for url, err in failures)
    if ingested < min_sources:
        raise PodcastPipelineError(
            f"only {ingested} of {requested} source(s) ingested "
            + f"(need {min_sources}); failures: {detail}"
        )
    return (
        f"warning: {len(failures)} source(s) failed to ingest, continuing with {ingested}: {detail}"
    )


async def _generate_and_wait(
    client: NotebookLMClient,
    notebook_id: str,
    *,
    source_ids: list[str],
    instructions: str | None,
    audio_format: AudioFormat,
    audio_length: AudioLength,
    poll_interval: float,
    poll_timeout: float,
) -> str:
    """Start the audio overview and poll until it completes; return its task id."""
    status = await client.artifacts.generate_audio(
        notebook_id,
        source_ids=source_ids or None,
        instructions=instructions,
        audio_format=audio_format,
        audio_length=audio_length,
    )
    elapsed = 0.0
    while not status.is_complete:
        if status.is_failed:
            raise PodcastPipelineError(
                f"audio generation failed: {status.error or 'unknown error'}"
            )
        if elapsed >= poll_timeout:
            raise PodcastPipelineError(f"audio generation timed out after {poll_timeout:.0f}s")
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval
        status = await client.artifacts.poll_status(notebook_id, status.task_id)
    return status.task_id


def safe_filename(title: str, fallback: str) -> str:
    """Keep letters, digits, space, hyphen and underscore; fall back when nothing is left."""
    return "".join(c if c.isalnum() or c in " -_" else "_" for c in title).strip() or fallback


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--title", required=True, help="Notebook / podcast title")
    parser.add_argument(
        "--source", dest="sources", action="append", required=True, help="Source URL (repeatable)"
    )
    parser.add_argument(
        "--style",
        choices=sorted(STYLE_PRESETS),
        default="deranged-physiology",
        help="Named instructions preset (default: deranged-physiology). Use --instructions to override freely.",
    )
    parser.add_argument(
        "--instructions", default=None, help="Raw instructions text, overrides --style"
    )
    parser.add_argument("--format", choices=sorted(AUDIO_FORMAT_CHOICES), default="deep-dive")
    parser.add_argument("--length", choices=sorted(AUDIO_LENGTH_CHOICES), default="long")
    parser.add_argument("--out-dir", type=Path, default=Path.home() / "podcasts")
    parser.add_argument("--source-wait-timeout", type=float, default=180.0)
    parser.add_argument("--poll-timeout", type=float, default=1800.0)
    return parser.parse_args(argv)


async def _main_async(args: argparse.Namespace) -> int:
    instructions = args.instructions if args.instructions is not None else STYLE_PRESETS[args.style]
    async with NotebookLMClient.from_storage() as client:
        try:
            path = await build_podcast(
                client,
                title=args.title,
                source_urls=args.sources,
                instructions=instructions,
                audio_format=AudioFormat[AUDIO_FORMAT_CHOICES[args.format]],
                audio_length=AudioLength[AUDIO_LENGTH_CHOICES[args.length]],
                out_dir=args.out_dir,
                source_wait_timeout=args.source_wait_timeout,
                poll_timeout=args.poll_timeout,
            )
        except PodcastPipelineError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    print(str(path))
    return 0


def main() -> None:
    args = _parse_args()
    raise SystemExit(asyncio.run(_main_async(args)))


if __name__ == "__main__":
    main()

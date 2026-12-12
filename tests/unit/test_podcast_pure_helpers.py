"""Zero-mock tests for the pure helpers split out of the podcast pipeline and evidence runner."""

import sys
from pathlib import Path

import pytest

if sys.version_info < (3, 15):  # noqa: UP036 -- CI also runs 3.10-3.14 legs
    pytest.skip("podcast tooling targets Python 3.15", allow_module_level=True)

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from podcast_evidence_runner import discovered_urls, ledger_row  # noqa: E402
from podcast_pipeline import PodcastPipelineError, check_ingest, safe_filename  # noqa: E402


def test_check_ingest_is_silent_without_failures():
    assert check_ingest(3, 3, [], min_sources=3) is None


def test_check_ingest_warns_when_enough_survive():
    warning = check_ingest(4, 3, [("https://a.test/x", "captcha")], min_sources=3)
    assert warning is not None
    assert "1 source(s) failed" in warning
    assert "continuing with 3" in warning
    assert "https://a.test/x: captcha" in warning


def test_check_ingest_raises_below_minimum():
    with pytest.raises(PodcastPipelineError, match=r"only 1 of 3 source\(s\) ingested"):
        check_ingest(3, 1, [("u1", "e1"), ("u2", "e2")], min_sources=3)


def test_safe_filename_replaces_unsafe_characters():
    assert safe_filename("CCB/BB: What's New?", "nb") == "CCB_BB_ What_s New_"


def test_safe_filename_falls_back_when_empty():
    assert safe_filename("   ", "nb-123") == "nb-123"


def test_discovered_urls_reads_both_channels_and_skips_junk():
    claude = {
        "payload": {
            "sources": [
                {"url": "https://Example.com/a"},
                {"url": 42},
                "not-a-dict",
            ]
        }
    }
    notebook = {"tasks": [{"sources": [{"url": "https://b.test/p"}, {"url": None}]}]}
    claude_urls, notebook_urls = discovered_urls(claude, notebook)
    assert claude_urls == {"https://example.com/a"}
    assert notebook_urls == {"https://b.test/p"}


def test_discovered_urls_accepts_unwrapped_claude_result():
    claude_urls, _ = discovered_urls({"sources": [{"url": "https://c.test/"}]}, {"tasks": []})
    assert len(claude_urls) == 1


def test_ledger_row_records_channels_and_provenance():
    row = ledger_row(
        "src1",
        "A trial",
        "https://pubs.test/x",
        sane=True,
        provenance={"publisher": "Pubs", "primary": True, "evidence_tier": "rct"},
        claude_urls={"https://pubs.test/x"},
        notebook_urls={"https://pubs.test/x"},
    )
    assert row["channels"] == ["claude", "notebooklm"]
    assert row["publisher"] == "Pubs"
    assert row["primary"] is True
    assert row["evidence_tier"] == "rct"
    assert row["sane"] is True


def test_ledger_row_falls_back_to_host_then_id():
    by_host = ledger_row(
        "src2",
        None,
        "https://h.test/y",
        sane=False,
        provenance={},
        claude_urls=set(),
        notebook_urls=set(),
    )
    assert by_host["publisher"] == "h.test"
    assert by_host["channels"] == []
    assert by_host["evidence_tier"] == "secondary_or_commentary"
    by_id = ledger_row(
        "src3", None, "", sane=False, provenance={}, claude_urls=set(), notebook_urls=set()
    )
    assert by_id["publisher"] == "src3"

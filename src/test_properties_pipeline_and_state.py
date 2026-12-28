"""Property-based & stateful model-based tests for pipeline orchestration.

Covers:
- preview_topic.py (list_paper_metadata_files, aggregate_by_topic, format_text_report)
- generate_report.py (generate_report end-to-end multi-topic/shared-paper invariants,
  numbered topic prefix stripping, update_status)
- retrigger_unprocessed.py (backfill_status, process_incomplete)

Showcases Scott Wlaschin's remaining patterns, especially:
- "Model-based" stateful testing (Hypothesis RuleBasedStateMachine)
- "The test oracle" (end-to-end report generation reference model)
- "Different paths, same destination" (topic-order & prefix invariance, filter commutativity)
- "The more things change, the more they stay the same" (backfill idempotence)
- "Solve a smaller problem first" (structural induction for topic aggregation)
- "Hard to prove, easy to verify" (zero dead links, zero orphan summaries, PR regex contract)
"""

import json
import os
import re
import subprocess
import tempfile
from datetime import date
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from hypothesis import assume, given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from pypdf import PdfWriter

import generate_report
import preview_topic
import retrigger_unprocessed


# ---------------------------------------------------------------------------
# Helpers & strategies
# ---------------------------------------------------------------------------

def _minimal_pdf_bytes():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


_MINIMAL_PDF = _minimal_pdf_bytes()

_WEEK_DATE = st.dates(min_value=date(2024, 1, 1), max_value=date(2027, 12, 31))
_DATE_STR = _WEEK_DATE.map(lambda d: d.strftime("%Y-%m-%d"))
_SAFE_TEXT = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 -_",
    min_size=1,
    max_size=24,
).map(str.strip).filter(bool)


# ---------------------------------------------------------------------------
# 1. preview_topic.list_paper_metadata_files
#    Patterns: "The test oracle", "Different paths, same destination", "Invariants"
# ---------------------------------------------------------------------------

@given(
    valid_dates=st.sets(_WEEK_DATE, min_size=0, max_size=12),
    noise_names=st.lists(
        st.sampled_from(
            [
                "status.json",
                "notes.txt",
                "paper_metadata_2026-02-30.txt",  # impossible calendar date
                "paper_metadata_2026-13-01.txt",  # impossible month
                "paper_metadata_latest.txt",
                "paper_metadata_2026-01-01.json",
            ]
        ),
        max_size=6,
    ),
    since=st.one_of(st.none(), _WEEK_DATE),
    until=st.one_of(st.none(), _WEEK_DATE),
    weeks=st.one_of(st.none(), st.integers(min_value=1, max_value=15)),
)
def test_list_paper_metadata_files_oracle_commutativity_and_string_equivalence(
    valid_dates, noise_names, since, until, weeks
):
    """The test oracle + Different paths, same destination + Invariants:

    - Matches a simple set-comprehension oracle over valid dates.
    - Ignores noise files, directories, and impossible calendar dates.
    - Passing ISO strings vs date objects produces identical results.
    - Filtering by since and filtering by until commute and intersect cleanly.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)
        for d in valid_dates:
            (base / f"paper_metadata_{d.isoformat()}.txt").write_text("Title: X\n")
        for noise in noise_names:
            (base / noise).write_text("ignore")
        # Subdirectory with a matching name must still be ignored
        (base / "paper_metadata_2025-05-05.txt.dir").mkdir(exist_ok=True)
        (base / "paper_metadata_2025-06-06.txt").mkdir(exist_ok=True) if date(
            2025, 6, 6
        ) not in valid_dates else None

        actual = preview_topic.list_paper_metadata_files(
            base, since=since, until=until, weeks=weeks
        )

        # Reference oracle
        filtered = sorted(
            d
            for d in valid_dates
            if (since is None or d >= since) and (until is None or d <= until)
        )
        if weeks is not None:
            filtered = filtered[-weeks:]
        expected = [str(base / f"paper_metadata_{d.isoformat()}.txt") for d in filtered]
        assert actual == expected

        # Different paths, same destination: string dates == date objects
        actual_from_str = preview_topic.list_paper_metadata_files(
            base,
            since=since.isoformat() if since else None,
            until=until.isoformat() if until else None,
            weeks=weeks,
        )
        assert actual_from_str == actual

        # Commutativity of since and until filters (when weeks is None)
        if weeks is None:
            only_since = set(preview_topic.list_paper_metadata_files(base, since=since))
            only_until = set(preview_topic.list_paper_metadata_files(base, until=until))
            assert set(actual) == (only_since & only_until)

        # Empty range invariant
        if since is not None and until is not None and since > until:
            assert actual == []


# ---------------------------------------------------------------------------
# 2. preview_topic.aggregate_by_topic & format_text_report
#    Patterns: "Solve a smaller problem first", "Some things never change",
#              "Hard to prove, easy to verify"
# ---------------------------------------------------------------------------

@st.composite
def _week_result(draw):
    week = draw(_DATE_STR)
    topics = draw(
        st.lists(
            st.fixed_dictionaries(
                {
                    "topic": st.sampled_from(["AI Agents", "Formal Methods", "Harness Engineering", "HCI"]),
                    "papers": st.lists(
                        st.fixed_dictionaries(
                            {
                                "title": _SAFE_TEXT,
                                "url": st.from_regex(r"https://arxiv\.org/pdf/[0-9]{4}\.[0-9]{5}", fullmatch=True),
                                "relevance": _SAFE_TEXT,
                            }
                        ),
                        min_size=0,
                        max_size=3,
                    ),
                }
            ),
            min_size=0,
            max_size=4,
        )
    )
    return {
        "week": week,
        "paper_data_path": f"paper_data/paper_metadata_{week}.txt",
        "topics": topics,
    }


@given(
    left=st.lists(_week_result(), min_size=0, max_size=4),
    right=st.lists(_week_result(), min_size=0, max_size=4),
)
def test_aggregate_by_topic_structural_induction_and_conservation(left, right):
    """Solve a smaller problem first + Some things never change:

    - Aggregating (left + right) equals merging aggregate(left) and aggregate(right).
    - Total paper count is conserved across aggregation.
    - Empty topics never produce empty list entries.
    """
    agg_left = preview_topic.aggregate_by_topic(left)
    agg_right = preview_topic.aggregate_by_topic(right)
    agg_both = preview_topic.aggregate_by_topic(left + right)

    assert set(agg_both.keys()) == set(agg_left.keys()) | set(agg_right.keys())
    for topic in agg_both:
        assert agg_both[topic] == agg_left.get(topic, []) + agg_right.get(topic, [])
        assert len(agg_both[topic]) > 0

    total_input_papers = sum(
        len(tb["papers"]) for wr in (left + right) for tb in wr["topics"]
    )
    total_output_papers = sum(len(papers) for papers in agg_both.values())
    assert total_output_papers == total_input_papers


@given(week_results=st.lists(_week_result(), min_size=0, max_size=5))
def test_format_text_report_satisfies_workflow_pr_parser_contract(week_results):
    """Hard to prove, easy to verify:

    Verify that format_text_report output obeys the exact section & count header
    regex used by .github/workflows/preview_topic.yml, sorts weeks ascending
    inside every topic, and includes every paper title.
    """
    report = preview_topic.format_text_report(week_results)
    by_topic = preview_topic.aggregate_by_topic(week_results)

    if not by_topic:
        assert report == "No matching papers returned for the selected weeks.\n"
        return

    # Same splitting & header regex used in .github/workflows/preview_topic.yml
    sections = [s.strip() for s in re.split(r"(?m)^(?=## )", report.strip()) if s.strip()]
    assert len(sections) == len(by_topic)

    header_re = re.compile(r"^## (.+)\n\((\d+) match\(es\) across selected weeks\)")
    for section in sections:
        match = header_re.match(section)
        assert match is not None, f"Section header broke workflow regex: {section!r}"
        topic_name = match.group(1)
        count = int(match.group(2))
        assert count == len(by_topic[topic_name])

        # Week headings inside each topic must be strictly ascending
        week_headers = re.findall(r"(?m)^### Week (\d{4}-\d{2}-\d{2})$", section)
        assert week_headers == sorted(set(week_headers))

        for paper in by_topic[topic_name]:
            assert f"- {paper['title']}" in section


# ---------------------------------------------------------------------------
# 3. End-to-end generate_report over arbitrary multi-topic & shared-paper graphs
#    Patterns: "The test oracle", "Hard to prove, easy to verify",
#              "Different paths, same destination"
# ---------------------------------------------------------------------------

@st.composite
def _report_scenario(draw):
    """Generate a multi-topic recommendation graph with shared papers and mixed outcomes."""
    all_topics = [
        {"topic": "Topic A", "description": "Desc A"},
        {"topic": "Topic B", "description": "Desc B"},
        {"topic": "Topic C", "description": "Desc C"},
    ]
    pool_size = draw(st.integers(min_value=1, max_value=5))
    paper_pool = [
        {
            "title": f"Paper {i}",
            "relevance": f"Why paper {i} matters",
            "url": f"https://arxiv.org/pdf/2601.0000{i}",
            "id": f"2601.0000{i}",
        }
        for i in range(pool_size)
    ]

    # Per-paper summarization outcome: "ok", "none", or "raise"
    summarize_outcome = {
        p["url"]: draw(st.sampled_from(["ok", "ok", "ok", "none", "raise"]))
        for p in paper_pool
    }

    # Build topic recommendation blocks (possibly empty, possibly sharing papers)
    chosen_topics = draw(
        st.lists(
            st.sampled_from(["Topic A", "Topic B", "Topic C", "Unknown Topic"]),
            min_size=1,
            max_size=4,
            unique=True,
        )
    )
    recommendations = []
    # Map (topic_name, url) -> relevance outcome ("keep", "drop", "raise")
    relevance_outcome = {}
    for tname in chosen_topics:
        subset = draw(
            st.lists(
                st.sampled_from(paper_pool),
                min_size=0,
                max_size=min(3, pool_size),
                unique_by=lambda p: p["url"],
            )
        )
        recommendations.append(
            {
                "topic": tname,
                "papers": [
                    {"title": p["title"], "relevance": p["relevance"], "url": p["url"]}
                    for p in subset
                ],
            }
        )
        for p in subset:
            relevance_outcome[(tname, p["url"])] = draw(
                st.sampled_from(["keep", "drop", "keep", "raise"])
            )

    return all_topics, recommendations, summarize_outcome, relevance_outcome


@settings(max_examples=50, deadline=None)
@given(scenario=_report_scenario(), numbered_prefixes=st.booleans())
def test_generate_report_no_dead_links_no_orphans_and_exact_status_oracle(
    scenario, numbered_prefixes
):
    """The test oracle + Hard to prove, easy to verify + Different paths, same destination:

    Across arbitrary topic/paper graphs (including shared papers across topics,
    unknown topics, numbered topic prefixes, drops, and failures):
    1. Every [Summary](<id>/) link in index.md points to an existing <id>.md file.
    2. No orphan <id>.md summary file remains on disk when every topic dropped it.
    3. summarize_pdf is called at most once per unique paper URL that succeeds.
    4. status.json and RuntimeError behavior match an independent reference oracle.
    """
    all_topics, base_recs, summarize_outcome, relevance_outcome = scenario
    date_str = "2026-06-15"

    # Optionally add numbered prefixes like "2. Topic B" to test defensive stripping
    recs_for_llm = []
    for idx, block in enumerate(base_recs, start=1):
        name = block["topic"]
        if numbered_prefixes and name != "Unknown Topic":
            name = f"{idx}. {name}"
        recs_for_llm.append(
            {"topic": name, "papers": [dict(p) for p in block["papers"]]}
        )

    known_topic_names = {t["topic"] for t in all_topics}
    desc_to_topic = {t["description"]: t["topic"] for t in all_topics}

    # --- Compute independent reference oracle ---
    expected_kept_urls = set()
    expected_dropped_urls = set()
    expected_failed_titles = []
    expected_summarize_attempts = set()
    expected_kept_pairs = set()

    for block in base_recs:
        tname = block["topic"]
        if tname not in known_topic_names:
            for p in block["papers"]:
                expected_failed_titles.append(p["title"])
            continue
        for p in block["papers"]:
            url = p["url"]
            sum_out = summarize_outcome[url]
            if sum_out == "ok":
                expected_summarize_attempts.add(url)
                rel_out = relevance_outcome[(tname, url)]
                if rel_out == "keep":
                    expected_kept_urls.add(url)
                    expected_kept_pairs.add((tname, url))
                elif rel_out == "drop":
                    expected_dropped_urls.add(url)
                else:
                    expected_failed_titles.append(p["title"])
            else:
                expected_failed_titles.append(p["title"])

    expected_failed_unique = list(dict.fromkeys(expected_failed_titles))

    # --- Execute real generate_report on temporary filesystem ---
    summarize_calls_by_url = []

    with tempfile.TemporaryDirectory() as tmpdir:
        old_cwd = os.getcwd()
        try:
            os.chdir(tmpdir)
            Path("paper_data").mkdir()
            paper_data_path = f"paper_data/paper_metadata_{date_str}.txt"
            report_path = f"docs/{date_str}/index.md"
            Path(paper_data_path).write_text("Title: Placeholder\n")

            mock_client = Mock()
            mock_client.models.generate_content.return_value = SimpleNamespace(
                text=json.dumps(recs_for_llm)
            )

            current_url = {"value": None}

            def tracking_download(url):
                current_url["value"] = url
                return _MINIMAL_PDF

            def tracking_summarize(pdf_content, **kwargs):
                url = current_url["value"]
                summarize_calls_by_url.append(url)
                outcome = summarize_outcome[url]
                if outcome == "raise":
                    raise RuntimeError("boom")
                if outcome == "none":
                    return None
                return f"# Title for {url}\nSummary body for {url}"

            def fake_is_relevant(summary_content, topic_description, *args, **kwargs):
                tname = desc_to_topic[topic_description]
                # Extract URL from frontmatter pdf_url
                m = re.search(r"pdf_url:\s*(\S+)", summary_content)
                assert m is not None
                url = m.group(1)
                outcome = relevance_outcome[(tname, url)]
                if outcome == "raise":
                    raise RuntimeError("relevance error")
                return 0.85 if outcome == "keep" else 0.15

            with patch("generate_report.summarize_pdf.download_pdf", side_effect=tracking_download), \
                 patch("generate_report.summarize_pdf.summarize_pdf", side_effect=tracking_summarize), \
                 patch("generate_report.is_relevant", side_effect=fake_is_relevant):
                if expected_failed_unique:
                    with pytest.raises(RuntimeError) as exc_info:
                        generate_report.generate_report(
                            mock_client,
                            "prompt",
                            all_topics,
                            paper_data_path,
                            date_str,
                            report_path,
                        )
                    assert f"Could not summarize {len(expected_failed_unique)} paper(s):" in str(
                        exc_info.value
                    )
                    for title in expected_failed_unique:
                        assert title in str(exc_info.value)
                else:
                    generate_report.generate_report(
                        mock_client,
                        "prompt",
                        all_topics,
                        paper_data_path,
                        date_str,
                        report_path,
                    )

            # 1. Report file always exists, and numbered prefixes are stripped from known topics
            report_text = Path(report_path).read_text()
            docs_day = Path("docs") / date_str
            for tname in known_topic_names:
                assert not re.search(rf"(?m)^## \d+\.\s*{re.escape(tname)}$", report_text)

            # 2. Hard to prove, easy to verify: ZERO dead summary links!
            linked_ids = re.findall(r"\[Summary\]\(([^/]+)/\)", report_text)
            for paper_id in linked_ids:
                assert (docs_day / f"{paper_id}.md").exists(), f"Dead link for {paper_id}!"

            # Every kept (topic, paper) pair has a Summary link in its topic section
            for tname, url in expected_kept_pairs:
                paper_id = url.split("/")[-1]
                section = report_text.split(f"\n## {tname}\n", 1)[1].split("\n## ", 1)[0]
                assert f"[Summary]({paper_id}/)" in section

            # 3. ZERO orphan summary files for papers dropped by every topic!
            summary_files_on_disk = {
                p.stem for p in docs_day.glob("*.md") if p.name != "index.md"
            }
            expected_dropped_only_ids = {
                url.split("/")[-1]
                for url in (expected_dropped_urls - expected_kept_urls)
            }
            for dropped_id in expected_dropped_only_ids:
                assert dropped_id not in summary_files_on_disk
            for kept_url in expected_kept_urls:
                assert kept_url.split("/")[-1] in summary_files_on_disk

            # 4. Caching/deduplication: every successfully summarized URL was summarized ONCE!
            for url in expected_summarize_attempts:
                assert summarize_calls_by_url.count(url) == 1

            # 5. Status.json contract
            status = json.loads(Path("paper_data/status.json").read_text())
            entry = status[f"paper_metadata_{date_str}.txt"]
            assert entry["initial_report_generated"] is True
            assert entry["final_report_generated"] is (not expected_failed_unique)
            for url in expected_kept_urls:
                assert entry["papers_summarized"][url] is True
            for url in (expected_dropped_urls - expected_kept_urls):
                assert entry["papers_summarized"][url] is False
        finally:
            os.chdir(old_cwd)


@settings(max_examples=25, deadline=None)
@given(
    scores=st.lists(
        st.sampled_from([0.1, 0.49, 0.5, 0.9]),
        min_size=2,
        max_size=4,
    )
)
def test_generate_report_shared_paper_survival_is_topic_order_independent(scores):
    """Different paths, same destination (Commutativity):

    When a paper appears under N topics with relevance scores `scores`,
    processing the topics in forward vs reversed order produces the exact same
    summary-file survival on disk and the exact same papers_summarized status.
    """
    date_str = "2026-07-01"
    url = "https://arxiv.org/pdf/2607.00042"
    topics = [{"topic": f"Topic {i}", "description": f"Desc {i}"} for i in range(len(scores))]
    score_by_desc = {f"Desc {i}": score for i, score in enumerate(scores)}

    def run_in_order(topic_list):
        recs = [
            {
                "topic": t["topic"],
                "papers": [{"title": "Shared Paper", "relevance": "R", "url": url}],
            }
            for t in topic_list
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            old_cwd = os.getcwd()
            try:
                os.chdir(tmpdir)
                Path("paper_data").mkdir()
                paper_data_path = f"paper_data/paper_metadata_{date_str}.txt"
                report_path = f"docs/{date_str}/index.md"
                Path(paper_data_path).write_text("Title: X\n")
                mock_client = Mock()
                mock_client.models.generate_content.return_value = SimpleNamespace(
                    text=json.dumps(recs)
                )
                with patch("generate_report.summarize_pdf.download_pdf", return_value=_MINIMAL_PDF), \
                     patch("generate_report.summarize_pdf.summarize_pdf", return_value="# Shared\nBody") as mock_sum, \
                     patch("generate_report.is_relevant", side_effect=lambda _s, d, *a, **kw: score_by_desc[d]):
                    generate_report.generate_report(
                        mock_client, "prompt", topic_list, paper_data_path, date_str, report_path
                    )
                exists = (Path("docs") / date_str / "2607.00042.md").exists()
                status = json.loads(Path("paper_data/status.json").read_text())[
                    f"paper_metadata_{date_str}.txt"
                ]["papers_summarized"]
                return exists, status, mock_sum.call_count
            finally:
                os.chdir(old_cwd)

    fwd_exists, fwd_status, fwd_calls = run_in_order(topics)
    rev_exists, rev_status, rev_calls = run_in_order(list(reversed(topics)))

    expected_kept = any(s >= 0.5 for s in scores)
    assert fwd_exists == rev_exists == expected_kept
    assert fwd_status == rev_status == {url: expected_kept}
    assert fwd_calls == rev_calls == 1


# ---------------------------------------------------------------------------
# 4. Model-based stateful testing: status.json + backfill_status + process_incomplete
#    Patterns: "Model-based testing" + "Idempotence" + "Some things never change"
# ---------------------------------------------------------------------------

_MODEL_DATES = st.sampled_from(
    ["2026-01-02", "2026-01-09", "2026-01-16", "2026-01-23", "2026-01-30"]
)
_PAPER_URLS = st.sampled_from(
    [
        "https://arxiv.org/pdf/2601.00001",
        "https://arxiv.org/pdf/2601.00002",
        "https://arxiv.org/pdf/2601.00003",
    ]
)


class PipelineStatusStateMachine(RuleBasedStateMachine):
    """Stateful model-based test driving update_status, backfill_status, and
    process_incomplete in arbitrary interleaved sequences against a simple
    in-memory reference model.
    """

    def __init__(self):
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paper_data_dir = self.root / "paper_data"
        self.docs_dir = self.root / "docs"
        self.status_file = self.paper_data_dir / "status.json"
        self.paper_data_dir.mkdir()
        self.docs_dir.mkdir()

        self._old_cwd = os.getcwd()
        os.chdir(self.root)
        self._orig_retrigger = (
            retrigger_unprocessed.PAPER_DATA_DIR,
            retrigger_unprocessed.STATUS_FILE,
            retrigger_unprocessed.DOCS_DIR,
        )
        retrigger_unprocessed.PAPER_DATA_DIR = str(self.paper_data_dir)
        retrigger_unprocessed.STATUS_FILE = str(self.status_file)
        retrigger_unprocessed.DOCS_DIR = str(self.docs_dir)

        # Simplified model state
        self.metadata_files = set()  # filenames: paper_metadata_YYYY-MM-DD.txt
        self.report_dates = set()    # dates with docs/<date>/index.md
        self.model_status = {}       # filename -> {initial, papers_summarized, final}
        self.status_corrupted = False

    def teardown(self):
        (
            retrigger_unprocessed.PAPER_DATA_DIR,
            retrigger_unprocessed.STATUS_FILE,
            retrigger_unprocessed.DOCS_DIR,
        ) = self._orig_retrigger
        os.chdir(self._old_cwd)
        self._tmp.cleanup()

    @rule(date_str=_MODEL_DATES)
    def add_paper_metadata(self, date_str):
        filename = f"paper_metadata_{date_str}.txt"
        (self.paper_data_dir / filename).write_text("Title: Sample\n")
        self.metadata_files.add(filename)

    @rule(date_str=_MODEL_DATES)
    def write_legacy_report(self, date_str):
        report_dir = self.docs_dir / date_str
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "index.md").write_text(f"# {date_str}\n")
        self.report_dates.add(date_str)

    @rule(
        date_str=_MODEL_DATES,
        set_initial=st.one_of(st.none(), st.booleans()),
        paper_updates=st.dictionaries(_PAPER_URLS, st.booleans(), max_size=2),
        set_final=st.one_of(st.none(), st.booleans()),
    )
    def apply_update_status(self, date_str, set_initial, paper_updates, set_final):
        filename = f"paper_metadata_{date_str}.txt"
        updates = {}
        if set_initial is not None:
            updates["initial_report_generated"] = set_initial
        if paper_updates:
            updates["papers_summarized"] = dict(paper_updates)
        if set_final is not None:
            updates["final_report_generated"] = set_final

        generate_report.update_status(f"paper_data/{filename}", updates)

        if self.status_corrupted:
            self.model_status = {}
            self.status_corrupted = False

        entry = self.model_status.setdefault(
            filename,
            {
                "initial_report_generated": False,
                "papers_summarized": {},
                "final_report_generated": False,
            },
        )
        if set_initial is not None:
            entry["initial_report_generated"] = set_initial
        if paper_updates:
            entry["papers_summarized"].update(paper_updates)
        if set_final is not None:
            entry["final_report_generated"] = set_final

    @rule()
    def corrupt_status_json(self):
        self.status_file.write_text("{corrupt json")
        self.status_corrupted = True

    @rule()
    def run_backfill_status_and_check_idempotence(self):
        retrigger_unprocessed.backfill_status()

        if self.status_corrupted:
            # Backfill only writes if updates_made is True; if updates were made,
            # status.json is rewritten cleanly from {}.
            effective = {}
        else:
            effective = self.model_status

        updates_made = False
        for filename in sorted(self.metadata_files):
            date_str = generate_report.extract_date_from_paper_data_path(filename)
            if date_str in self.report_dates and filename not in effective:
                effective[filename] = {
                    "initial_report_generated": True,
                    "papers_summarized": {},
                    "final_report_generated": True,
                }
                updates_made = True

        if updates_made:
            self.model_status = effective
            self.status_corrupted = False

        # Idempotence check: a second backfill_status() call MUST be a byte-for-byte no-op!
        before = self.status_file.read_text() if self.status_file.exists() else None
        retrigger_unprocessed.backfill_status()
        after = self.status_file.read_text() if self.status_file.exists() else None
        assert after == before

    @rule(failing_dates=st.sets(_MODEL_DATES, max_size=3))
    def run_process_incomplete(self, failing_dates):
        failing_filenames = {f"paper_metadata_{d}.txt" for d in failing_dates}
        invoked_files = []

        def fake_subprocess(command, check):
            paper_path = command[command.index("--paper_data_path") + 1]
            fname = os.path.basename(paper_path)
            invoked_files.append(fname)
            if fname in failing_filenames:
                raise subprocess.CalledProcessError(1, command)
            # Successful generate_report marks final_report_generated=True
            generate_report.update_status(paper_path, {"final_report_generated": True})
            return subprocess.CompletedProcess(command, 0)

        with patch("retrigger_unprocessed.subprocess.run", side_effect=fake_subprocess):
            returned_failures = retrigger_unprocessed.process_incomplete()

        base_status = {} if self.status_corrupted else self.model_status
        expected_to_process = sorted(
            fname
            for fname in self.metadata_files
            if fname not in base_status or not base_status[fname]["final_report_generated"]
        )
        expected_failures = [f for f in expected_to_process if f in failing_filenames]

        # Must process in sorted chronological order, skipping completed files,
        # continuing past failures, and returning exact failure list.
        assert invoked_files == expected_to_process
        assert returned_failures == expected_failures

        # Update model for files that succeeded
        for fname in expected_to_process:
            if fname not in failing_filenames:
                if self.status_corrupted:
                    self.model_status = {}
                    self.status_corrupted = False
                entry = self.model_status.setdefault(
                    fname,
                    {
                        "initial_report_generated": False,
                        "papers_summarized": {},
                        "final_report_generated": False,
                    },
                )
                entry["final_report_generated"] = True

    @invariant()
    def status_file_matches_reference_model(self):
        if self.status_corrupted:
            return
        if not self.model_status:
            if self.status_file.exists():
                assert json.loads(self.status_file.read_text()) == {}
            return

        actual = json.loads(self.status_file.read_text())
        assert set(actual.keys()) == set(self.model_status.keys())
        for fname, expected in self.model_status.items():
            assert actual[fname]["initial_report_generated"] == expected["initial_report_generated"]
            assert actual[fname]["papers_summarized"] == expected["papers_summarized"]
            assert actual[fname]["final_report_generated"] == expected["final_report_generated"]
            assert "last_updated" in actual[fname]


TestPipelineStatusStateMachine = PipelineStatusStateMachine.TestCase
TestPipelineStatusStateMachine.settings = settings(
    max_examples=40, stateful_step_count=15, deadline=None
)

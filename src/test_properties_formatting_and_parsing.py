"""Property-based tests for parsing, serialization, and markdown formatting.

Covers:
- json_to_markdown.py
- summarize_pdf.py (clean_markdown_blocks, add_excerpt_note, add_front_matter)
- generate_report.py (parse_model_response, inflate_prompt, extract_date_from_paper_data_path)
- preview_topic.py (parse_preview_response)
- fetch_papers.py (format_papers_metadata)
- list_md_files.py (collect_markdown_files)

Structured around Scott Wlaschin's patterns:
- "There and back again" (round-trip serialization/deserialization)
- "The more things change, the more they stay the same" (idempotence)
- "Different paths, same destination" (parser equivalence & path invariance)
- "Some things never change" (structural invariants & content preservation)
- "Solve a smaller problem first" (structural induction over lists)
"""

import json
import os
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace

import frontmatter
import pytest
import yaml
from hypothesis import assume, given, settings, strategies as st

import fetch_papers
import generate_report
import json_to_markdown
import list_md_files
import preview_topic
import summarize_pdf


# ---------------------------------------------------------------------------
# Reusable strategies
# ---------------------------------------------------------------------------

_SINGLE_LINE_SAFE = st.text(
    alphabet=st.characters(
        whitelist_categories=("L", "N", "P", "S", "Zs"),
        blacklist_characters="\r\n()[]`",
    ),
    min_size=1,
    max_size=50,
).map(str.strip).filter(bool)

_ARXIV_ID = st.from_regex(r"[0-9]{4}\.[0-9]{5}", fullmatch=True)
_ISO_DATE = st.dates(
    min_value=__import__("datetime").date(2020, 1, 1),
    max_value=__import__("datetime").date(2030, 12, 31),
).map(lambda d: d.strftime("%Y-%m-%d"))


@st.composite
def _paper_dict(draw):
    arxiv_id = draw(_ARXIV_ID)
    paper = {
        "title": draw(_SINGLE_LINE_SAFE),
        "relevance": draw(_SINGLE_LINE_SAFE),
        "url": f"https://arxiv.org/pdf/{arxiv_id}",
    }
    if draw(st.booleans()):
        paper["summary_path"] = f"{arxiv_id}.md"
    return paper


@st.composite
def _topic_block(draw):
    return {
        "topic": draw(_SINGLE_LINE_SAFE),
        "papers": draw(st.lists(_paper_dict(), min_size=0, max_size=4)),
    }


_JSON_SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10_000, max_value=10_000),
    st.floats(allow_nan=False, allow_infinity=False, width=32),
    st.text(max_size=30),
)
_JSON_CONTAINER = st.recursive(
    st.one_of(
        st.lists(_JSON_SCALARS, max_size=4),
        st.dictionaries(st.text(min_size=1, max_size=12), _JSON_SCALARS, max_size=4),
    ),
    lambda children: st.one_of(
        st.lists(children, max_size=3),
        st.dictionaries(st.text(min_size=1, max_size=12), children, max_size=3),
    ),
    max_leaves=10,
)


# ---------------------------------------------------------------------------
# 1. json_to_markdown: "There and back again", "Solve a smaller problem first",
#    and "Some things never change"
# ---------------------------------------------------------------------------

def _parse_report_markdown(md):
    """Inverse parser for json_to_markdown output used to verify round-trip fidelity."""
    blocks = [b for b in md.strip().split("\n\n") if b]
    assert blocks[0].startswith("# ")
    date_str = blocks[0][2:]
    topics = []
    current_topic = None
    current_paper = None

    for block in blocks[1:]:
        if block.startswith("## "):
            current_topic = {"topic": block[3:], "papers": []}
            topics.append(current_topic)
            current_paper = None
        elif block == "No paper recommendations for this topic.":
            assert current_topic is not None
        elif block.startswith("### "):
            current_paper = {"title": block[4:]}
            current_topic["papers"].append(current_paper)
        elif block.startswith("**Relevance:** "):
            current_paper["relevance"] = block[len("**Relevance:** "):]
        else:
            full_match = re.search(r"📄 \*\*\[Full paper\]\(([^)]+)\)\*\*", block)
            assert full_match is not None, f"Unexpected link block: {block!r}"
            current_paper["url"] = full_match.group(1)
            sum_match = re.search(r"💡 \*\*\[Summary\]\(([^)]+)\)\*\*", block)
            if sum_match is not None:
                link = sum_match.group(1)
                assert link.endswith("/")
                current_paper["summary_path"] = link[:-1] + ".md"

    return date_str, topics


@given(data=st.lists(_topic_block(), min_size=0, max_size=6), date_str=_ISO_DATE)
def test_json_to_markdown_round_trip_and_count_invariants(data, date_str):
    """There and back again + Some things never change:

    Serializing a report to Markdown and parsing it back recovers the exact
    date, topics, papers, relevance texts, URLs, and summary paths.
    """
    md = json_to_markdown.json_to_markdown(data, date_str)
    parsed_date, parsed_data = _parse_report_markdown(md)

    assert parsed_date == date_str
    assert parsed_data == data

    # Count invariants
    lines = md.splitlines()
    assert sum(1 for line in lines if line.startswith("## ")) == len(data)
    assert sum(1 for line in lines if line.startswith("### ")) == sum(
        len(t["papers"]) for t in data
    )
    assert sum(
        1 for line in lines if line == "No paper recommendations for this topic."
    ) == sum(1 for t in data if not t["papers"])


@given(
    left=st.lists(_topic_block(), min_size=0, max_size=4),
    right=st.lists(_topic_block(), min_size=0, max_size=4),
    date_str=_ISO_DATE,
)
def test_json_to_markdown_structural_induction(left, right, date_str):
    """Solve a smaller problem first (structural induction):

    Rendering (left + right) equals rendering left followed by the body of right.
    """
    header = f"# {date_str}\n\n"
    md_left = json_to_markdown.json_to_markdown(left, date_str)
    md_right = json_to_markdown.json_to_markdown(right, date_str)
    md_both = json_to_markdown.json_to_markdown(left + right, date_str)

    assert md_right.startswith(header)
    assert md_both == md_left + md_right[len(header):]


# ---------------------------------------------------------------------------
# 2. summarize_pdf: clean_markdown_blocks, add_excerpt_note, add_front_matter
#    Patterns: "There and back again", "Idempotence", "Some things never change"
# ---------------------------------------------------------------------------

_MD_LINE_CHARS = st.characters(
    whitelist_categories=("L", "N", "P", "S", "Zs"),
    blacklist_characters="\r\n",
)


@given(
    body_lines=st.lists(
        st.text(alphabet=_MD_LINE_CHARS, min_size=0, max_size=40),
        min_size=1,
        max_size=6,
    ),
    newline=st.sampled_from(["\n", "\r\n"]),
    open_ws=st.text(alphabet=" \t", max_size=4),
    close_ws=st.text(alphabet=" \t\r\n", max_size=6),
)
def test_clean_markdown_blocks_round_trip_and_idempotence(
    body_lines, newline, open_ws, close_ws
):
    """There and back again + Idempotence:

    Wrapping arbitrary multiline markdown (including blank lines) in LF or CRLF
    ```markdown ... ``` fences—even with trailing whitespace or blank lines
    after the closing fence—recovers the exact body, and cleaning twice is a no-op.
    """
    body = newline.join(body_lines)
    assume(not body.startswith("```markdown"))
    assume(not re.search(r"\r?\n```\s*\Z", body))

    wrapped = f"```markdown{open_ws}{newline}{body}{newline}```{close_ws}"
    cleaned = summarize_pdf.clean_markdown_blocks(wrapped)

    assert cleaned == body
    assert summarize_pdf.clean_markdown_blocks(cleaned) == cleaned


@given(
    prose=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789 \n#*-",
        min_size=1,
        max_size=60,
    ).filter(lambda s: not s.startswith("```markdown")),
    lang=st.sampled_from(["python", "json", "bash", ""]),
    code=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_ =()", min_size=1, max_size=40),
    newline=st.sampled_from(["\n", "\r\n"]),
    trailing_ws=st.text(alphabet=" \t\r\n", max_size=4),
)
def test_clean_markdown_blocks_preserves_trailing_fenced_code_blocks(
    prose, lang, code, newline, trailing_ws
):
    """Invariant: Plain markdown ending in a legitimate fenced code block is never corrupted."""
    doc = f"{prose}{newline}```{lang}{newline}{code}{newline}```{trailing_ws}"
    assert summarize_pdf.clean_markdown_blocks(doc) == doc


@given(
    title_core=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 :-_/",
        min_size=1,
        max_size=40,
    ).map(lambda s: s.strip("#* \t")).filter(bool),
    body_lines=st.lists(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,:;!?-",
            min_size=1,
            max_size=50,
        ).map(str.strip).filter(lambda s: bool(s) and s != "---"),
        min_size=1,
        max_size=4,
    ),
    leading_blank_lines=st.lists(st.text(alphabet=" \t", max_size=3), min_size=0, max_size=3),
    newline=st.sampled_from(["\n", "\r\n"]),
    close_ws=st.text(alphabet=" \t\r\n", max_size=5),
    excerpt=st.one_of(
        st.none(),
        st.just("the first 25 and last 5 of its 79 main-text pages"),
    ),
    date_str=_ISO_DATE,
    arxiv_id=_ARXIV_ID,
)
def test_clean_markdown_blocks_to_add_front_matter_extracts_non_empty_title(
    title_core,
    body_lines,
    leading_blank_lines,
    newline,
    close_ws,
    excerpt,
    date_str,
    arxiv_id,
):
    """Different paths, same destination + Invariant (end-to-end cleanup -> front matter):

    Wrapping a summary in ```markdown fences with arbitrary leading blank lines,
    LF/CRLF endings, and trailing blank lines produces the exact same non-empty
    front-matter title and body as a clean summary without fences or blank lines.
    """
    body_lf = "\n\n".join(body_lines)
    body_nl = f"{newline}{newline}".join(body_lines)
    leading = "".join(f"{ws}{newline}" for ws in leading_blank_lines)
    fenced = f"```markdown{newline}{leading}# {title_core}{newline}{newline}{body_nl}{newline}```{close_ws}"
    plain = f"# {title_core}\n\n{body_lf}"
    summary_path = f"docs/{date_str}/{arxiv_id}.md"

    cleaned = summarize_pdf.clean_markdown_blocks(fenced)
    if excerpt:
        cleaned = summarize_pdf.add_excerpt_note(cleaned, excerpt)
        plain = summarize_pdf.add_excerpt_note(plain, excerpt)

    post_from_fenced = frontmatter.loads(summarize_pdf.add_front_matter(cleaned, summary_path))
    post_from_plain = frontmatter.loads(summarize_pdf.add_front_matter(plain, summary_path))

    assert post_from_fenced.metadata["title"] == title_core.replace(":", "&#58;")
    assert post_from_fenced.metadata == post_from_plain.metadata
    assert post_from_fenced.content.replace("\r\n", "\n") == post_from_plain.content


@given(
    title_core=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 :-_/",
        min_size=1,
        max_size=40,
    ).map(lambda s: s.strip("#* ")).filter(bool),
    heading_prefix=st.sampled_from(["# ", "## ", "**", "### ", ""]),
    heading_suffix=st.sampled_from(["", "**", "  "]),
    body_paragraphs=st.lists(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,:;!?-",
            min_size=1,
            max_size=60,
        ).map(str.strip).filter(lambda s: bool(s) and s != "---"),
        min_size=1,
        max_size=4,
    ),
    repeat_title_in_body=st.booleans(),
    date_str=_ISO_DATE,
    arxiv_id=_ARXIV_ID,
)
def test_add_front_matter_round_trip_and_body_preservation(
    title_core,
    heading_prefix,
    heading_suffix,
    body_paragraphs,
    repeat_title_in_body,
    date_str,
    arxiv_id,
):
    """There and back again + Invariant:

    add_front_matter output always parses back cleanly with frontmatter.loads():
    - metadata has layout='paper', colon-escaped title, permalink, and arXiv pdf_url
    - the entire body is preserved verbatim, even if the title line repeats inside the body!
    """
    title_line = f"{heading_prefix}{title_core}{heading_suffix}"
    paragraphs = list(body_paragraphs)
    if repeat_title_in_body:
        paragraphs.append(f"As discussed in {title_line}, this repeats the heading.")
    body = "\n\n".join(paragraphs)
    summary = f"{title_line}\n\n{body}"
    summary_path = f"docs/{date_str}/{arxiv_id}.md"

    result = summarize_pdf.add_front_matter(summary, summary_path)
    post = frontmatter.loads(result)

    assert post.metadata["layout"] == "paper"
    assert post.metadata["title"] == title_line.strip("#* ").replace(":", "&#58;")
    assert post.metadata["permalink"] == f"{date_str}/{arxiv_id}/"
    assert post.metadata["pdf_url"] == f"https://arxiv.org/pdf/{arxiv_id}"
    assert post.content.strip() == body


@given(
    title_core=_SINGLE_LINE_SAFE,
    story=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,!?\n",
        min_size=1,
        max_size=80,
    ).filter(lambda s: bool(s.strip()) and not s.lstrip().startswith("---")),
    excerpt=st.from_regex(r"the first [1-9][0-9]? and last [0-9] of its [1-9][0-9]? main-text pages", fullmatch=True),
    date_str=_ISO_DATE,
    arxiv_id=_ARXIV_ID,
)
def test_add_excerpt_note_composes_cleanly_with_add_front_matter(
    title_core, story, excerpt, date_str, arxiv_id
):
    """Different paths, same destination + Invariant:

    Adding an excerpt note before add_front_matter preserves identical front-matter
    metadata and places the italic note strictly ahead of the story body.
    """
    summary = f"# {title_core}\n\n{story}"
    summary_path = f"docs/{date_str}/{arxiv_id}.md"

    plain_post = frontmatter.loads(summarize_pdf.add_front_matter(summary, summary_path))
    with_note = summarize_pdf.add_excerpt_note(summary, excerpt)
    noted_post = frontmatter.loads(summarize_pdf.add_front_matter(with_note, summary_path))

    assert noted_post.metadata == plain_post.metadata
    expected_note = f"*This summary is based on an excerpt of a long paper: {excerpt}.*"
    assert noted_post.content == f"{expected_note}\n\n{story.strip()}"


# ---------------------------------------------------------------------------
# 3. JSON response parsing: parse_model_response vs parse_preview_response
#    Patterns: "There and back again", "Different paths, same destination",
#              "The test oracle"
# ---------------------------------------------------------------------------

@given(
    payload=_JSON_CONTAINER,
    preamble=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 :\n-",
        max_size=40,
    ),
    fence=st.sampled_from(["", "```json\n", "```\n", "```JSON\n"]),
    leading_ws=st.text(alphabet=" \t\n", max_size=4),
    trailing_ws=st.text(alphabet=" \t\n", max_size=4),
    wrap_in_object=st.booleans(),
)
def test_json_response_parsers_round_trip_and_agree(
    payload, preamble, fence, leading_ws, trailing_ws, wrap_in_object
):
    """There and back again + Different paths, same destination (Oracle equivalence):

    Arbitrary JSON containers survive arbitrary whitespace, preambles, markdown
    code fences, and .text response wrappers identically in both
    generate_report.parse_model_response and preview_topic.parse_preview_response.
    """
    encoded = json.dumps(payload)
    closing = "\n```" if fence else ""
    raw = f"{leading_ws}{preamble}{fence}{encoded}{closing}{trailing_ws}"
    inp = SimpleNamespace(text=raw) if wrap_in_object else raw

    parsed_report = generate_report.parse_model_response(inp)
    parsed_preview = preview_topic.parse_preview_response(inp)

    assert parsed_report == payload
    assert parsed_preview == payload


@given(
    garbage=st.text(min_size=0, max_size=60).filter(
        lambda s: "{" not in s and "[" not in s
    )
)
def test_parse_preview_response_never_writes_files_on_invalid_input(garbage):
    """Invariant (dry-run guarantee):

    On invalid JSON input, parse_preview_response always raises ValueError and
    never creates error_response.txt or any other file.
    """
    # Ensure garbage is genuinely not valid JSON (e.g., reject "123", "true", "null")
    try:
        json.loads(garbage.strip())
        assume(False)
    except json.JSONDecodeError:
        pass

    with tempfile.TemporaryDirectory() as tmpdir:
        old_cwd = os.getcwd()
        try:
            os.chdir(tmpdir)
            with pytest.raises(ValueError, match="not valid JSON"):
                preview_topic.parse_preview_response(garbage)
            assert list(Path(tmpdir).iterdir()) == []
        finally:
            os.chdir(old_cwd)


# ---------------------------------------------------------------------------
# 4. Prompt inflation & path date extraction
#    Patterns: "Some things never change", "Different paths, same destination"
# ---------------------------------------------------------------------------

@given(
    paper_data=st.one_of(
        st.text(alphabet=st.characters(blacklist_characters="\r"), max_size=80),
        st.just("Paper about {topics} formatting and {paper_data} injection."),
        st.text(alphabet=st.characters(blacklist_characters="\r"), max_size=40).map(
            lambda s: f"Abstract with {{topics}} inside: {s}"
        ),
    ),
    topics=st.lists(
        st.fixed_dictionaries(
            {
                "topic": st.text(
                    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 -{}",
                    min_size=1,
                    max_size=30,
                ).map(str.strip).filter(bool),
                "description": st.one_of(
                    st.text(
                        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,-{}",
                        min_size=1,
                        max_size=40,
                    ).map(str.strip).filter(bool),
                    st.just("Covers {paper_data} benchmarks."),
                ),
            }
        ),
        min_size=1,
        max_size=5,
    ),
    topics_first=st.booleans(),
)
def test_inflate_prompt_preserves_verbatim_data_without_cross_substitution(
    paper_data, topics, topics_first
):
    """Some things never change + Different paths, same destination:

    1. Both paper_data and the formatted topics block appear verbatim in the
       inflated prompt—even when paper_data literally contains '{topics}' or
       a topic description contains '{paper_data}'.
    2. Placeholder order in the template produces the exact expected concatenation.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        template_path = tmp / "template.txt"
        paper_path = tmp / "papers.txt"
        topics_path = tmp / "topics.yaml"

        template = (
            "HEAD\n{topics}\nMID\n{paper_data}\nTAIL"
            if topics_first
            else "HEAD\n{paper_data}\nMID\n{topics}\nTAIL"
        )
        template_path.write_text(template, encoding="utf-8")
        paper_path.write_text(paper_data, encoding="utf-8", newline="")
        topics_path.write_text(yaml.safe_dump(topics), encoding="utf-8")

        prompt, loaded_topics = generate_report.inflate_prompt(
            str(template_path), str(paper_path), str(topics_path)
        )

    expected_topics_str = "\n".join(
        f"{idx + 1}. {t['topic']}\n{t['description']}"
        for idx, t in enumerate(topics)
    )
    expected_prompt = (
        f"HEAD\n{expected_topics_str}\nMID\n{paper_data}\nTAIL"
        if topics_first
        else f"HEAD\n{paper_data}\nMID\n{expected_topics_str}\nTAIL"
    )
    assert loaded_topics == topics
    assert prompt == expected_prompt


@given(
    parent_segments=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._-", min_size=1, max_size=12).filter(
            lambda s: s not in {".", ".."}
        ),
        min_size=0,
        max_size=4,
    ),
    prefix=st.sampled_from(["paper_metadata_", "report_", ""]),
    date_str=_ISO_DATE,
    ext=st.sampled_from([".txt", ".json", ".md"]),
)
def test_extract_date_from_paper_data_path_invariant_to_parent_directories(
    parent_segments, prefix, date_str, ext
):
    """Different paths, same destination:

    Date extraction depends solely on the filename and is completely invariant
    to parent directory names (even those containing dots or underscores).
    """
    filename = f"{prefix}{date_str}{ext}"
    full_path = os.path.join(*parent_segments, filename) if parent_segments else filename
    assert generate_report.extract_date_from_paper_data_path(full_path) == date_str
    assert generate_report.extract_date_from_paper_data_path(filename) == date_str


# ---------------------------------------------------------------------------
# 5. fetch_papers.format_papers_metadata & list_md_files.collect_markdown_files
#    Patterns: "There and back again", "Some things never change", "Idempotence"
# ---------------------------------------------------------------------------

@given(
    papers=st.lists(
        st.fixed_dictionaries(
            {
                "title": _SINGLE_LINE_SAFE,
                "paper": st.fixed_dictionaries(
                    {
                        "id": _ARXIV_ID,
                        "summary": st.text(
                            alphabet=st.characters(
                                whitelist_categories=("L", "N", "P", "Zs"),
                                blacklist_characters="\r",
                            )
                            | st.just("\n"),
                            min_size=1,
                            max_size=80,
                        ),
                    }
                ),
            }
        ),
        min_size=0,
        max_size=8,
    )
)
def test_format_papers_metadata_round_trip_and_single_line_summary_invariant(papers):
    """There and back again + Invariant:

    Formatting Hugging Face paper metadata produces 4 lines per paper, flattens
    all newlines inside summaries, and parses back to the exact titles, arXiv IDs,
    and flattened summaries.
    """
    formatted = fetch_papers.format_papers_metadata(papers)
    lines = formatted.splitlines()
    assert len(lines) == 4 * len(papers)

    for idx, paper in enumerate(papers):
        title_line, pdf_line, summary_line, sep_line = lines[4 * idx : 4 * idx + 4]
        assert title_line == f"Title: {paper['title']}"
        assert pdf_line == f"PDF: https://arxiv.org/pdf/{paper['paper']['id']}"
        assert summary_line == f"Summary: {paper['paper']['summary'].replace(chr(10), ' ')}"
        assert sep_line == "---"


@given(
    dates=st.sets(_ISO_DATE, min_size=0, max_size=10),
    site_dates=st.sets(_ISO_DATE, min_size=0, max_size=4),
    include_root_index=st.booleans(),
)
def test_collect_markdown_files_ordering_exclusions_and_yaml_round_trip(
    dates, site_dates, include_root_index
):
    """Hard to prove, easy to verify + There and back again + Idempotence:

    - Output is sorted strictly newest-first (descending by title).
    - Root docs/index.md and everything under _site/ are always excluded.
    - Non-index markdown files (individual paper summaries) are excluded.
    - Writing YAML via main() and reading it back recovers the exact entries,
      and running main() twice is byte-for-byte idempotent.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        docs_dir = Path(tmpdir) / "docs"
        (docs_dir / "_data").mkdir(parents=True)
        if include_root_index:
            (docs_dir / "index.md").write_text("# Home\n")
        for d in dates:
            day_dir = docs_dir / d
            day_dir.mkdir(parents=True, exist_ok=True)
            (day_dir / "index.md").write_text(f"# {d}\n")
            (day_dir / "2601.00001.md").write_text("# Summary\n")
        for sd in site_dates:
            site_day = docs_dir / "_site" / sd
            site_day.mkdir(parents=True, exist_ok=True)
            (site_day / "index.md").write_text("# Built site\n")

        collected = list_md_files.collect_markdown_files(str(docs_dir))
        expected_dates = sorted(dates, reverse=True)
        assert collected == [{"title": d, "url": d} for d in expected_dates]

        out_path = docs_dir / "_data" / "markdown_files.yml"
        list_md_files.main(str(docs_dir), str(out_path))
        first_bytes = out_path.read_text()
        assert yaml.safe_load(first_bytes) == collected

        # Idempotence
        list_md_files.main(str(docs_dir), str(out_path))
        assert out_path.read_text() == first_bytes

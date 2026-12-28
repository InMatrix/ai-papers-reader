"""Property-based tests for pdf_preprocessor.py.

Structured around Scott Wlaschin's seven property-based testing patterns:
- Different paths, same destination (commutativity / invariance under noise)
- Some things never change (invariants under transformation)
- The more things change, the more they stay the same (idempotence)
- Solve a smaller problem first (structural induction)
- Hard to prove, easy to verify (postcondition & maximality verification)
- The test oracle (comparison against a simple reference model)
"""

from io import BytesIO
from unittest.mock import Mock, patch

import pytest
import requests
from hypothesis import assume, given, settings, strategies as st
from pypdf import PdfReader, PdfWriter

import pdf_preprocessor


# ---------------------------------------------------------------------------
# Helpers & reusable strategies
# ---------------------------------------------------------------------------

def _numbered_pdf(page_count):
    """Build blank pages whose widths record their original 0-based page index."""
    writer = PdfWriter()
    for page_number in range(page_count):
        writer.add_blank_page(width=100 + page_number, height=100)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def _page_numbers(pdf_content):
    return [
        int(page.mediabox.width) - 100
        for page in PdfReader(BytesIO(pdf_content)).pages
    ]


class _FakePage:
    def __init__(self, text):
        self._text = text

    def extract_text(self):
        return self._text


class _FakeReader:
    def __init__(self, texts):
        self.pages = [_FakePage(t) for t in texts]


def _make_fake_writer_class(page_byte_sizes):
    """Return a PdfWriter stand-in whose serialized size is the sum of page sizes.

    Each page object carries its index as an integer so we can verify exact page
    selection, byte limits, and maximality rapidly over hundreds of examples.
    """

    class FakeWriter:
        def __init__(self):
            self.pages = []

        def add_page(self, page, excluded_keys=()):
            self.pages.append(page)

        def write(self, stream):
            total_bytes = sum(page_byte_sizes[idx] for idx in self.pages)
            stream.write(b"x" * total_bytes)

    return FakeWriter


_SAFE_LINE_CHARS = st.characters(
    whitelist_categories=("L", "N", "P", "S"),
    blacklist_characters="\r\n",
)
_PLAIN_LINE = st.text(alphabet=_SAFE_LINE_CHARS, min_size=1, max_size=40).filter(
    lambda line: pdf_preprocessor._normalize_heading(line)
    not in set(pdf_preprocessor.DEFAULT_REFERENCE_HEADINGS)
)
_REF_HEADING_TEXT = st.sampled_from(
    [
        "References",
        "REFERENCES",
        "Bibliography",
        "Works Cited",
        "6 References",
        "6. References",
        "6.1) References:",
        "IV. Bibliography:",
        "  ix)  works   cited  : ",
    ]
)
_LINE_ENDING = st.sampled_from(["\n", "\r\n"])


# ---------------------------------------------------------------------------
# 1. Streaming download & resume
#    Patterns: "Different paths, same destination", "Some things never change",
#              "The test oracle"
# ---------------------------------------------------------------------------

class _ProgrammableResponse:
    def __init__(self, chunks, status_code=200, fail_after_chunks=None):
        self._chunks = chunks
        self.status_code = status_code
        self._fail_after_chunks = fail_after_chunks
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def iter_content(self, chunk_size):
        for idx, chunk in enumerate(self._chunks):
            yield chunk
            if self._fail_after_chunks is not None and idx + 1 >= self._fail_after_chunks:
                raise requests.Timeout("mid-stream timeout")

    def close(self):
        self.closed = True


@st.composite
def _download_plan(draw):
    """Generate a non-empty payload and a sequence of transient faults before success."""
    payload = draw(st.binary(min_size=1, max_size=256))
    fault_kinds = draw(
        st.lists(
            st.one_of(
                st.tuples(
                    st.just("http"),
                    st.sampled_from(sorted(pdf_preprocessor.RETRYABLE_HTTP_STATUSES)),
                ),
                st.tuples(st.just("timeout"), st.none()),
                st.tuples(
                    st.just("partial_drop"),
                    st.booleans(),  # whether server honors Range (206) or resends full (200)
                    st.integers(min_value=1, max_value=max(1, len(payload))),
                ),
            ),
            min_size=0,
            max_size=5,
        )
    )
    final_honors_range = draw(st.booleans())
    final_chunk_size = draw(st.integers(min_value=1, max_value=32))
    return payload, fault_kinds, final_honors_range, final_chunk_size


@given(plan=_download_plan(), backoff=st.floats(min_value=0.0, max_value=5.0, allow_nan=False, allow_infinity=False))
def test_download_pdf_reconstructs_exact_payload_across_arbitrary_faults(plan, backoff):
    """Different paths, same destination + Invariant:

    Whether delivered in one 200 response or interrupted by arbitrary retryable
    HTTP errors, timeouts, partial 206 resumes, and Range-ignoring 200 resets,
    download_pdf always returns the exact payload bytes, closes every response,
    and sleeps with exponential backoff.
    """
    payload, faults, final_honors_range, final_chunk_size = plan
    opened_responses = []
    attempt_idx = 0

    def slice_from_range(headers, honor_range):
        range_header = headers.get("Range")
        if honor_range and range_header and range_header.startswith("bytes="):
            offset = int(range_header[len("bytes="):-1])
            return payload[offset:], 206
        return payload, 200

    class FaultySession:
        def get(self, url, headers=None, stream=True, timeout=None):
            nonlocal attempt_idx
            headers = headers or {}
            if attempt_idx < len(faults):
                fault = faults[attempt_idx]
                attempt_idx += 1
                kind = fault[0]
                if kind == "http":
                    resp = _ProgrammableResponse([], status_code=fault[1])
                    opened_responses.append(resp)
                    return resp
                if kind == "timeout":
                    raise requests.Timeout("connect timed out")
                # partial_drop: send a prefix (possibly empty if already complete) then fail
                _, honor_range, cut = fault
                data, status = slice_from_range(headers, honor_range)
                prefix = data[: min(cut, max(1, len(data)))]
                if not prefix:
                    # Simulate a read timeout before any response object is returned
                    raise requests.Timeout("empty drop")
                resp = _ProgrammableResponse(
                    [prefix],
                    status_code=status,
                    fail_after_chunks=1,
                )
                opened_responses.append(resp)
                return resp

            data, status = slice_from_range(headers, final_honors_range)
            chunks = [
                data[i : i + final_chunk_size]
                for i in range(0, len(data), final_chunk_size)
            ]
            # If the server returns 206 with 0 remaining bytes because the
            # previous partial_drop happened to yield the entire payload before
            # raising, a real Range request would have been satisfied or resent;
            # simulate standard full resend when nothing remains to stream.
            if not chunks:
                status = 200
                chunks = [
                    payload[i : i + final_chunk_size]
                    for i in range(0, len(payload), final_chunk_size)
                ]
            resp = _ProgrammableResponse(chunks, status_code=status)
            opened_responses.append(resp)
            return resp

    config = {
        "pdf": {
            "download_connect_timeout_seconds": 5,
            "download_read_timeout_seconds": 10,
            "download_retries": len(faults),
            "download_retry_backoff_seconds": backoff,
            "download_chunk_size_bytes": final_chunk_size,
        }
    }

    sleep_calls = []
    with patch.object(pdf_preprocessor, "load_config", return_value=config), patch.object(
        pdf_preprocessor.time, "sleep", side_effect=sleep_calls.append
    ):
        result = pdf_preprocessor.download_pdf(
            "https://arxiv.org/pdf/2601.00001", session=FaultySession()
        )

    assert result == payload
    assert all(resp.closed for resp in opened_responses)
    assert sleep_calls == [backoff * (2**i) for i in range(len(faults))]


@given(
    status_code=st.integers(min_value=400, max_value=599).filter(
        lambda code: code not in pdf_preprocessor.RETRYABLE_HTTP_STATUSES
    ),
    retries=st.integers(min_value=0, max_value=5),
)
def test_download_pdf_never_retries_non_retryable_http_errors(status_code, retries):
    """Invariant: Non-retryable HTTP errors fail on the very first attempt and close response."""
    calls = 0
    resp = _ProgrammableResponse([], status_code=status_code)

    class SingleErrorSession:
        def get(self, url, **kwargs):
            nonlocal calls
            calls += 1
            return resp

    config = {"pdf": {"download_retries": retries, "download_retry_backoff_seconds": 1}}
    with patch.object(pdf_preprocessor, "load_config", return_value=config), patch.object(
        pdf_preprocessor.time, "sleep"
    ) as mock_sleep:
        with pytest.raises(requests.HTTPError):
            pdf_preprocessor.download_pdf(
                "https://arxiv.org/pdf/2601.00001", session=SingleErrorSession()
            )

    assert calls == 1
    assert resp.closed
    mock_sleep.assert_not_called()


# ---------------------------------------------------------------------------
# 2. Section heading normalization & References detection
#    Patterns: "Different paths, same destination", "Idempotence",
#              "Hard to prove, easy to verify", "Solve a smaller problem first"
# ---------------------------------------------------------------------------

@given(
    base=st.sampled_from(["references", "bibliography", "works cited"]),
    prefix=st.sampled_from(["", "1 ", "6. ", "12) ", "3.2.1 ", "IV. ", "ix) ", "XII "]),
    leading_ws=st.text(alphabet=" \t", max_size=4),
    trailing_ws=st.text(alphabet=" \t", max_size=4),
    colons=st.text(alphabet=":", max_size=3),
    uppercase=st.booleans(),
)
def test_normalize_heading_invariant_under_formatting_noise(
    base, prefix, leading_ws, trailing_ws, colons, uppercase
):
    """Different paths, same destination:

    Arbitrary whitespace, capitalization, trailing colons, and numeric/Roman
    section prefixes all normalize to the same canonical heading.
    """
    stylized = base.upper() if uppercase else base.title()
    spaced = "   ".join(stylized.split(" "))
    raw = f"{leading_ws}{prefix}{spaced}{colons}{trailing_ws}"
    normalized = pdf_preprocessor._normalize_heading(raw)

    assert normalized == base
    # Idempotence: normalizing an already-normalized canonical heading is a no-op
    assert pdf_preprocessor._normalize_heading(normalized) == normalized


@given(
    headings=st.lists(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ",
            min_size=1,
            max_size=20,
        ),
        min_size=1,
        max_size=10,
    ),
    shuffle_seed=st.integers(min_value=0, max_value=10_000),
)
def test_reference_headings_order_and_duplicate_invariance(headings, shuffle_seed):
    """Different paths, same destination + Idempotence:

    Permuting, duplicating, adding internal whitespace, or upper-casing
    configured headings yields the exact same normalized set.
    """
    import random

    permuted = list(headings)
    random.Random(shuffle_seed).shuffle(permuted)
    duplicated = permuted + [f"  {h.upper()}  " for h in headings]

    base_set = pdf_preprocessor._reference_headings({"references_headings": headings})
    dup_set = pdf_preprocessor._reference_headings({"references_headings": duplicated})
    assert base_set == dup_set


@given(
    lines=st.lists(st.one_of(_PLAIN_LINE, _REF_HEADING_TEXT), min_size=0, max_size=15),
    ending=_LINE_ENDING,
)
def test_reference_heading_position_easy_to_verify_postconditions(lines, ending):
    """Hard to prove, easy to verify:

    Any returned offset must lie on a line boundary whose line normalizes to a
    configured heading, and NO subsequent line may match.
    """
    headings = set(pdf_preprocessor.DEFAULT_REFERENCE_HEADINGS)
    text = ending.join(lines)
    pos = pdf_preprocessor._reference_heading_position(text, headings)

    matching_indices = [
        i for i, line in enumerate(lines)
        if pdf_preprocessor._normalize_heading(line) in headings
    ]
    if not matching_indices:
        assert pos is None
    else:
        assert pos is not None
        assert 0 <= pos < len(text)
        assert pos == 0 or text[pos - 1] in ("\n", "\r")
        tail_lines = text[pos:].splitlines()
        assert pdf_preprocessor._normalize_heading(tail_lines[0]) in headings
        assert all(
            pdf_preprocessor._normalize_heading(later) not in headings
            for later in tail_lines[1:]
        )


@given(
    left_lines=st.lists(st.one_of(_PLAIN_LINE, _REF_HEADING_TEXT), min_size=0, max_size=8),
    right_lines=st.lists(st.one_of(_PLAIN_LINE, _REF_HEADING_TEXT), min_size=0, max_size=8),
)
def test_reference_heading_position_structural_induction(left_lines, right_lines):
    """Solve a smaller problem first (structural induction):

    Splitting a document into left + right halves determines the combined match
    position directly from the sub-results.
    """
    headings = set(pdf_preprocessor.DEFAULT_REFERENCE_HEADINGS)
    left_text = "".join(f"{line}\n" for line in left_lines)
    right_text = "".join(f"{line}\n" for line in right_lines)

    left_pos = pdf_preprocessor._reference_heading_position(left_text, headings)
    right_pos = pdf_preprocessor._reference_heading_position(right_text, headings)
    combined_pos = pdf_preprocessor._reference_heading_position(
        left_text + right_text, headings
    )

    if right_pos is not None:
        assert combined_pos == len(left_text) + right_pos
    else:
        assert combined_pos == left_pos


@given(
    left_pages=st.lists(st.one_of(_PLAIN_LINE, _REF_HEADING_TEXT), min_size=0, max_size=6),
    right_pages=st.lists(st.one_of(_PLAIN_LINE, _REF_HEADING_TEXT), min_size=0, max_size=6),
)
def test_find_references_page_structural_induction(left_pages, right_pages):
    """Solve a smaller problem first (structural induction):

    find_references_page(left + right) is len(left) + r when right has a match
    at r, otherwise find_references_page(left).
    """
    cfg = {"stop_at_references": True}
    left_res = pdf_preprocessor.find_references_page(_FakeReader(left_pages), cfg)
    right_res = pdf_preprocessor.find_references_page(_FakeReader(right_pages), cfg)
    combined_res = pdf_preprocessor.find_references_page(
        _FakeReader(left_pages + right_pages), cfg
    )

    if right_res is not None:
        assert combined_res == len(left_pages) + right_res
    else:
        assert combined_res == left_res

    # Disabled flag always returns None
    assert (
        pdf_preprocessor.find_references_page(
            _FakeReader(left_pages + right_pages), {"stop_at_references": False}
        )
        is None
    )


# ---------------------------------------------------------------------------
# 3. Byte-limit fitting, excerpt capping, and PDF truncation
#    Patterns: "Some things never change", "Hard to prove, easy to verify",
#              "The more things change, the more they stay the same" (Idempotence)
# ---------------------------------------------------------------------------

@given(
    page_sizes=st.lists(st.integers(min_value=1, max_value=50), min_size=1, max_size=20),
    max_pages=st.integers(min_value=1, max_value=25),
    max_bytes=st.integers(min_value=1, max_value=200),
)
def test_fit_pdf_to_byte_limit_invariants_and_maximality(page_sizes, max_pages, max_bytes):
    """Invariants + Hard to prove, easy to verify (maximality):

    _fit_pdf_to_byte_limit always respects the page cap, fits max_bytes whenever
    even page 0 fits, and is maximal (keeping one more page would exceed max_bytes).
    """
    reader = Mock(pages=list(range(len(page_sizes))))
    fake_writer = _make_fake_writer_class(page_sizes)

    with patch.object(pdf_preprocessor, "PdfWriter", fake_writer):
        content, kept = pdf_preprocessor._fit_pdf_to_byte_limit(reader, max_pages, max_bytes)

    upper = min(max_pages, len(page_sizes))
    assert 1 <= kept <= upper
    assert len(content) == sum(page_sizes[:kept])

    if page_sizes[0] <= max_bytes:
        assert len(content) <= max_bytes
    else:
        assert kept == 1

    # Maximality: if we could have kept one more page, it must exceed max_bytes
    if kept < upper:
        assert sum(page_sizes[: kept + 1]) > max_bytes


@st.composite
def _excerpt_params(draw):
    main_text_pages = draw(st.integers(min_value=3, max_value=25))
    max_main = draw(st.integers(min_value=2, max_value=main_text_pages - 1))
    tail_pages = draw(st.integers(min_value=1, max_value=max_main - 1))
    head_pages = max_main - tail_pages
    page_sizes = draw(
        st.lists(
            st.integers(min_value=1, max_value=40),
            min_size=main_text_pages,
            max_size=main_text_pages,
        )
    )
    max_bytes = draw(st.integers(min_value=1, max_value=250))
    return main_text_pages, head_pages, tail_pages, page_sizes, max_bytes


@given(params=_excerpt_params())
def test_fit_excerpt_to_byte_limit_preserves_tail_priority_and_maximality(params):
    """Invariants + Hard to prove, easy to verify:

    - Kept head/tail ranges never overlap and stay within bounds.
    - Tail pages are NEVER dropped while head_pages > 1 (conclusions saved for last).
    - Output fits max_bytes unless even the single first page exceeds max_bytes.
    - Result is maximal along the head-first, tail-second reduction order.
    """
    main_text_pages, init_head, init_tail, page_sizes, max_bytes = params
    reader = Mock(pages=list(range(main_text_pages)))
    fake_writer = _make_fake_writer_class(page_sizes)

    with patch.object(pdf_preprocessor, "PdfWriter", fake_writer):
        content, kept_head, kept_tail = pdf_preprocessor._fit_excerpt_to_byte_limit(
            reader, main_text_pages, init_head, init_tail, max_bytes
        )

    assert 1 <= kept_head <= init_head
    assert 0 <= kept_tail <= init_tail
    assert kept_head + kept_tail <= main_text_pages

    selected = [*range(kept_head), *range(main_text_pages - kept_tail, main_text_pages)]
    assert selected == sorted(set(selected))  # strictly increasing, no overlap
    assert len(content) == sum(page_sizes[i] for i in selected)

    # Tail priority invariant: tail is only reduced once head is down to 1
    if kept_tail < init_tail:
        assert kept_head == 1

    # Byte-cap invariant
    if page_sizes[0] <= max_bytes:
        assert len(content) <= max_bytes
    else:
        assert (kept_head, kept_tail) == (1, 0)

    # Maximality check: undoing the last drop must exceed max_bytes
    if kept_tail < init_tail:
        wider = [*range(kept_head), *range(main_text_pages - (kept_tail + 1), main_text_pages)]
        assert sum(page_sizes[i] for i in wider) > max_bytes
    elif kept_head < init_head:
        wider = [*range(kept_head + 1), *range(main_text_pages - kept_tail, main_text_pages)]
        assert sum(page_sizes[i] for i in wider) > max_bytes


@settings(max_examples=30, deadline=None)
@given(
    total_pages=st.integers(min_value=1, max_value=12),
    max_main=st.integers(min_value=2, max_value=8),
    tail_pages=st.integers(min_value=1, max_value=4),
    ref_page=st.one_of(st.none(), st.integers(min_value=0, max_value=11)),
)
def test_cap_main_text_pages_is_idempotent_and_preserves_page_order(
    total_pages, max_main, tail_pages, ref_page
):
    """Idempotence + Invariants on real pypdf PDFs:

    Running cap_main_text_pages on an already-capped PDF is always a no-op
    returning (excerpt, None), and kept page indices are strictly increasing
    within [0, main_text_pages).
    """
    assume(tail_pages < max_main)
    if ref_page is not None:
        assume(ref_page < total_pages)

    pdf = _numbered_pdf(total_pages)
    config = {
        "pdf": {
            "max_main_text_pages": max_main,
            "main_text_tail_pages": tail_pages,
            "max_bytes": 10 * 1024 * 1024,
        }
    }

    with patch.object(pdf_preprocessor, "load_config", return_value=config), patch.object(
        pdf_preprocessor, "find_references_page", return_value=ref_page
    ):
        excerpt, description = pdf_preprocessor.cap_main_text_pages(pdf)

    main_text_pages = (ref_page + 1) if ref_page else total_pages
    if total_pages <= max_main or main_text_pages <= max_main:
        assert excerpt == pdf
        assert description is None
    else:
        pages = _page_numbers(excerpt)
        assert pages == sorted(set(pages))
        assert len(pages) == max_main
        assert pages[: max_main - tail_pages] == list(range(max_main - tail_pages))
        assert pages[-tail_pages:] == list(
            range(main_text_pages - tail_pages, main_text_pages)
        )
        assert description == (
            f"the first {max_main - tail_pages} and last {tail_pages} of its "
            f"{main_text_pages} main-text pages"
        )

        # Idempotence: capping the excerpt a second time does nothing
        with patch.object(pdf_preprocessor, "load_config", return_value=config), patch.object(
            pdf_preprocessor, "find_references_page", return_value=None
        ):
            second_excerpt, second_desc = pdf_preprocessor.cap_main_text_pages(excerpt)
        assert second_excerpt == excerpt
        assert second_desc is None


@settings(max_examples=25, deadline=None)
@given(
    total_pages=st.integers(min_value=1, max_value=8),
    max_pages=st.integers(min_value=1, max_value=8),
    main_text_only=st.booleans(),
    oversized=st.booleans(),
    ref_page=st.one_of(st.none(), st.integers(min_value=0, max_value=7)),
)
def test_truncate_pdf_idempotence_and_prefix_invariant(
    total_pages, max_pages, main_text_only, oversized, ref_page
):
    """Idempotence + Invariants on real pypdf PDFs:

    1. truncate_pdf always returns a contiguous prefix [0, 1, ..., k-1] of the
       original pages (with 1 <= k <= total_pages).
    2. Applying truncate_pdf a second time with the same settings returns the
       exact same page sequence (idempotent).
    """
    if ref_page is not None:
        assume(ref_page < total_pages)

    pdf = _numbered_pdf(total_pages)
    # Choose max_bytes either large enough to fit everything or smaller than the input
    max_bytes = (len(pdf) - 1) if (oversized and len(pdf) > 1) else (len(pdf) * 4)
    config = {"pdf": {"max_pages": max_pages, "max_bytes": max_bytes}}

    # Track whether the references page is still present after truncation
    def fake_find_ref(reader, cfg=None):
        if ref_page is None:
            return None
        kept_indices = [int(p.mediabox.width) - 100 for p in reader.pages]
        return kept_indices.index(ref_page) if ref_page in kept_indices else None

    with patch.object(pdf_preprocessor, "load_config", return_value=config), patch.object(
        pdf_preprocessor, "find_references_page", side_effect=fake_find_ref
    ):
        once = pdf_preprocessor.truncate_pdf(
            pdf, max_pages=max_pages, max_bytes=max_bytes, main_text_only=main_text_only
        )
        twice = pdf_preprocessor.truncate_pdf(
            once, max_pages=max_pages, max_bytes=max_bytes, main_text_only=main_text_only
        )

    once_pages = _page_numbers(once)
    twice_pages = _page_numbers(twice)

    # Prefix invariant: always a non-empty leading prefix of the document
    assert once_pages == list(range(len(once_pages)))
    assert 1 <= len(once_pages) <= total_pages
    # Idempotence: second truncation keeps the exact same pages
    assert twice_pages == once_pages


# ---------------------------------------------------------------------------
# 4. Text extraction behavioral & metamorphic properties (no mirrored oracle)
#    Patterns: "Different paths, same destination", "Some things never change",
#              "Hard to prove, easy to verify"
# ---------------------------------------------------------------------------

@given(
    num_pages=st.integers(min_value=1, max_value=8),
    ref_page=st.one_of(st.none(), st.integers(min_value=0, max_value=7)),
    max_pages_a=st.integers(min_value=1, max_value=10),
    max_pages_b=st.integers(min_value=1, max_value=10),
    stop_at_refs=st.booleans(),
)
def test_extract_pdf_text_small_document_ignores_caps_and_preserves_all_pages(
    num_pages, ref_page, max_pages_a, max_pages_b, stop_at_refs
):
    """Different paths, same destination + Some things never change:

    Below max_bytes (with no explicit max_pages override), extract_pdf_text
    preserves every page verbatim—including any References section—and is
    completely invariant to pdf.max_pages and pdf.stop_at_references.
    """
    if ref_page is not None:
        assume(ref_page < num_pages)

    pages = [
        f"PAGE_{i}\nReferences\nCITATION_{i}" if i == ref_page else f"PAGE_{i}\nBody {i}"
        for i in range(num_pages)
    ]
    small_payload = b"small"

    def run(max_pages, stop):
        cfg = {"pdf": {"max_pages": max_pages, "max_bytes": 1000, "stop_at_references": stop}}
        with patch.object(pdf_preprocessor, "load_config", return_value=cfg), patch.object(
            pdf_preprocessor, "PdfReader", return_value=_FakeReader(pages)
        ):
            return pdf_preprocessor.extract_pdf_text(small_payload)

    res_a = run(max_pages_a, stop_at_refs)
    res_b = run(max_pages_b, not stop_at_refs)

    assert res_a == res_b == "\n\n".join(pages)


@given(
    body_pages=st.integers(min_value=1, max_value=6),
    decoy_page=st.one_of(st.none(), st.integers(min_value=0, max_value=5)),
    has_references=st.booleans(),
    appendix_pages=st.integers(min_value=0, max_value=4),
    ref_heading=_REF_HEADING_TEXT,
    max_pages=st.integers(min_value=1, max_value=10),
    stop_at_references=st.booleans(),
)
def test_extract_pdf_text_oversized_respects_page_cap_and_cuts_before_final_references(
    body_pages,
    decoy_page,
    has_references,
    appendix_pages,
    ref_heading,
    max_pages,
    stop_at_references,
):
    """Hard to prove, easy to verify + Some things never change:

    Using distinct sentinel markers (without calling any production helper to
    compute expectations), verify on oversized PDFs that:
    - Body pages up to min(ref_page, max_pages) are preserved in order, even
      when an earlier page contains a decoy 'References' figure label.
    - When stop_at_references=True and the References page is within max_pages,
      text BEFORE the heading on that page is kept, while text AFTER the heading
      and all subsequent appendix pages are excluded.
    - When stop_at_references=False (or there is no References section), exactly
      the first min(total_pages, max_pages) pages are kept, and increasing
      max_pages never shrinks the extracted text.
    """
    if decoy_page is not None:
        assume(has_references and decoy_page < body_pages)

    pages = []
    for i in range(body_pages):
        if i == decoy_page:
            pages.append(f"BODY_MARKER_{i}\nReferences\nDECOY_AFTER_{i}")
        else:
            pages.append(f"BODY_MARKER_{i}")

    ref_page_idx = None
    if has_references:
        ref_page_idx = len(pages)
        pages.append(f"PRE_REF_SENTINEL\n{ref_heading}\nPOST_REF_SENTINEL")
        for j in range(appendix_pages):
            pages.append(f"APPENDIX_MARKER_{j}")

    oversized_payload = b"x" * 200
    cfg = {
        "pdf": {
            "max_pages": max_pages,
            "max_bytes": 50,
            "stop_at_references": stop_at_references,
        }
    }
    with patch.object(pdf_preprocessor, "load_config", return_value=cfg), patch.object(
        pdf_preprocessor, "PdfReader", return_value=_FakeReader(pages)
    ):
        extracted = pdf_preprocessor.extract_pdf_text(oversized_payload)

    # All body pages within the page cap appear in order, including text after any decoy label
    kept_body = min(body_pages, max_pages)
    positions = [extracted.index(f"BODY_MARKER_{i}") for i in range(kept_body)]
    assert positions == sorted(positions)
    for i in range(kept_body, body_pages):
        assert f"BODY_MARKER_{i}" not in extracted

    if has_references and stop_at_references:
        if decoy_page is not None and decoy_page < kept_body:
            # Earlier decoy heading must NOT have cut off the rest of the paper
            assert f"DECOY_AFTER_{decoy_page}" in extracted
        if ref_page_idx < max_pages:
            assert "PRE_REF_SENTINEL" in extracted
            assert "POST_REF_SENTINEL" not in extracted
            for j in range(appendix_pages):
                assert f"APPENDIX_MARKER_{j}" not in extracted
        else:
            assert "PRE_REF_SENTINEL" not in extracted
            assert "POST_REF_SENTINEL" not in extracted
    elif not stop_at_references:
        # Without stop_at_references, monotonicity in max_pages holds cleanly
        wider_cfg = {**cfg, "pdf": {**cfg["pdf"], "max_pages": max_pages + 2}}
        with patch.object(pdf_preprocessor, "load_config", return_value=wider_cfg), patch.object(
            pdf_preprocessor, "PdfReader", return_value=_FakeReader(pages)
        ):
            wider = pdf_preprocessor.extract_pdf_text(oversized_payload)
        assert wider.startswith(extracted)


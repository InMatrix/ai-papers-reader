"""Property-based tests for llm_client.py.

Structured around Scott Wlaschin's property-based testing patterns—using only
algebraic laws, domain invariants, and round-trip checks (no mirrored pricing
oracle that duplicates production logic):
- Different paths, same destination (case-insensitivity & commutativity of usage)
- The more things change, the more they stay the same (idempotence of resolution)
- Some things never change (domain, monotonicity, linearity, attribution, and
  5x Haiku long-prompt tier cliff invariants)
- Solve a smaller problem first (additivity of usage batches & content blocks)
- There and back again / Hard to prove, easy to verify (parsing formatted usage
  summaries back against recorded totals)
"""

import math
import random
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, strategies as st

import llm_client


# ---------------------------------------------------------------------------
# Reusable strategies
# ---------------------------------------------------------------------------

VALID_PROVIDERS = st.sampled_from(list(llm_client.DEFAULT_MODELS.keys()))
PRICED_CLAUDE_MODELS = st.sampled_from(list(llm_client.CLAUDE_PRICES.keys()))
UNPRICED_CLAUDE_MODELS = st.from_regex(r"claude-future-[a-z0-9]{1,8}", fullmatch=True).filter(
    lambda m: m not in llm_client.CLAUDE_PRICES
)
ANY_CLAUDE_MODEL = st.one_of(PRICED_CLAUDE_MODELS, UNPRICED_CLAUDE_MODELS)

NON_EMPTY_MODEL_NAME = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_.", min_size=1, max_size=30
)

# Bias token counts to explore boundary values around the 100K Haiku cliff as
# well as general ranges.
TOKEN_COUNT = st.one_of(
    st.sampled_from([0, 1, 99_999, 100_000, 100_001, 200_000]),
    st.integers(min_value=0, max_value=500_000),
)


@st.composite
def _claude_call_spec(draw):
    """Generate (requested_model, served_model, input_tokens, output_tokens)."""
    requested = draw(ANY_CLAUDE_MODEL)
    # Sometimes the API serves the reply from a different (fallback) model
    served = draw(st.one_of(st.just(requested), ANY_CLAUDE_MODEL))
    input_tokens = draw(TOKEN_COUNT)
    output_tokens = draw(TOKEN_COUNT)
    return requested, served, input_tokens, output_tokens


def _make_message(served_model, input_tokens, output_tokens, blocks=None, stop_reason="end_turn"):
    if blocks is None:
        blocks = [SimpleNamespace(type="text", text="ok")]
    return SimpleNamespace(
        content=blocks,
        stop_reason=stop_reason,
        stop_details=None,
        usage=SimpleNamespace(
            iterations=None, input_tokens=input_tokens, output_tokens=output_tokens
        ),
        model=served_model,
    )


def _record_calls(calls):
    with patch.object(llm_client, "_claude_usage", {}):
        for requested, served, inp, out in calls:
            llm_client._record_claude_usage(
                _make_message(served, inp, out), requested
            )
        return {k: dict(v) for k, v in llm_client._claude_usage.items()}


def _single_call_cost(model, input_tokens, output_tokens):
    totals = _record_calls([(model, model, input_tokens, output_tokens)])
    return totals[model]["cost"]


# ---------------------------------------------------------------------------
# 1. Provider & model resolution
#    Patterns: "Different paths, same destination", "Idempotence", "Invariants"
# ---------------------------------------------------------------------------

@given(
    provider=st.one_of(st.none(), VALID_PROVIDERS),
    cfg_provider=st.one_of(st.none(), VALID_PROVIDERS),
    case_fn=st.sampled_from([str.lower, str.upper, str.title]),
)
def test_resolve_provider_case_invariant_and_idempotent(provider, cfg_provider, case_fn):
    """Different paths, same destination + Idempotence + Invariant:

    Provider resolution is case-insensitive, idempotent, handles None config
    values cleanly, and always returns a canonical supported provider.
    """
    config = {"provider": case_fn(cfg_provider) if cfg_provider else None}
    arg = case_fn(provider) if provider else None

    resolved = llm_client.resolve_provider(arg, config=config)

    assert resolved in llm_client.DEFAULT_MODELS
    assert resolved == llm_client.resolve_provider(provider, config={"provider": cfg_provider})
    assert llm_client.resolve_provider(resolved, config=config) == resolved


_INVALID_PROVIDER = st.one_of(
    st.text(min_size=0, max_size=30).filter(
        lambda s: s.lower() not in llm_client.DEFAULT_MODELS
    ),
    st.sampled_from([False, True, 0, 1, -1, [], {}]),
)


@given(bad_provider=_INVALID_PROVIDER)
def test_resolve_provider_rejects_invalid_and_falsy_providers(bad_provider):
    """Invariant: Every non-None invalid provider (including '', False, 0, [])
    raises ValueError whether passed directly or via config.yaml—never silently
    defaulting to gemini.
    """
    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        llm_client.resolve_provider(bad_provider, config={})
    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        llm_client.resolve_provider(None, config={"provider": bad_provider})


@given(
    provider=VALID_PROVIDERS,
    explicit_model=st.one_of(st.none(), NON_EMPTY_MODEL_NAME),
    cfg_provider=st.one_of(st.none(), VALID_PROVIDERS, st.sampled_from(["", False])),
    cfg_model=st.one_of(st.none(), NON_EMPTY_MODEL_NAME),
)
def test_resolve_model_precedence_and_idempotence(
    provider, explicit_model, cfg_provider, cfg_model
):
    """Invariants + Idempotence:

    1. Explicit model always wins regardless of config.
    2. Without explicit model, config['model'] is used iff config['provider']
       matches or is absent/None; mismatched or falsy invalid config['provider']
       falls back to DEFAULT_MODELS[provider].
    3. Resolving again with the resolved model is idempotent.
    """
    config = {}
    if cfg_provider is not None:
        config["provider"] = cfg_provider
    if cfg_model is not None:
        config["model"] = cfg_model

    resolved = llm_client.resolve_model(provider, model=explicit_model, config=config)

    assert isinstance(resolved, str) and len(resolved) > 0
    if explicit_model:
        assert resolved == explicit_model
    elif cfg_model and (cfg_provider is None or cfg_provider == provider):
        assert resolved == cfg_model
    else:
        assert resolved == llm_client.DEFAULT_MODELS[provider]

    # Idempotence
    assert llm_client.resolve_model(provider, model=resolved, config=config) == resolved


# ---------------------------------------------------------------------------
# 2. Claude usage tracking & cost estimation
#    Patterns: "Different paths, same destination" (Commutativity),
#              "Solve a smaller problem first" (Additivity),
#              "Some things never change" (Monotonicity, Linearity, Attribution),
#              "There and back again" (Summary formatting round-trip)
# ---------------------------------------------------------------------------

@given(
    calls=st.lists(_claude_call_spec(), min_size=1, max_size=25),
    shuffle_seed=st.integers(min_value=0, max_value=10_000),
)
def test_claude_usage_is_commutative_and_conserves_totals(calls, shuffle_seed):
    """Different paths, same destination + Some things never change:

    Recording a sequence of Claude calls in any permutation produces identical
    per-model request counts, token totals, and estimated costs, and total
    requests and tokens are conserved across all models.
    """
    permuted = list(calls)
    random.Random(shuffle_seed).shuffle(permuted)

    original_totals = _record_calls(calls)
    permuted_totals = _record_calls(permuted)

    assert set(original_totals.keys()) == set(permuted_totals.keys())
    for model in original_totals:
        for field in ("requests", "input_tokens", "output_tokens"):
            assert original_totals[model][field] == permuted_totals[model][field]
        assert math.isclose(
            original_totals[model]["cost"],
            permuted_totals[model]["cost"],
            rel_tol=1e-12,
            abs_tol=1e-12,
        )
        assert original_totals[model]["cost"] >= 0.0

    # Conservation invariants across all models
    assert sum(e["requests"] for e in original_totals.values()) == len(calls)
    assert sum(e["input_tokens"] for e in original_totals.values()) == sum(c[2] for c in calls)
    assert sum(e["output_tokens"] for e in original_totals.values()) == sum(c[3] for c in calls)


@given(
    batch_a=st.lists(_claude_call_spec(), min_size=0, max_size=12),
    batch_b=st.lists(_claude_call_spec(), min_size=0, max_size=12),
)
def test_claude_usage_additivity_structural_induction(batch_a, batch_b):
    """Solve a smaller problem first (structural induction / additivity):

    Totals for batch_a + batch_b equal the componentwise sum of recording
    batch_a and batch_b independently.
    """
    a = _record_calls(batch_a)
    b = _record_calls(batch_b)
    ab = _record_calls(batch_a + batch_b)

    all_models = set(a) | set(b)
    assert set(ab) == all_models
    for model in all_models:
        ea = a.get(model, {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0})
        eb = b.get(model, {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0})
        assert ab[model]["requests"] == ea["requests"] + eb["requests"]
        assert ab[model]["input_tokens"] == ea["input_tokens"] + eb["input_tokens"]
        assert ab[model]["output_tokens"] == ea["output_tokens"] + eb["output_tokens"]
        assert math.isclose(ab[model]["cost"], ea["cost"] + eb["cost"], rel_tol=1e-12, abs_tol=1e-12)


@given(
    model=PRICED_CLAUDE_MODELS,
    inp=st.integers(min_value=0, max_value=20_000),
    out=st.integers(min_value=0, max_value=20_000),
    delta=st.integers(min_value=1, max_value=10_000),
    scale=st.integers(min_value=1, max_value=5),
)
def test_claude_usage_monotonicity_and_homogeneity_within_rate_tier(
    model, inp, out, delta, scale
):
    """Some things never change (monotonicity & positive homogeneity):

    Within a single rate tier (<= 100K input tokens), adding tokens strictly
    increases cost, scaling (input, output) by k scales cost by k, and zero
    tokens always cost $0.
    """
    assert _single_call_cost(model, 0, 0) == 0.0

    base = _single_call_cost(model, inp, out)
    more_in = _single_call_cost(model, inp + delta, out)
    more_out = _single_call_cost(model, inp, out + delta)
    scaled = _single_call_cost(model, inp * scale, out * scale)

    assert more_in > base
    assert more_out > base
    assert math.isclose(scaled, base * scale, rel_tol=1e-12, abs_tol=1e-12)


@given(
    requested=ANY_CLAUDE_MODEL,
    served=ANY_CLAUDE_MODEL,
    inp=st.integers(min_value=1, max_value=50_000),
    out=st.integers(min_value=1, max_value=50_000),
)
def test_claude_usage_model_attribution_and_unpriced_zero_cost(
    requested, served, inp, out
):
    """Some things never change (model attribution invariant):

    - A priced serving model (e.g., a fallback) always receives the billing entry.
    - An unpriced serving model falls back to the requested model name.
    - Unpriced models record exact tokens/requests with $0.00 estimated cost,
      while priced models with positive tokens always have strictly positive cost.
    """
    totals = _record_calls([(requested, served, inp, out)])
    assert len(totals) == 1
    billed_model, entry = next(iter(totals.items()))

    if served in llm_client.CLAUDE_PRICES:
        assert billed_model == served
        assert entry["cost"] > 0.0
    else:
        assert billed_model == requested
        if requested in llm_client.CLAUDE_PRICES:
            assert entry["cost"] > 0.0
        else:
            assert entry["cost"] == 0.0


@given(
    output_tokens=st.integers(min_value=0, max_value=50_000),
    extra_input=st.integers(min_value=1, max_value=100_000),
)
def test_haiku_long_prompt_rate_card_boundary(output_tokens, extra_input):
    """Some things never change (5x rate-card cliff at 100K input tokens):

    Without re-implementing the pricing formula, verify the structural rate-card
    laws for claude-haiku-5-5:
    - Up to 100,000 input tokens, cost is linear: cost(100K, 0) == 2 * cost(50K, 0).
    - Crossing 100,000 -> 100,001 jumps total cost by strictly more than 5x
      for any output token count (both input and output rates are 5x higher).
    - At 200,000 input and 2 * output tokens, cost is exactly 10x the cost at
      100,000 input and output tokens (2x tokens * 5x rate tier).
    """
    haiku = "claude-haiku-5-5"
    assert math.isclose(
        _single_call_cost(haiku, 100_000, 0),
        2.0 * _single_call_cost(haiku, 50_000, 0),
        rel_tol=1e-12,
    )

    at_limit = _single_call_cost(haiku, 100_000, output_tokens)
    just_above = _single_call_cost(haiku, 100_001, output_tokens)
    further_above = _single_call_cost(haiku, 100_000 + extra_input, output_tokens)
    doubled_above = _single_call_cost(haiku, 200_000, 2 * output_tokens)

    assert just_above > 5.0 * at_limit
    assert further_above >= just_above
    assert math.isclose(doubled_above, 10.0 * at_limit, rel_tol=1e-12)


@given(calls=st.lists(_claude_call_spec(), min_size=1, max_size=20))
def test_claude_usage_summary_round_trips_recorded_usage(calls):
    """There and back again + Hard to prove, easy to verify:

    Every formatted summary line parses back cleanly to the exact model,
    singular/plural request label, comma-formatted token counts, and 4-decimal
    cost (or unpriced notice) recorded in _claude_usage.
    """
    line_re = re.compile(
        r"^(?P<model>[^:]+): (?P<reqs>\d+) (?P<label>requests?), "
        r"(?P<inp>[\d,]+) input and (?P<out>[\d,]+) output tokens, "
        r"(?:estimated cost \$(?P<cost>\d+\.\d{4})|(?P<unpriced>no list price recorded for this model))$"
    )

    with patch.object(llm_client, "_claude_usage", {}):
        for requested, served, inp, out in calls:
            llm_client._record_claude_usage(
                _make_message(served, inp, out), requested
            )
        recorded = {k: dict(v) for k, v in llm_client._claude_usage.items()}
        lines = llm_client.claude_usage_summary()

    assert len(lines) == len(recorded)
    seen_models = set()
    for line in lines:
        match = line_re.match(line)
        assert match is not None, f"Summary line did not match expected format: {line!r}"
        model = match.group("model")
        seen_models.add(model)
        entry = recorded[model]

        reqs = int(match.group("reqs"))
        assert reqs == entry["requests"]
        assert match.group("label") == ("request" if reqs == 1 else "requests")
        assert int(match.group("inp").replace(",", "")) == entry["input_tokens"]
        assert int(match.group("out").replace(",", "")) == entry["output_tokens"]

        if model in llm_client.CLAUDE_PRICES:
            assert match.group("cost") == f"{entry['cost']:.4f}"
            assert match.group("unpriced") is None
        else:
            assert match.group("cost") is None
            assert match.group("unpriced") is not None

    assert seen_models == set(recorded.keys())


# ---------------------------------------------------------------------------
# 3. Claude text block assembly & stop_reason enforcement
#    Patterns: "Some things never change", "Solve a smaller problem first"
# ---------------------------------------------------------------------------

@given(
    blocks=st.lists(
        st.one_of(
            st.tuples(st.just("text"), st.text(max_size=40)),
            st.tuples(st.sampled_from(["thinking", "redacted_thinking", "tool_use"]), st.text(max_size=40)),
        ),
        min_size=0,
        max_size=15,
    )
)
def test_generate_claude_text_concatenates_only_text_blocks_in_order(blocks):
    """Invariant + Structural induction:

    Non-text blocks (thinking, redacted_thinking, etc.) never leak into the
    output; text blocks are concatenated in exact order.
    """
    content = [
        SimpleNamespace(type=kind, text=val) if kind == "text" else SimpleNamespace(type=kind, thinking=val)
        for kind, val in blocks
    ]
    message = _make_message("claude-haiku-5-5", 100, 50, blocks=content, stop_reason="end_turn")
    client = MagicMock()
    client.beta.messages.stream.return_value.__enter__.return_value.get_final_message.return_value = message

    with patch.object(llm_client, "_claude_usage", {}):
        result = llm_client.generate_text(
            client, "prompt", provider="claude", model="claude-haiku-5-5"
        )

    expected = "".join(val for kind, val in blocks if kind == "text")
    assert result == expected


@given(
    stop_reason=st.sampled_from(
        ["refusal", "max_tokens", "model_context_window_exceeded", "stop_sequence", "pause_turn"]
    ),
    input_tokens=st.integers(min_value=1, max_value=10_000),
    output_tokens=st.integers(min_value=0, max_value=5_000),
)
def test_generate_claude_text_records_usage_even_on_non_end_turn_errors(
    stop_reason, input_tokens, output_tokens
):
    """Invariant: Incomplete or refused Claude replies ALWAYS raise RuntimeError
    AND still record their token usage so spend tracking stays accurate.
    """
    message = _make_message(
        "claude-haiku-5-5", input_tokens, output_tokens, stop_reason=stop_reason
    )
    client = MagicMock()
    client.beta.messages.stream.return_value.__enter__.return_value.get_final_message.return_value = message

    with patch.object(llm_client, "_claude_usage", {}):
        with pytest.raises(RuntimeError):
            llm_client.generate_text(
                client, "prompt", provider="claude", model="claude-haiku-5-5"
            )
        recorded = llm_client._claude_usage["claude-haiku-5-5"]
        assert recorded["requests"] == 1
        assert recorded["input_tokens"] == input_tokens
        assert recorded["output_tokens"] == output_tokens

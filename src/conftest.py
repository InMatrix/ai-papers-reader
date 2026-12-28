"""Shared pytest configuration and Hypothesis profiles."""

from hypothesis import HealthCheck, settings

# Default profile: thorough and fast enough for everyday local runs.
settings.register_profile(
    "default",
    max_examples=100,
    suppress_health_check=[HealthCheck.too_slow],
)

# CI profile: deeper exploration with deterministic replay details printed on failure.
settings.register_profile(
    "ci",
    max_examples=200,
    derandomize=True,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)

# Fast profile: quick smoke check while iterating.
settings.register_profile(
    "fast",
    max_examples=25,
    suppress_health_check=[HealthCheck.too_slow],
)

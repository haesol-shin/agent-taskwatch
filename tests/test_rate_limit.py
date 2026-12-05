import pytest

from taskwatch.rate_limit import print_rate_limit


@pytest.mark.parametrize(
    "hints",
    ["Retry-After: 90; retry-after-ms=5000", "retry-after-ms=5000; Retry-After: 90"],
)
def test_print_uses_the_earliest_hint_from_the_final_diagnostic_only(hints):
    stderr = f"HTTP 429 Retry-After: 1\nfinal error: HTTP 429 {hints}"
    assert print_rate_limit(stderr, now=1000).retry_at == 1005


def test_print_ignores_an_earlier_429_when_the_final_diagnostic_is_not_a_429():
    stderr = "HTTP 429 Retry-After: 1; final error: unsupported API"
    assert print_rate_limit(stderr, now=1000) is None

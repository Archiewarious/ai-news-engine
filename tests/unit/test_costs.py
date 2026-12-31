from decimal import Decimal

import pytest

from app.llm.costs import cost_usd


def test_cost_sonnet_batch_halves():
    u = {"input_tokens": 1_000_000, "output_tokens": 100_000}
    assert cost_usd("claude-sonnet-5-5", u, batch=False) == Decimal("3.00")
    assert cost_usd("claude-sonnet-5-5", u, batch=True) == Decimal("1.50")


def test_cost_counts_cache():
    u = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 1_000_000,
         "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
    assert cost_usd("claude-sonnet-5-5", u, batch=False) == Decimal("4.20")   # 0.20 + 2×2.00


def test_cost_cache_5m_and_none_fields():
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": None,
         "cache_creation": {"ephemeral_5m_input_tokens": 1_000_000, "ephemeral_1h_input_tokens": 0}}
    assert cost_usd("claude-haiku-5-5", u, batch=False) == Decimal("3.625")   # >100k: 0.50 + 2.50 + 1.25×0.50


def test_cost_haiku_long_context_tier():
    u = {"input_tokens": 40_000, "output_tokens": 100_000, "cache_read_input_tokens": 60_000}
    assert cost_usd("claude-haiku-5-5", u, batch=False) == Decimal("0.0546")    # ровно 100k — обычный тариф
    u = {"input_tokens": 200_000, "output_tokens": 100_000, "cache_read_input_tokens": 100_000,
         "cache_creation": {"ephemeral_5m_input_tokens": 100_000}}
    assert cost_usd("claude-haiku-5-5", u, batch=False) == Decimal("0.4175")    # 0.10 + 0.25 + 0.005 + 0.0625


def test_cost_unknown_model_fails():
    with pytest.raises(KeyError):
        cost_usd("claude-unknown-1-0", {"input_tokens": 1, "output_tokens": 1}, batch=False)


def test_opus_price():
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000}
    assert cost_usd("claude-opus-5-5", u, batch=False) == Decimal("24.20")    # 4 + 20 + 0.20
    assert cost_usd("claude-opus-5-6", u, batch=False) == Decimal("24.20")    # те же цены, что у Opus 5.5


def test_cost_web_search_not_halved_in_batch():
    u = {"input_tokens": 1_000_000, "output_tokens": 0, "server_tool_use": {"web_search_requests": 3,
                                                                            "web_fetch_requests": 2}}
    assert cost_usd("claude-sonnet-5-5", u, batch=False) == Decimal("2.03")
    assert cost_usd("claude-sonnet-5-5", u, batch=True) == Decimal("1.03")

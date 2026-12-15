"""Reading the whole prompt's size off each provider's usage report."""

from __future__ import annotations

from family_assistant.llm.messages import full_prompt_tokens


def test_anthropic_cache_buckets_are_added_to_the_uncached_remainder() -> None:
    for provider in ("anthropic", "claude_agent_sdk"):
        assert (
            full_prompt_tokens({
                "provider": provider,
                "prompt_tokens": 1_000,
                "cached_prompt_tokens": 90_000,
                "cache_write_tokens": 9_000,
            })
            == 100_000
        )


def test_other_providers_already_count_the_cache_in_the_prompt() -> None:
    assert (
        full_prompt_tokens({
            "provider": "google",
            "prompt_tokens": 100_000,
            "cached_prompt_tokens": 90_000,
        })
        == 100_000
    )


def test_a_call_that_reported_no_usage_has_no_size() -> None:
    assert full_prompt_tokens({"provider": "google"}) is None

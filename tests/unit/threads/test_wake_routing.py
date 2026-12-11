"""Naming the thread a keyed wake shares."""

from family_assistant.threads.wake_routing import keyed_wake_conversation_id


def test_the_same_key_names_one_thread_per_owner() -> None:
    assert keyed_wake_conversation_id("alice", "k") == keyed_wake_conversation_id(
        "alice", "k"
    )
    assert keyed_wake_conversation_id("alice", "k") != keyed_wake_conversation_id(
        "bob", "k"
    )

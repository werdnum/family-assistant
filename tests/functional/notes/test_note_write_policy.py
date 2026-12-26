"""Tests for repository-level note write confinement (NoteWritePolicy).

Phase 1 of docs/design/profile-confined-note-writes-and-automation-approvals.md:
visibility confinement is enforced in the repository so every write path is
covered, not just the add_or_update_note tool.
"""

from collections.abc import Awaitable, Callable
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Select, delete
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.memory.invariants import MEMORY_LABEL
from family_assistant.security.note_provenance import NoteProvenanceStamp
from family_assistant.storage.database import (
    Database,
    DatabaseTransaction,
    ExecuteResult,
)
from family_assistant.storage.notes import notes_table
from family_assistant.storage.repositories.notes import (
    NoteModel,
    NoteReadPolicy,
    NotesRepository,
    NoteWritePolicy,
    NoteWritePolicyError,
)
from family_assistant.tools.confirmation import (
    render_add_or_update_note_confirmation,
)
from family_assistant.tools.notes import add_or_update_note_tool
from family_assistant.tools.types import ToolExecutionContext


async def cleanup_notes(engine: AsyncEngine) -> None:
    db = Database(engine=engine)
    await db.execute(delete(notes_table))


def _confined_policy() -> NoteWritePolicy:
    return NoteWritePolicy(
        visibility_grants={"ops_diagnostics"},
        default_labels=["ops_diagnostics"],
        required_labels=["ops_diagnostics"],
        allowed_labels=["ops_diagnostics"],
    )


def _deny_only_policy() -> NoteWritePolicy:
    """What an unconfined profile without memory read gets: a denial, no lists."""
    return NoteWritePolicy(
        visibility_grants=None,
        default_labels=None,
        required_labels=None,
        allowed_labels=None,
        denied_labels=frozenset({MEMORY_LABEL}),
    )


_POLICY_AND_FORBIDDEN_LABEL = pytest.mark.parametrize(
    ("write_policy", "forbidden_label"),
    [
        pytest.param(_confined_policy(), "family", id="confined"),
        pytest.param(_deny_only_policy(), MEMORY_LABEL, id="deny-only"),
    ],
)
_POLICY_AND_ALLOWED_LABEL = pytest.mark.parametrize(
    ("write_policy", "allowed_label"),
    [
        pytest.param(_confined_policy(), "ops_diagnostics", id="confined"),
        pytest.param(_deny_only_policy(), "family", id="deny-only"),
    ],
)


def _make_tool_context(
    db_context: Database,
    *,
    visibility_grants: set[str] | None = None,
    default_labels: list[str] | None = None,
    required_labels: list[str] | None = None,
    allowed_labels: list[str] | None = None,
    memory_read: bool = False,
) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="test",
        user_name="tester",
        turn_id=None,
        db_context=db_context,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        visibility_grants=visibility_grants,
        default_note_visibility_labels=default_labels,
        required_note_visibility_labels=required_labels,
        allowed_note_visibility_labels=allowed_labels,
        memory_read=memory_read,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )


# ---------------------------------------------------------------------------
# resolve_labels (pure value-object logic)
# ---------------------------------------------------------------------------


def test_resolve_labels_required_added_when_omitted() -> None:
    policy = _confined_policy()
    assert policy.resolve_labels(
        is_new_note=True, requested_labels=None, existing_labels=[]
    ) == ["ops_diagnostics"]


def test_resolve_labels_required_added_when_empty_list_requested() -> None:
    policy = _confined_policy()
    # Explicit [] cannot escape the required floor.
    assert policy.resolve_labels(
        is_new_note=True, requested_labels=[], existing_labels=[]
    ) == ["ops_diagnostics"]


def test_resolve_labels_ceiling_rejects_unexpected_label() -> None:
    policy = _confined_policy()
    with pytest.raises(NoteWritePolicyError):
        policy.resolve_labels(
            is_new_note=True, requested_labels=["family"], existing_labels=[]
        )


def test_resolve_labels_unconstrained_preserves_empty() -> None:
    # UNCONSTRAINED reproduces pre-confinement behavior: [] stays [].
    assert (
        NoteWritePolicy.UNCONSTRAINED.resolve_labels(
            is_new_note=True, requested_labels=[], existing_labels=[]
        )
        == []
    )


def test_resolve_labels_preserves_existing_on_update_when_omitted() -> None:
    policy = _confined_policy()
    assert policy.resolve_labels(
        is_new_note=False,
        requested_labels=None,
        existing_labels=["ops_diagnostics"],
    ) == ["ops_diagnostics"]


def test_resolve_labels_refuses_update_of_unrestricted_note() -> None:
    # A confined writer may not relabel an existing unrestricted note into its
    # quarantine space on a title collision (required floor missing).
    policy = _confined_policy()
    with pytest.raises(NoteWritePolicyError):
        policy.resolve_labels(
            is_new_note=False, requested_labels=None, existing_labels=[]
        )


def test_resolve_labels_refuses_update_of_note_over_ceiling() -> None:
    # An existing note carrying labels beyond the ceiling is off-limits even if
    # the floor label is present.
    policy = _confined_policy()
    with pytest.raises(NoteWritePolicyError):
        policy.resolve_labels(
            is_new_note=False,
            requested_labels=None,
            existing_labels=["ops_diagnostics", "family"],
        )


# ---------------------------------------------------------------------------
# Repository enforcement (covers bypass paths that skip the tool layer)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repository_applies_required_labels(db_engine: AsyncEngine) -> None:
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Diag Report",
        content="findings",
        write_policy=_confined_policy(),
        provenance=NoteProvenanceStamp.internal(),
    )
    note = await db.notes.get_by_title(
        "Diag Report", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.visibility_labels == ["ops_diagnostics"]


@pytest.mark.asyncio
async def test_repository_required_labels_win_over_empty_request(
    db_engine: AsyncEngine,
) -> None:
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Diag Report",
        content="findings",
        visibility_labels=[],
        write_policy=_confined_policy(),
        provenance=NoteProvenanceStamp.internal(),
    )
    note = await db.notes.get_by_title(
        "Diag Report", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.visibility_labels == ["ops_diagnostics"]


@pytest.mark.asyncio
async def test_repository_ceiling_rejects_write(db_engine: AsyncEngine) -> None:
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    with pytest.raises(NoteWritePolicyError):
        await db.notes.add_or_update(
            title="Diag Report",
            content="findings",
            visibility_labels=["family"],
            write_policy=_confined_policy(),
            provenance=NoteProvenanceStamp.internal(),
        )
    # Nothing persisted.
    assert (
        await db.notes.get_by_title(
            "Diag Report", read_policy=NoteReadPolicy.UNRESTRICTED
        )
        is None
    )


@pytest.mark.asyncio
async def test_repository_see_before_overwrite_enforced(
    db_engine: AsyncEngine,
) -> None:
    """A confined caller cannot overwrite a note it cannot see, even via the repo."""
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Family Note",
        content="private family content",
        visibility_labels=["family"],
        write_policy=NoteWritePolicy.UNCONSTRAINED,
        provenance=NoteProvenanceStamp.internal(),
    )
    db = Database(engine=db_engine)
    with pytest.raises(NoteWritePolicyError):
        await db.notes.add_or_update(
            title="Family Note",
            content="overwritten by ops",
            write_policy=_confined_policy(),
            provenance=NoteProvenanceStamp.internal(),
        )
    db = Database(engine=db_engine)
    note = await db.notes.get_by_title(
        "Family Note", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == "private family content"


@pytest.mark.asyncio
async def test_repository_refuses_relabeling_unrestricted_note(
    db_engine: AsyncEngine,
) -> None:
    """A confined writer colliding with an unrestricted note must not hijack it.

    The unrestricted note passes see-before-overwrite (empty labels are visible
    to everyone), but appending the required label would silently move the user's
    note into the quarantine space, so the write is refused instead.
    """
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Shopping List",
        content="user content",
        visibility_labels=[],
        write_policy=NoteWritePolicy.UNCONSTRAINED,
        provenance=NoteProvenanceStamp.internal(),
    )
    db = Database(engine=db_engine)
    with pytest.raises(NoteWritePolicyError):
        await db.notes.add_or_update(
            title="Shopping List",
            content="ops findings",
            write_policy=_confined_policy(),
            provenance=NoteProvenanceStamp.internal(),
        )
    db = Database(engine=db_engine)
    note = await db.notes.get_by_title(
        "Shopping List", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == "user content"
    assert note.visibility_labels == []


@pytest.mark.asyncio
async def test_repository_rename_applies_policy(db_engine: AsyncEngine) -> None:
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Old Title",
        content="content",
        visibility_labels=["ops_diagnostics"],
        write_policy=NoteWritePolicy.UNCONSTRAINED,
        provenance=NoteProvenanceStamp.internal(),
    )
    db = Database(engine=db_engine)
    with pytest.raises(NoteWritePolicyError):
        await db.notes.rename_and_update(
            "Old Title",
            "New Title",
            "content",
            True,
            visibility_labels=["family"],
            write_policy=_confined_policy(),
            provenance=NoteProvenanceStamp.internal(),
        )


# ---------------------------------------------------------------------------
# Tool layer end-to-end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_confines_new_note(db_engine: AsyncEngine) -> None:
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    ctx = _make_tool_context(
        db,
        visibility_grants={"ops_diagnostics"},
        default_labels=["ops_diagnostics"],
        required_labels=["ops_diagnostics"],
        allowed_labels=["ops_diagnostics"],
    )
    result = await add_or_update_note_tool(
        exec_context=ctx,
        title="Auto Diag",
        content="body",
        visibility_labels=[],
    )
    assert "successfully" in result.lower()
    db = Database(engine=db_engine)
    note = await db.notes.get_by_title(
        "Auto Diag", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.visibility_labels == ["ops_diagnostics"]


@pytest.mark.asyncio
async def test_tool_ceiling_violation_returns_error(db_engine: AsyncEngine) -> None:
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    ctx = _make_tool_context(
        db,
        visibility_grants={"ops_diagnostics"},
        required_labels=["ops_diagnostics"],
        allowed_labels=["ops_diagnostics"],
    )
    result = await add_or_update_note_tool(
        exec_context=ctx,
        title="Bad Labels",
        content="body",
        visibility_labels=["family"],
    )
    assert result.lower().startswith("error")
    db = Database(engine=db_engine)
    assert (
        await db.notes.get_by_title(
            "Bad Labels", read_policy=NoteReadPolicy.UNRESTRICTED
        )
        is None
    )


def test_context_note_write_policy_reflects_fields() -> None:
    """The exec-context helper carries the profile's confinement fields.

    This is the single derivation used by every context-construction site, so
    the threading is exercised through it. Each field gets a distinct value so
    a swapped mapping between context and policy fields is caught.
    """
    ctx = _make_tool_context(
        db_context=None,  # type: ignore[arg-type]  # helper only reads label fields
        visibility_grants={"grant_label"},
        default_labels=["default_label"],
        required_labels=["required_label"],
        allowed_labels=["allowed_label", "default_label", "required_label"],
    )
    policy = ctx.note_write_policy()
    assert policy.visibility_grants == {"grant_label"}
    assert policy.default_labels == ["default_label"]
    assert policy.required_labels == ["required_label"]
    assert policy.allowed_labels == [
        "allowed_label",
        "default_label",
        "required_label",
    ]


@pytest.mark.parametrize(
    ("memory_read", "expected_denied"),
    [
        (False, frozenset({MEMORY_LABEL})),
        (True, frozenset()),
    ],
)
def test_context_note_write_policy_denies_memory_label_without_memory_read(
    memory_read: bool, expected_denied: frozenset[str]
) -> None:
    """A profile that cannot read memory notes may not write the memory label."""
    ctx = _make_tool_context(
        db_context=None,  # type: ignore[arg-type]  # helper only reads label fields
        memory_read=memory_read,
    )
    assert ctx.note_write_policy().denied_labels == expected_denied


@pytest.mark.asyncio
async def test_confirmation_prompt_reports_hidden_note_rejection(
    db_engine: AsyncEngine,
) -> None:
    """The confirmation renderer mirrors see-before-overwrite: a confirm-gated
    write targeting a note the profile cannot see shows the rejection up front
    instead of effective labels the write will never reach."""
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Family Note",
        content="private",
        visibility_labels=["family"],
        write_policy=NoteWritePolicy.UNCONSTRAINED,
        provenance=NoteProvenanceStamp.internal(),
    )
    db = Database(engine=db_engine)
    ctx = _make_tool_context(
        db,
        visibility_grants={"ops_diagnostics"},
        default_labels=["ops_diagnostics"],
        required_labels=["ops_diagnostics"],
        allowed_labels=["ops_diagnostics"],
    )
    prompt = await render_add_or_update_note_confirmation(
        {"title": "Family Note", "content": "overwrite attempt"}, ctx
    )
    assert "REJECTED by profile policy" in prompt
    assert "insufficient visibility permissions" in prompt


async def _preflight_sees_nothing(
    _self: NotesRepository, _title: str, *, read_policy: NoteReadPolicy
) -> NoteModel | None:
    """A ``get_by_title`` that finds nothing, as a preflight losing a race would."""
    del read_policy
    return None


@_POLICY_AND_FORBIDDEN_LABEL
@pytest.mark.asyncio
async def test_policy_enforced_atomically_on_title_race(
    db_engine: AsyncEngine, write_policy: NoteWritePolicy, forbidden_label: str
) -> None:
    """A same-title note created after the preflight cannot be overwritten.

    Simulates the race deterministically: the note exists in the database, but
    the preflight read is patched to see nothing (as if another transaction
    inserted it between the preflight and the upsert). The policy is re-asserted
    as the conflict-update WHERE, so the write must be refused, not applied.
    """
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Raced Note",
        content="hidden content",
        include_in_prompt=False,
        visibility_labels=[forbidden_label],
        write_policy=NoteWritePolicy.UNCONSTRAINED,
        provenance=NoteProvenanceStamp.internal(),
    )
    with (
        mock.patch.object(NotesRepository, "get_by_title", new=_preflight_sees_nothing),
        pytest.raises(NoteWritePolicyError, match="concurrently"),
    ):
        db = Database(engine=db_engine)
        await db.notes.add_or_update(
            title="Raced Note",
            content="ops findings",
            write_policy=write_policy,
            provenance=NoteProvenanceStamp.internal(),
        )
    db = Database(engine=db_engine)
    note = await db.notes.get_by_title(
        "Raced Note", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == "hidden content"
    assert note.visibility_labels == [forbidden_label]


@_POLICY_AND_ALLOWED_LABEL
@pytest.mark.asyncio
async def test_atomic_policy_allows_racing_in_confinement_note(
    db_engine: AsyncEngine, write_policy: NoteWritePolicy, allowed_label: str
) -> None:
    """The conflict-update WHERE permits overwriting a raced note that is
    already inside the writer's confinement."""
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Raced Ops Note",
        content="previous findings",
        visibility_labels=[allowed_label],
        write_policy=NoteWritePolicy.UNCONSTRAINED,
        provenance=NoteProvenanceStamp.internal(),
    )
    with mock.patch.object(
        NotesRepository, "get_by_title", new=_preflight_sees_nothing
    ):
        db = Database(engine=db_engine)
        await db.notes.add_or_update(
            title="Raced Ops Note",
            content="new findings",
            visibility_labels=[allowed_label],
            write_policy=write_policy,
            provenance=NoteProvenanceStamp.internal(),
        )
    db = Database(engine=db_engine)
    note = await db.notes.get_by_title(
        "Raced Ops Note", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == "new findings"
    assert note.visibility_labels == [allowed_label]


@_POLICY_AND_FORBIDDEN_LABEL
@pytest.mark.asyncio
async def test_rename_refuses_note_replaced_before_its_transaction(
    db_engine: AsyncEngine, write_policy: NoteWritePolicy, forbidden_label: str
) -> None:
    """A rename judges the row it updates, not one read before its transaction.

    The note is replaced by a restricted one of the same title just before the
    rename's transaction opens, so anything read earlier describes the old row.
    """
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Raced Note",
        content="writable content",
        visibility_labels=write_policy.required_labels,
        write_policy=NoteWritePolicy.UNCONSTRAINED,
        provenance=NoteProvenanceStamp.internal(),
    )
    original_atomic = Database.atomic

    async def _execute_alone(
        self: Database, query: Select, params: None = None
    ) -> ExecuteResult:
        """A single statement, which is not the transaction being raced."""
        return await original_atomic(self, lambda txn: txn.execute(query, params))

    async def _replace_note_then_run(
        self: Database, body: Callable[[DatabaseTransaction], Awaitable[str]]
    ) -> str:
        with mock.patch.object(Database, "atomic", new=original_atomic):
            await self.notes.delete("Raced Note")
            await self.notes.add_or_update(
                title="Raced Note",
                content="hidden content",
                include_in_prompt=False,
                visibility_labels=[forbidden_label],
                write_policy=NoteWritePolicy.UNCONSTRAINED,
                provenance=NoteProvenanceStamp.internal(),
            )
        return await original_atomic(self, body)

    with (
        mock.patch.object(Database, "execute", new=_execute_alone),
        mock.patch.object(Database, "atomic", new=_replace_note_then_run),
        pytest.raises(NoteWritePolicyError),
    ):
        await db.notes.rename_and_update(
            "Raced Note",
            "Renamed Note",
            "ops findings",
            False,
            write_policy=write_policy,
            provenance=NoteProvenanceStamp.internal(),
        )
    note = await db.notes.get_by_title(
        "Raced Note", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == "hidden content"
    assert note.visibility_labels == [forbidden_label]


@_POLICY_AND_ALLOWED_LABEL
@pytest.mark.asyncio
async def test_rename_allows_writable_note(
    db_engine: AsyncEngine, write_policy: NoteWritePolicy, allowed_label: str
) -> None:
    """A rename inside the writer's confinement keeps the row and its labels."""
    await cleanup_notes(db_engine)
    db = Database(engine=db_engine)
    await db.notes.add_or_update(
        title="Old Title",
        content="previous findings",
        visibility_labels=[allowed_label],
        write_policy=NoteWritePolicy.UNCONSTRAINED,
        provenance=NoteProvenanceStamp.internal(),
    )
    note_id = await db.notes.get_id_by_title("Old Title")
    await db.notes.rename_and_update(
        "Old Title",
        "New Title",
        "new findings",
        True,
        write_policy=write_policy,
        provenance=NoteProvenanceStamp.internal(),
    )
    assert await db.notes.get_id_by_title("New Title") == note_id
    assert await db.notes.get_id_by_title("Old Title") is None
    note = await db.notes.get_by_title(
        "New Title", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == "new findings"
    assert note.visibility_labels == [allowed_label]

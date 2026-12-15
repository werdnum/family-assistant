"""Tests for execute_script tool attachment propagation."""

from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.scripting.apis.attachments import ScriptAttachment
from family_assistant.security.taint import (
    InMemoryTurnTaintTracker,
    SourceTrustTier,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
)
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.storage.database import Database
from family_assistant.tools.catalog import AVAILABLE_FUNCTIONS, TOOLS_DEFINITION
from family_assistant.tools.execute_script import execute_script_tool
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
)
from family_assistant.tools.types import (
    ToolAttachment,
    ToolDefinition,
    ToolExecutionContext,
    ToolResult,
)
from tests.mocks.idle_processing_service import make_idle_processing_service
from tests.mocks.mock_llm import RuleBasedMockLLMClient


@pytest.fixture
async def attachment_registry(
    tmp_path: Path,
    db_engine: AsyncEngine,
) -> AttachmentRegistry:
    """Create a real AttachmentRegistry for testing."""
    test_storage = tmp_path / "test_attachments"
    test_storage.mkdir(exist_ok=True)
    return AttachmentRegistry(
        storage_path=str(test_storage), db_engine=db_engine, config=None
    )


@pytest.mark.asyncio
async def test_execute_script_return_single_attachment(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """Test script returning a single attachment created by attachment_create()."""
    db = Database(engine=db_engine)
    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv",
        user_name="test",
        turn_id=None,
        db_context=db,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=attachment_registry,
        processing_service=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Create an attachment and return it
    result = await execute_script_tool(
        ctx,
        """
attachment = attachment_create(
    content="Test data for chart",
    filename="test_data.txt",
    description="Test data",
    mime_type="text/plain"
)
attachment
""",
    )

    # Verify we got a ToolResult with an attachment
    assert isinstance(result, ToolResult)
    assert result.attachments is not None
    assert len(result.attachments) == 1
    assert result.attachments[0].mime_type == "text/plain"
    assert result.attachments[0].attachment_id is not None


@pytest.mark.asyncio
async def test_execute_script_return_multiple_attachments_list(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """Test script returning multiple attachments in a list."""
    db = Database(engine=db_engine)
    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv",
        user_name="test",
        turn_id=None,
        db_context=db,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=attachment_registry,
        processing_service=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Create multiple attachments and return them as a list
    result = await execute_script_tool(
        ctx,
        """
att1 = attachment_create(
    content="First chart data",
    filename="chart1.txt",
    description="First chart",
    mime_type="text/plain"
)
att2 = attachment_create(
    content="Second chart data",
    filename="chart2.txt",
    description="Second chart",
    mime_type="text/plain"
)
[att1, att2]
""",
    )

    # Verify we got a ToolResult with multiple attachments
    assert isinstance(result, ToolResult)
    assert result.attachments is not None
    assert len(result.attachments) == 2
    assert all(att.attachment_id is not None for att in result.attachments)
    assert all(att.mime_type == "text/plain" for att in result.attachments)


@pytest.mark.asyncio
async def test_execute_script_return_attachment_from_tool(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """Test script returning an attachment created by a tool call."""
    db = Database(engine=db_engine)
    # Create a tool that returns an attachment

    async def create_test_chart(data: str) -> ToolResult:
        # Create an attachment using the registry
        content = f"Chart for: {data}".encode()

        metadata = await attachment_registry.store_and_register_tool_attachment(
            file_content=content,
            filename="test_chart.png",
            content_type="image/png",
            tool_name="create_test_chart",
            description="Test chart",
            conversation_id="test-conv",
            taint_state=TurnTaintState.empty(),
        )

        return ToolResult(
            text=f"Created chart for {data}",
            attachments=[
                ToolAttachment(
                    mime_type="image/png",
                    attachment_id=metadata.attachment_id,
                )
            ],
        )

    # Register tool
    tool_definitions: list[ToolDefinition] = [
        {
            "type": "function",
            "function": {
                "name": "create_test_chart",
                "description": "Create a test chart",
                "parameters": {
                    "type": "object",
                    "properties": {"data": {"type": "string"}},
                    "required": ["data"],
                },
            },
        }
    ]

    local_provider = LocalToolsProvider(
        definitions=tool_definitions,
        implementations={"create_test_chart": create_test_chart},
    )
    tools_provider = CompositeToolsProvider([local_provider])

    processing_service = make_idle_processing_service(tools_provider=tools_provider)

    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv",
        user_name="test",
        turn_id=None,
        db_context=db,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=attachment_registry,
        processing_service=processing_service,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Call tool and return its result
    result = await execute_script_tool(
        ctx,
        """
chart = create_test_chart(data="temperature over time")
chart
""",
    )

    # Verify we got the attachment from the tool
    assert isinstance(result, ToolResult)
    assert result.attachments is not None
    assert len(result.attachments) == 1
    assert result.attachments[0].mime_type == "image/png"


@pytest.mark.asyncio
async def test_execute_script_functional_composition(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """Test functional composition: passing tool result to another tool."""
    db = Database(engine=db_engine)
    # Create tools that work together
    received_data_attachments: list[list[ScriptAttachment]] = []
    process_data_attachment_ids: list[str] = []

    async def process_data(data: str) -> ToolResult:
        # Simulate data processing
        processed = data.upper()
        content = processed.encode()

        metadata = await attachment_registry.store_and_register_tool_attachment(
            file_content=content,
            filename="processed.txt",
            content_type="text/plain",
            tool_name="process_data",
            description="Processed data",
            conversation_id="test-conv",
            taint_state=TurnTaintState.empty(),
        )
        process_data_attachment_ids.append(metadata.attachment_id)

        return ToolResult(
            text=f"Processed: {processed}",
            attachments=[
                ToolAttachment(
                    mime_type="text/plain",
                    attachment_id=metadata.attachment_id,
                )
            ],
        )

    async def create_visualization(
        spec: str, data_attachments: list[ScriptAttachment]
    ) -> ToolResult:
        # Record what was actually received to verify functional composition
        received_data_attachments.append(list(data_attachments))
        content = (
            f"Chart with spec: {spec} and {len(data_attachments)} data sources".encode()
        )

        metadata = await attachment_registry.store_and_register_tool_attachment(
            file_content=content,
            filename="chart.png",
            content_type="image/png",
            tool_name="create_visualization",
            description="Visualization",
            conversation_id="test-conv",
            taint_state=TurnTaintState.empty(),
        )

        return ToolResult(
            text="Chart created",
            attachments=[
                ToolAttachment(
                    mime_type="image/png",
                    attachment_id=metadata.attachment_id,
                )
            ],
        )

    # Register tools
    tool_definitions: list[ToolDefinition] = [
        {
            "type": "function",
            "function": {
                "name": "process_data",
                "description": "Process data",
                "parameters": {
                    "type": "object",
                    "properties": {"data": {"type": "string"}},
                    "required": ["data"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "create_visualization",
                "description": "Create visualization",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "spec": {"type": "string"},
                        "data_attachments": {
                            "type": "array",
                            "items": {"type": "attachment"},
                        },
                    },
                    "required": ["spec", "data_attachments"],
                },
            },
        },
    ]

    local_provider = LocalToolsProvider(
        definitions=tool_definitions,
        implementations={
            "process_data": process_data,
            "create_visualization": create_visualization,
        },
    )
    tools_provider = CompositeToolsProvider([local_provider])

    processing_service = make_idle_processing_service(tools_provider=tools_provider)

    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv",
        user_name="test",
        turn_id=None,
        db_context=db,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=attachment_registry,
        processing_service=processing_service,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Functional composition: pass result of one tool to another
    result = await execute_script_tool(
        ctx,
        """
# Process data, then visualize - functional composition
processed_data = process_data(data="raw sensor readings")
chart = create_visualization(
    spec="line chart",
    data_attachments=[processed_data]
)
chart
""",
    )

    # Verify we got the final chart attachment
    assert isinstance(result, ToolResult)
    assert result.attachments is not None
    assert len(result.attachments) == 1
    assert result.attachments[0].mime_type == "image/png"

    # Verify create_visualization actually received the process_data output,
    # not just an opaque count of items.
    assert len(received_data_attachments) == 1
    received = received_data_attachments[0]
    assert len(received) == 1
    assert isinstance(received[0], ScriptAttachment)
    assert received[0].get_id() == process_data_attachment_ids[0]
    assert await received[0].get_content_async() == b"RAW SENSOR READINGS"


@pytest.mark.asyncio
async def test_execute_script_mixed_attachment_sources(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """Test script with attachments from both attachment_create and tool calls."""
    db = Database(engine=db_engine)
    # Create a tool that returns an attachment

    async def generate_report(title: str) -> ToolResult:
        content = f"Report: {title}".encode()

        metadata = await attachment_registry.store_and_register_tool_attachment(
            file_content=content,
            filename="report.pdf",
            content_type="application/pdf",
            tool_name="generate_report",
            description=title,
            conversation_id="test-conv",
            taint_state=TurnTaintState.empty(),
        )

        return ToolResult(
            text=f"Generated report: {title}",
            attachments=[
                ToolAttachment(
                    mime_type="application/pdf",
                    attachment_id=metadata.attachment_id,
                )
            ],
        )

    tool_definitions: list[ToolDefinition] = [
        {
            "type": "function",
            "function": {
                "name": "generate_report",
                "description": "Generate a report",
                "parameters": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                    "required": ["title"],
                },
            },
        }
    ]

    local_provider = LocalToolsProvider(
        definitions=tool_definitions,
        implementations={"generate_report": generate_report},
    )
    tools_provider = CompositeToolsProvider([local_provider])

    processing_service = make_idle_processing_service(tools_provider=tools_provider)

    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv",
        user_name="test",
        turn_id=None,
        db_context=db,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=attachment_registry,
        processing_service=processing_service,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Mix attachment_create and tool results
    result = await execute_script_tool(
        ctx,
        """
# Create a data file manually
data_file = attachment_create(
    content="Raw data: 1,2,3,4,5",
    filename="data.csv",
    description="Dataset",
    mime_type="text/plain"
)

# Generate a report using a tool
report = generate_report(title="Monthly Analysis")

# Return both
[data_file, report]
""",
    )

    # Verify we got attachments from both sources
    assert isinstance(result, ToolResult)
    assert result.attachments is not None
    assert len(result.attachments) == 2

    # Find attachments by mime type
    mime_types = {att.mime_type for att in result.attachments}
    assert "text/plain" in mime_types  # from attachment_create
    assert "application/pdf" in mime_types  # from generate_report


@pytest.mark.asyncio
async def test_execute_script_nested_list_attachments(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """Test script returning nested structures with attachments."""
    db = Database(engine=db_engine)
    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv",
        user_name="test",
        turn_id=None,
        db_context=db,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=attachment_registry,
        processing_service=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Test nested structures
    result = await execute_script_tool(
        ctx,
        """
att1 = attachment_create(content="Data 1", filename="d1.txt", mime_type="text/plain")
att2 = attachment_create(content="Data 2", filename="d2.txt", mime_type="text/plain")
att3 = attachment_create(content="Data 3", filename="d3.txt", mime_type="text/plain")

# Return nested list structure
[[att1, att2], att3]
""",
    )

    # All attachments should be flattened
    assert isinstance(result, ToolResult)
    assert result.attachments is not None
    assert len(result.attachments) == 3


@pytest.mark.asyncio
async def test_tool_chaining_json_query_workflow(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """Test realistic workflow: Create JSON attachment → query with jq_query.

    This test would have caught the ScriptAttachment type mismatch bug where
    jq_query's attachment_id parameter was incorrectly declared as 'string'
    instead of 'attachment', causing type conversion issues when called from scripts.
    """
    # Create a real processing service with tools provider
    tools_provider = LocalToolsProvider(
        definitions=TOOLS_DEFINITION,
        implementations=AVAILABLE_FUNCTIONS,
    )

    service_config = ProcessingServiceConfig(
        prompts={},
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=24,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.CONFIRM,
        id="test_workflow",
    )

    llm_client = RuleBasedMockLLMClient(rules=[], default_response=None)
    dummy_app_config = AppConfig()

    processing_service = ProcessingService(
        llm_client=llm_client,
        tools_provider=tools_provider,
        context_providers=[],
        service_config=service_config,
        server_url=None,
        app_config=dummy_app_config,
    )

    db = Database(engine=db_engine)
    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv",
        user_name="test",
        turn_id=None,
        db_context=db,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=attachment_registry,
        processing_service=processing_service,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Script that creates JSON data and queries it with jq_query
    script = """
# Create JSON data as an attachment (use text/plain since JSON is not in allowed types)
json_data = json_encode({
    "users": [
        {"name": "Alice", "age": 30},
        {"name": "Bob", "age": 25},
        {"name": "Charlie", "age": 35}
    ]
})

data_attachment = attachment_create(
    content=json_data,
    filename="users.json",
    mime_type="text/plain"
)

# Query the JSON attachment with jq_query
names = jq_query(
    attachment_id=data_attachment["id"],
    jq_program=".users | map(.name)"
)

# Return the queried data
names
"""

    result = await execute_script_tool(ctx, script)

    # Verify the script executed successfully
    assert isinstance(result, ToolResult)
    assert result.text is not None
    assert "Error" not in result.text

    # Verify jq_query worked correctly
    data = result.get_data()
    assert isinstance(data, list)
    assert data == ["Alice", "Bob", "Charlie"]


def _image_context(
    db: Database,
    attachment_registry: AttachmentRegistry,
    tracker: InMemoryTurnTaintTracker | None = None,
) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv",
        user_name="test",
        turn_id=None,
        db_context=db,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=attachment_registry,
        processing_service=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
        taint_tracker=tracker,
    )


@pytest.mark.asyncio
async def test_execute_script_returned_attachment_carries_content(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """A returned attachment carries its bytes, so providers can show the model."""
    db = Database(engine=db_engine)
    image_bytes = b"\xff\xd8\xff\xe0 fake jpeg"
    stored = await attachment_registry.store_and_register_tool_attachment(
        file_content=image_bytes,
        filename="photo.jpg",
        content_type="image/jpeg",
        tool_name="test",
        description="A photo",
        db_context=db,
        taint_state=TurnTaintState.empty(),
    )

    result = await execute_script_tool(
        _image_context(db, attachment_registry),
        f'{{"id": "{stored.attachment_id}"}}',
    )

    assert isinstance(result, ToolResult)
    assert result.attachments is not None
    [attachment] = result.attachments
    assert attachment.attachment_id == stored.attachment_id
    assert attachment.mime_type == "image/jpeg"
    assert attachment.content == image_bytes


@pytest.mark.asyncio
async def test_execute_script_returned_attachment_brings_its_taint(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """Showing the model a stored attachment raises the turn to its provenance."""
    db = Database(engine=db_engine)
    external = TurnTaintState.empty().add_source(
        TaintSource(
            source_type=TaintSourceType.TOOL_OUTPUT,
            source_id="web",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset(),
            reason="read the web",
        )
    )
    stored = await attachment_registry.store_and_register_tool_attachment(
        file_content=b"\x89PNG fake",
        filename="web.png",
        content_type="image/png",
        tool_name="test",
        db_context=db,
        taint_state=external,
    )
    tracker = InMemoryTurnTaintTracker()

    await execute_script_tool(
        _image_context(db, attachment_registry, tracker),
        f'["{stored.attachment_id}"]',
    )

    assert tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL


@pytest.mark.asyncio
async def test_execute_script_skips_ids_that_are_not_attachments(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """A dict whose id is some other record's UUID yields no attachment."""
    db = Database(engine=db_engine)

    result = await execute_script_tool(
        _image_context(db, attachment_registry),
        '{"id": "123e4567-e89b-12d3-a456-426614174000", "title": "a task"}',
    )

    assert isinstance(result, ToolResult)
    assert not result.attachments


@pytest.mark.asyncio
async def test_execute_script_keeps_oversized_attachments_as_references(
    db_engine: AsyncEngine, attachment_registry: AttachmentRegistry
) -> None:
    """Media above the multimodal limit is returned by id, without its bytes."""
    db = Database(engine=db_engine)
    stored = await attachment_registry.store_and_register_tool_attachment(
        file_content=b"\xff\xd8\xff\xe0 too big",
        filename="big.jpg",
        content_type="image/jpeg",
        tool_name="test",
        db_context=db,
        taint_state=TurnTaintState.empty(),
    )
    attachment_registry.max_multimodal_size = 4

    result = await execute_script_tool(
        _image_context(db, attachment_registry),
        f'["{stored.attachment_id}"]',
    )

    assert isinstance(result, ToolResult)
    assert result.attachments is not None
    [attachment] = result.attachments
    assert attachment.attachment_id == stored.attachment_id
    assert attachment.content is None


@pytest.mark.parametrize(
    "script",
    [
        pytest.param('attachment_get("{id}")', id="attachment_get"),
        pytest.param('["{id}"]', id="returned_oversized"),
    ],
)
@pytest.mark.asyncio
async def test_execute_script_attachment_metadata_brings_its_taint(
    db_engine: AsyncEngine,
    attachment_registry: AttachmentRegistry,
    script: str,
) -> None:
    """Metadata a script sees, such as a description, costs what content does."""
    db = Database(engine=db_engine)
    external = TurnTaintState.empty().add_source(
        TaintSource(
            source_type=TaintSourceType.EMAIL,
            source_id="email",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset(),
            reason="an email attachment",
        )
    )
    stored = await attachment_registry.store_and_register_tool_attachment(
        file_content=b"\xff\xd8\xff\xe0 too big",
        filename="invoice.jpg",
        content_type="image/jpeg",
        tool_name="test",
        description="Sender-chosen description",
        db_context=db,
        taint_state=external,
    )
    attachment_registry.max_multimodal_size = 4
    tracker = InMemoryTurnTaintTracker()

    result = await execute_script_tool(
        _image_context(db, attachment_registry, tracker),
        script.replace("{id}", stored.attachment_id),
    )

    assert isinstance(result, ToolResult)
    assert "Error" not in result.get_text()

    assert tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL

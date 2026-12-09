"""
Wrapper for Home Assistant API client to handle special cases like binary responses.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from http import HTTPMethod
from typing import TYPE_CHECKING, Any, TypedDict

import aiohttp
import homeassistant_api

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)


class EntityMetadata(TypedDict):
    """Home Assistant entity with metadata."""

    entity_id: str
    name: str
    area_name: str | None
    device_id: str | None
    device_name: str | None
    device_class: str | None


class EntityState(TypedDict):
    """An entity's current state and the unit it is measured in."""

    state: str
    unit: str | None


# Home Assistant action payloads and entity state dicts have arbitrary,
# action-specific shapes (any HA service or response field). We expose them
# as plain JSON-compatible dicts because the LLM constructs them dynamically
# and we just pass them through to/from the HA API.
# ast-grep-ignore: no-dict-any - HA action payloads are action-specific
ActionPayload = dict[str, Any]
# ast-grep-ignore: no-dict-any - HA state dicts have arbitrary attribute payloads
HAStateDict = dict[str, Any]


class ActionCallResult(TypedDict):
    """Result of a Home Assistant action (service) call."""

    changed_states: list[HAStateDict]
    response: ActionPayload


class ActionCatalogEntry(TypedDict):
    """A single available action discovered from Home Assistant.

    Sourced live from ``GET /api/services``, so it always matches the
    integrations currently installed on the connected HA instance.
    """

    domain: str
    action: str
    name: str | None
    description: str | None
    # ast-grep-ignore: no-dict-any - HA action field schemas are action-specific
    fields: dict[str, Any]
    # ast-grep-ignore: no-dict-any - HA target selector block is action-specific
    target: dict[str, Any] | None
    supports_response: bool


# Home Assistant's limit on a rendered template's length (MAX_TEMPLATE_OUTPUT in
# homeassistant/helpers/template); longer output is rejected as invalid.
MAX_TEMPLATE_OUTPUT_CHARS = 256 * 1024

# Entities per entity-list render. A row is usually 100-300 characters, so a
# chunk stays well inside MAX_TEMPLATE_OUTPUT_CHARS even with long names.
ENTITY_LIST_CHUNK_SIZE = 500

# Short wire keys for each EntityMetadata field and the expression that
# produces it, keyed off the loop variable ``s``. Optional attributes are read
# with ``.get``: HA logs a "Template variable warning" for every undefined
# attribute access, which on each listing is one line per entity without it.
_OPTIONAL_ENTITY_FIELDS: dict[str, tuple[str, str]] = {
    "area_name": ("a", "area_name(s.entity_id)"),
    "device_id": ("d", "device_id(s.entity_id)"),
    "device_name": ("dn", "device_name(s.entity_id)"),
    "device_class": ("c", "s.attributes.get('device_class')"),
}


def _entity_list_template(start: int, stop: int) -> str:
    """A template rendering entities ``start`` to ``stop`` as compact JSON.

    No whitespace is emitted, and a field that is empty is left out rather
    than rendered as ``null``.
    """
    optional = "".join(
        f"{{% set v = {expression} %}}"
        f'{{% if v %}},"{key}":{{{{ v | tojson }}}}{{% endif %}}'
        for key, expression in _OPTIONAL_ENTITY_FIELDS.values()
    )
    return (
        f'[{{% for s in (states | sort(attribute="entity_id"))[{start}:{stop}] %}}'
        "{% if not loop.first %},{% endif %}"
        '{"e":{{ s.entity_id | tojson }},"n":{{ s.name | tojson }}'
        f"{optional}}}"
        "{% endfor %}]"
    )


def _entity_from_row(row: dict[str, str]) -> EntityMetadata:
    return EntityMetadata(
        entity_id=row["e"],
        name=row["n"],
        area_name=row.get("a"),
        device_id=row.get("d"),
        device_name=row.get("dn"),
        device_class=row.get("c"),
    )


DEFAULT_CAMERA_SNAPSHOT_TIMEOUT_SECONDS = 40.0
CAMERA_SNAPSHOT_ERROR_BODY_EXCERPT_CHARS = 200


class CameraSnapshotTimeoutError(TimeoutError):
    """A camera snapshot request ran past its time limit."""

    def __init__(
        self, camera_entity_id: str, elapsed_seconds: float, timeout_seconds: float
    ) -> None:
        self.camera_entity_id = camera_entity_id
        self.elapsed_seconds = elapsed_seconds
        self.timeout_seconds = timeout_seconds
        super().__init__(
            f"Camera {camera_entity_id} did not return a snapshot within "
            f"{timeout_seconds:g}s (gave up after {elapsed_seconds:.1f}s)"
        )


class CameraSnapshotHTTPError(Exception):
    """Home Assistant answered a camera snapshot request with a non-2xx status."""

    def __init__(
        self, camera_entity_id: str, status: int, reason: str | None, body_excerpt: str
    ) -> None:
        self.camera_entity_id = camera_entity_id
        self.status = status
        self.reason = reason
        self.body_excerpt = body_excerpt
        message = (
            f"Camera {camera_entity_id} snapshot request failed with HTTP {status}"
        )
        if reason:
            message += f" {reason}"
        if body_excerpt:
            message += f": {body_excerpt}"
        super().__init__(message)


class HomeAssistantClientWrapper:
    """
    Wrapper around homeassistant_api.AsyncClient that provides additional functionality.

    This wrapper stores the raw API URL and token to make direct HTTP requests
    when needed (e.g., for binary responses that the library can't handle).
    """

    def __init__(
        self,
        api_url: str,
        token: str,
        client: homeassistant_api.AsyncClient,
        verify_ssl: bool = True,
        entity_cache_ttl_seconds: int = 120,
        camera_snapshot_timeout_seconds: float = DEFAULT_CAMERA_SNAPSHOT_TIMEOUT_SECONDS,
    ) -> None:
        """
        Initialize the wrapper.

        Args:
            api_url: Base URL of Home Assistant (e.g., "http://localhost:8123")
            token: Long-lived access token
            client: The underlying homeassistant_api.AsyncClient instance
            verify_ssl: Whether to verify SSL certificates
            entity_cache_ttl_seconds: TTL for entity list cache in seconds (default: 120)
            camera_snapshot_timeout_seconds: Total time allowed for one camera
                snapshot request
        """
        self.api_url = api_url.rstrip("/")  # Store base URL without trailing slash
        self.token = token
        self._client = client
        self.verify_ssl = verify_ssl
        self._entity_cache_ttl_seconds = entity_cache_ttl_seconds
        self.camera_snapshot_timeout_seconds = camera_snapshot_timeout_seconds

        # Cache for entity list (populated by async_get_entity_list_with_metadata)
        self._entity_cache: list[EntityMetadata] | None = None
        self._entity_cache_timestamp: datetime | None = None
        self._entity_cache_lock = asyncio.Lock()

    async def aclose(self) -> None:
        """Close the underlying Home Assistant client HTTP session."""
        await self._client.__aexit__(None, None, None)

    # Delegate methods to underlying client
    async def async_get_rendered_template(self, template: str) -> str:
        """
        Render a Home Assistant Jinja2 template.

        Args:
            template: The Jinja2 template string

        Returns:
            The rendered template result
        """
        return await self._client.get_rendered_template(template=template)

    async def async_get_states(self) -> tuple[Any, ...]:
        """
        Get all entity states from Home Assistant.

        Returns:
            List of entity states
        """
        return await self._client.get_states()

    async def async_get_entity_histories(
        self,
        entity_ids: Sequence[str],
        *,
        start_timestamp: datetime,
        end_timestamp: datetime,
    ) -> list[homeassistant_api.History]:
        """Get the state histories of the given entities over a time window."""
        # The library's own method wants Entity objects only to read their ids,
        # so build its query directly from the ids we have.
        params, url = self._client.prepare_get_entity_histories_params(
            start_timestamp=start_timestamp, end_timestamp=end_timestamp
        )
        params["filter_entity_id"] = ",".join(entity_ids)
        data = await self._client.request(url, params=params)
        return [homeassistant_api.History.model_validate({"states": s}) for s in data]

    async def async_request(self, method: str, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        """
        Make a request using the underlying client.

        This method exists for compatibility but should be avoided for binary responses.

        Args:
            method: HTTP method
            path: API path
            **kwargs: Additional arguments

        Returns:
            The response from the API
        """
        return await self._client.request(
            path=path, method=HTTPMethod(method.upper()), **kwargs
        )

    async def async_get_entity_list_with_metadata(
        self, *, force_refresh: bool = False
    ) -> list[EntityMetadata]:
        """
        Get list of all entities with metadata (area, device, etc.) using template rendering.

        Results are cached for the configured TTL to avoid repeated template renders.
        Uses a lock to prevent concurrent cache refreshes (thundering herd problem).

        Args:
            force_refresh: If True, bypass cache and fetch fresh data

        Returns:
            List of entity dictionaries with keys: entity_id, name, area_name, device_id, device_name

        Raises:
            Exception: If template rendering fails
        """
        now = datetime.now(UTC)

        # Fast path: Check if cache is valid without lock
        if (
            not force_refresh
            and self._entity_cache is not None
            and self._entity_cache_timestamp is not None
        ):
            age_seconds = (now - self._entity_cache_timestamp).total_seconds()
            if age_seconds < self._entity_cache_ttl_seconds:
                logger.debug(
                    f"Using cached entity list (age: {age_seconds:.1f}s, TTL: {self._entity_cache_ttl_seconds}s)"
                )
                return self._entity_cache  # type: ignore[return-value]

        # Slow path: Acquire lock and refresh cache
        async with self._entity_cache_lock:
            # Double-check cache validity after acquiring lock
            # (another coroutine might have refreshed it)
            now = datetime.now(UTC)
            if (
                not force_refresh
                and self._entity_cache is not None
                and self._entity_cache_timestamp is not None
            ):
                age_seconds = (now - self._entity_cache_timestamp).total_seconds()
                if age_seconds < self._entity_cache_ttl_seconds:
                    logger.debug(
                        f"Using cached entity list (refreshed by another coroutine, age: {age_seconds:.1f}s)"
                    )
                    return self._entity_cache  # type: ignore[return-value]

            entities = await self._fetch_entity_list()

            # Update cache
            self._entity_cache = entities
            self._entity_cache_timestamp = now
            logger.info(
                f"Cached {len(entities)} entities (TTL: {self._entity_cache_ttl_seconds}s)"
            )

            return entities

    async def _fetch_entity_list(self) -> list[EntityMetadata]:
        """Read every entity's metadata, ``ENTITY_LIST_CHUNK_SIZE`` at a time.

        Home Assistant refuses to render a template whose output exceeds
        ``MAX_TEMPLATE_OUTPUT_CHARS``, so one template over every entity fails
        on a large installation. Chunks are slices of the states sorted by
        entity id; an entity added between two renders can shift one into the
        next slice, so rows are keyed by id to drop the repeat.
        """
        entities: dict[str, EntityMetadata] = {}
        start = 0
        while True:
            rendered = await self.async_get_rendered_template(
                template=_entity_list_template(start, start + ENTITY_LIST_CHUNK_SIZE)
            )
            rows = json.loads(rendered)
            for row in rows:
                entity = _entity_from_row(row)
                entities[entity["entity_id"]] = entity
            if len(rows) < ENTITY_LIST_CHUNK_SIZE:
                return list(entities.values())
            start += ENTITY_LIST_CHUNK_SIZE

    async def async_get_current_states(
        self, entity_ids: list[str]
    ) -> dict[str, EntityState]:
        """Return the live state and unit of each of ``entity_ids``.

        Rendered fresh on every call, unlike the entity list: the list says
        what exists and is cached, while a state is what the caller is asking
        about right now. An entity Home Assistant does not know reports
        ``unknown``, as ``states()`` does.
        """
        if not entity_ids:
            return {}
        # The ids are serialized as JSON, which is also a valid Jinja list
        # literal, so no id can break out of the template.
        template = (
            f"[{{% for id in {json.dumps(entity_ids)} %}}"
            '{"entity_id": {{ id | tojson }}, '
            '"state": {{ states(id) | tojson }}, '
            '"unit": {{ state_attr(id, "unit_of_measurement") | tojson }}}'
            "{% if not loop.last %},{% endif %}{% endfor %}]"
        )
        rendered = await self.async_get_rendered_template(template=template)
        return {
            row["entity_id"]: EntityState(state=row["state"], unit=row["unit"])
            for row in json.loads(rendered)
        }

    async def async_call_action(
        self,
        domain: str,
        action: str,
        service_data: ActionPayload | None = None,
        *,
        return_response: bool = False,
    ) -> ActionCallResult:
        """
        Call a Home Assistant action (formerly known as a "service call").

        We bypass ``homeassistant_api``'s ``trigger_service`` /
        ``trigger_service_with_response`` because both expand
        ``service_data`` via ``**kwargs``, which collides with their own
        ``domain=`` / ``service=`` parameters. That collision would silently
        block any HA action whose field schema includes a field literally
        named ``domain`` or ``service``. Posting the payload as a JSON body
        through ``request`` keeps the wire format identical without the
        keyword collision.

        Args:
            domain: The action domain (e.g., "light", "switch", "climate").
            action: The action name within the domain (e.g., "turn_on").
            service_data: Optional payload for the action. May include
                ``entity_id`` (str or list), a ``target`` block, and any
                action-specific fields — including fields named ``domain`` or
                ``service`` if the action defines them.
            return_response: If True, request the action's response payload
                from Home Assistant (only supported for actions that declare
                ``supports_response``).

        Returns:
            A dict with keys:
              - ``changed_states``: list of entity state dicts that changed
              - ``response``: the action response payload (only when
                ``return_response`` is True; otherwise an empty dict).
        """
        payload: ActionPayload = dict(service_data) if service_data else {}
        path = f"services/{domain}/{action}"
        if return_response:
            path = f"{path}?return_response"

        raw = await self._client.request(
            path,
            method=HTTPMethod.POST,
            json=payload,
        )

        # Validate the shape HA actually returned. Letting an unexpected
        # response slip through as an "empty result" would silently turn
        # HA/library bugs into apparently-successful tool calls, so missing
        # keys, wrong types, and non-dict state entries all raise instead.
        if return_response:
            # HA returns {"changed_states": [...], "service_response": {...}}.
            if not isinstance(raw, dict):
                msg = (
                    f"Home Assistant {domain}.{action} (return_response=True) "
                    f"returned {type(raw).__name__}, expected dict with "
                    "'changed_states' and 'service_response' keys"
                )
                raise TypeError(msg)
            missing = {"changed_states", "service_response"} - raw.keys()
            if missing:
                msg = (
                    f"Home Assistant {domain}.{action} response is missing "
                    f"required key(s) {sorted(missing)}; got keys {sorted(raw.keys())}"
                )
                raise TypeError(msg)
            changed_states_raw = raw["changed_states"]
            response_payload = raw["service_response"]
            if not isinstance(changed_states_raw, list):
                msg = (
                    f"Home Assistant {domain}.{action} response "
                    f"'changed_states' is {type(changed_states_raw).__name__}, "
                    "expected list"
                )
                raise TypeError(msg)
            if not isinstance(response_payload, dict):
                msg = (
                    f"Home Assistant {domain}.{action} response "
                    f"'service_response' is {type(response_payload).__name__}, "
                    "expected dict"
                )
                raise TypeError(msg)
        else:
            # HA returns a list of changed state dicts directly.
            if not isinstance(raw, list):
                msg = (
                    f"Home Assistant {domain}.{action} returned "
                    f"{type(raw).__name__}, expected list of state dicts"
                )
                raise TypeError(msg)
            changed_states_raw = raw
            response_payload = {}

        for index, state in enumerate(changed_states_raw):
            if not isinstance(state, dict):
                msg = (
                    f"Home Assistant {domain}.{action} changed_states[{index}] "
                    f"is {type(state).__name__}, expected dict"
                )
                raise TypeError(msg)

        return ActionCallResult(
            changed_states=list(changed_states_raw),
            response=dict(response_payload),
        )

    async def async_get_action_catalog(
        self, *, domain: str | None = None
    ) -> list[ActionCatalogEntry]:
        """Fetch the live catalog of available actions from Home Assistant.

        The catalog is sourced directly from ``GET /api/services`` so it always
        reflects the integrations currently installed on the connected HA
        instance — there is no static schema to keep in sync.

        Args:
            domain: Optional domain to narrow the result (e.g. ``"light"``).
                When omitted, every domain on the HA instance is returned.

        Returns:
            A list of :py:class:`ActionCatalogEntry` dicts. Each entry includes
            the action's ``domain``, ``action`` (a.k.a. service id),
            ``description``, the ``fields`` schema (the per-parameter selectors
            HA exposes), the optional ``target`` selector block, and a
            ``supports_response`` flag indicating whether ``return_response``
            is meaningful for this action.
        """
        domains = await self._client.get_domains()
        entries: list[ActionCatalogEntry] = []
        for domain_obj in domains.values():
            if domain is not None and domain_obj.domain_id != domain:
                continue
            for service in domain_obj.services.values():
                # ast-grep-ignore: no-dict-any - HA action field schemas are action-specific JSON payloads
                fields_dump: dict[str, Any] = {}
                if service.fields:
                    for field_name, field_value in service.fields.items():
                        fields_dump[field_name] = json.loads(
                            field_value.model_dump_json(exclude_none=True)
                        )
                # ast-grep-ignore: no-dict-any - HA target selector block is action-specific JSON
                target_dump: dict[str, Any] | None = None
                if service.target is not None:
                    target_dump = json.loads(
                        service.target.model_dump_json(exclude_none=True)
                    )
                response_dump = (
                    json.loads(service.response.model_dump_json(exclude_none=True))
                    if service.response is not None
                    else None
                )
                entries.append(
                    ActionCatalogEntry(
                        domain=domain_obj.domain_id,
                        action=service.service_id,
                        name=service.name,
                        description=service.description,
                        fields=fields_dump,
                        target=target_dump,
                        supports_response=response_dump is not None,
                    )
                )
        entries.sort(key=lambda e: (e["domain"], e["action"]))
        return entries

    async def async_get_camera_snapshot(self, camera_entity_id: str) -> bytes:
        """
        Get raw binary camera snapshot without text decoding.

        This method bypasses the homeassistant_api library's response processing
        to get raw binary data, which is necessary for image content.

        Args:
            camera_entity_id: The entity ID of the camera

        Returns:
            Raw bytes of the camera snapshot image

        Raises:
            CameraSnapshotTimeoutError: If the request runs past
                ``camera_snapshot_timeout_seconds``
            CameraSnapshotHTTPError: If Home Assistant answers with a non-2xx status
            aiohttp.ClientError: If the request fails otherwise
        """

        # Build the full URL for the camera proxy endpoint
        url = f"{self.api_url}/api/camera_proxy/{camera_entity_id}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

        # Create connector based on SSL verification setting
        connector = None
        if not self.verify_ssl:
            connector = aiohttp.TCPConnector(ssl=False)

        limit = self.camera_snapshot_timeout_seconds
        timeout = aiohttp.ClientTimeout(total=limit)

        started = time.monotonic()
        try:
            async with (
                aiohttp.ClientSession(connector=connector, timeout=timeout) as session,
                session.get(url, headers=headers) as response,
            ):
                if response.status >= 400:
                    body = await response.text(errors="replace")
                    raise CameraSnapshotHTTPError(
                        camera_entity_id,
                        response.status,
                        response.reason,
                        _body_excerpt(body),
                    )
                return await response.read()
        except TimeoutError as e:
            raise CameraSnapshotTimeoutError(
                camera_entity_id, time.monotonic() - started, limit
            ) from e


def _body_excerpt(body: str) -> str:
    """The start of a response body, on one line, for an error message."""
    collapsed = " ".join(body.split())
    if len(collapsed) <= CAMERA_SNAPSHOT_ERROR_BODY_EXCERPT_CHARS:
        return collapsed
    return collapsed[:CAMERA_SNAPSHOT_ERROR_BODY_EXCERPT_CHARS] + "…"


def create_home_assistant_client(
    api_url: str,
    token: str,
    verify_ssl: bool = True,
    camera_snapshot_timeout_seconds: float = DEFAULT_CAMERA_SNAPSHOT_TIMEOUT_SECONDS,
) -> HomeAssistantClientWrapper:
    """Create the wrapped client for a Home Assistant base URL (without ``/api``)."""
    client = homeassistant_api.AsyncClient(
        api_url=api_url.rstrip("/") + "/api",
        token=token,
        verify_ssl=verify_ssl,
    )
    return HomeAssistantClientWrapper(
        api_url=api_url,
        token=token,
        client=client,
        verify_ssl=verify_ssl,
        camera_snapshot_timeout_seconds=camera_snapshot_timeout_seconds,
    )

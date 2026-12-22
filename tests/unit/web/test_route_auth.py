"""Tests for /api route authentication classification (fail-closed defaults)."""

import pytest

from family_assistant.web.route_auth import (
    DIAGNOSTICS_TOKEN_HEADER,
    DIAGNOSTICS_TOKEN_ROUTES,
    NO_DEFAULT_AUTH_ROUTES,
    api_route_classification,
    api_route_requires_default_auth,
    is_api_path,
    is_token_authenticated_path,
)


@pytest.mark.parametrize(
    ("method", "path", "exempt"),
    [
        # Bootstrap endpoints.
        ("POST", "/api/auth/exchange", True),
        ("POST", "/api/auth/refresh", True),
        ("POST", "/api/auth/token", True),
        ("GET", "/api/auth/browser-token", True),
        # OAuth return target: may arrive after the JWT cookie expired.
        ("GET", "/api/integrations/google/callback", True),
        # Custom-auth transport (query-token WebSocket handshake).
        ("GET", "/api/asterisk/live", True),
        # Wrong method on a bootstrap endpoint falls through to default auth.
        ("GET", "/api/auth/exchange", False),
        ("POST", "/api/auth/browser-token", False),
        # Public error intake; reads under /api/errors stay scoped-exempt for
        # GET only.
        ("POST", "/api/errors/", True),
        ("GET", "/api/errors/telemetry", True),
        ("GET", "/api/errors/", True),
        ("GET", "/api/errors/123", True),
        ("GET", "/api/errors", False),
        ("GET", "/api/errors/not-an-id", False),
        ("POST", "/api/errors/telemetry", False),
        # Only the inventory route accepts the scoped readonly token.
        ("GET", "/api/debug/profiles/tools", True),
        ("GET", "/api/debug/profiles", False),
        ("GET", "/api/debug/routes", False),
        ("GET", "/api/debug/auth-state", False),
        # Scoped diagnostics/debug prefixes (GET only).
        ("GET", "/api/diagnostics/export", True),
        ("POST", "/api/diagnostics/export", False),
        # Shared-conversation reads defer to the diagnostics-reader dependency.
        ("GET", "/api/v1/shared-conversations/tok/messages", True),
        ("GET", "/api/v1/shared-conversations/tok/attachments/att", True),
        ("GET", "/api/v1/shared-conversations/tok/attachments/att/thumbnail", True),
        ("POST", "/api/v1/shared-conversations/tok/attachments/att/thumbnail", False),
        ("GET", "/api/v1/shared-conversations/tok/attachments/att/other", False),
        ("POST", "/api/v1/shared-conversations/tok/messages", False),
        ("GET", "/api/v1/shared-conversations/tok", False),
        ("GET", "/api/v1/shared-conversations/tok/messages/extra", False),
        ("GET", "/api/v1/shared-conversations/a/b/messages", False),
        # Everything else under /api requires default auth — fail closed.
        ("GET", "/api/notes/", False),
        ("POST", "/api/notes/", False),
        ("DELETE", "/api/notes/some-title", False),
        ("GET", "/api/auth/me", False),
        ("GET", "/api/v1/chat/conversations", False),
        # Near-miss paths must not be exempt.
        ("GET", "/api/errorsXtelemetry", False),
        ("GET", "/api/diagnosticsXexport", False),
        ("POST", "/api/auth/exchangeX", False),
    ],
)
def test_classification(method: str, path: str, exempt: bool) -> None:
    assert is_api_path(path)
    assert api_route_requires_default_auth(method, path) is (not exempt)


def test_every_declared_route_is_matched_as_declared() -> None:
    """Each declared exemption must actually exempt its own path."""
    for methods, match, route_path, _ in NO_DEFAULT_AUTH_ROUTES:
        method = sorted(methods)[0]
        if match == "exact":
            assert api_route_requires_default_auth(method, route_path) is False
        elif match == "prefix":
            assert api_route_requires_default_auth(method, route_path) is False
            assert (
                api_route_requires_default_auth(method, f"{route_path}/deep") is False
            )


def test_is_api_path() -> None:
    assert is_api_path("/api")
    assert is_api_path("/api/")
    assert is_api_path("/api/anything/deeper")
    assert not is_api_path("/")
    assert not is_api_path("/apifake")
    assert not is_api_path("/notes")


@pytest.mark.parametrize(
    ("path", "protected"),
    [
        ("/app", True),
        ("/app/", True),
        ("/app/documents/", True),
        ("/app/assets/app.js", True),
        ("/app/auth/refresh", True),
        ("/api/auth/refresh", True),
        ("/application", False),
        ("/app-other", False),
        ("/documents/", False),
    ],
)
def test_token_namespace_boundaries(path: str, protected: bool) -> None:
    assert is_token_authenticated_path(path) is protected


def test_published_document_matches_declaration() -> None:
    document = api_route_classification()
    assert document["jwt_required_prefixes"] == ["/api/", "/app/"]
    published = {
        (entry["match"], entry["path"], tuple(entry["methods"]), entry["class"])
        for entry in document["no_jwt_routes"]
    }
    declared = {
        (match, path, tuple(sorted(methods)), route_class)
        for methods, match, path, route_class in NO_DEFAULT_AUTH_ROUTES
    }
    assert published == declared


def test_published_diagnostics_token_routes_match_declaration() -> None:
    document = api_route_classification()
    published = {
        (entry["match"], entry["path"], tuple(entry["methods"]), entry["header"])
        for entry in document["diagnostics_token_routes"]
    }
    declared = {
        (match, path, tuple(sorted(methods)), DIAGNOSTICS_TOKEN_HEADER)
        for methods, match, path in DIAGNOSTICS_TOKEN_ROUTES
    }
    assert published == declared

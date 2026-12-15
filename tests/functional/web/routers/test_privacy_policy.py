"""Functional tests for the privacy policy page against the real application."""

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from family_assistant.web.auth import PUBLIC_PATHS, AuthMiddleware, AuthService


@pytest_asyncio.fixture
async def privacy_client(actual_app: FastAPI) -> AsyncGenerator[AsyncClient]:
    """Client for the real application wrapped with enabled auth middleware."""
    auth_service = AuthService()
    auth_service.auth_enabled = True
    transport = ASGITransport(app=AuthMiddleware(actual_app, auth_service))
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest.mark.asyncio
async def test_privacy_policy_served_without_authentication(
    privacy_client: AsyncClient,
) -> None:
    """The real app serves the policy at /privacy even when auth is enabled."""
    response = await privacy_client.get("/privacy")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Family Assistant Privacy Policy" in response.text
    assert "Last updated:" in response.text


@pytest.mark.asyncio
async def test_privacy_policy_route_is_registered(actual_app: FastAPI) -> None:
    """Named links to the privacy page resolve to its public URL."""
    assert actual_app.url_path_for("privacy_policy") == "/privacy"
    assert any(pattern.match("/privacy") for pattern in PUBLIC_PATHS)
    assert not any(pattern.match("/privacyx") for pattern in PUBLIC_PATHS)


@pytest.mark.asyncio
async def test_privacy_policy_shows_configured_contact(
    privacy_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator name and contact email come from the environment when set."""
    monkeypatch.setenv("PRIVACY_POLICY_OPERATOR", "The Garrett household")
    monkeypatch.setenv("PRIVACY_POLICY_CONTACT_EMAIL", "privacy@example.test")

    response = await privacy_client.get("/privacy")

    assert response.status_code == 200
    assert "The Garrett household" in response.text
    assert "mailto:privacy@example.test" in response.text


@pytest.mark.asyncio
async def test_privacy_policy_falls_back_without_contact(
    privacy_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without configuration the page still renders, pointing at the operator."""
    monkeypatch.delenv("PRIVACY_POLICY_OPERATOR", raising=False)
    monkeypatch.delenv("PRIVACY_POLICY_CONTACT_EMAIL", raising=False)

    response = await privacy_client.get("/privacy")

    assert response.status_code == 200
    assert "mailto:" not in response.text
    assert "the person who operates this Family Assistant instance" in response.text


@pytest.mark.asyncio
async def test_privacy_policy_html_escapes_configured_values(
    privacy_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator-supplied values must not be able to inject markup.

    Jinja's ``select_autoescape`` keys on the final filename extension, which is
    ``.j2`` here, so the template escapes these substitutions explicitly.
    """
    monkeypatch.setenv("PRIVACY_POLICY_OPERATOR", "<script>alert(1)</script>")
    monkeypatch.setenv("PRIVACY_POLICY_CONTACT_EMAIL", '"><script>alert(2)</script>')

    response = await privacy_client.get("/privacy")

    assert response.status_code == 200
    assert "<script>alert(1)</script>" not in response.text
    assert "<script>alert(2)</script>" not in response.text
    assert "&lt;script&gt;" in response.text

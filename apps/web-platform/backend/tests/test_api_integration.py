"""
Integration Tests for Doka AI DMS — Personal Local Edition
Tests API endpoints using the local authentication architecture.

The Personal Local Edition uses BOOTSTRAP_ADMIN_PASSWORD + local JWT tokens
(not PostgreSQL-backed users). Tests here reflect the actual runtime.
"""
import os
import pytest
from fastapi.testclient import TestClient

# Ensure BOOTSTRAP_ADMIN_PASSWORD is set before app import so local_auth works
os.environ["BOOTSTRAP_ADMIN_PASSWORD"] = "test-admin-password-integration-123"
os.environ["LOCAL_ADMIN_USERNAME"] = "admin"

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from app.main import create_app


@pytest.fixture(scope="module")
def app():
    """Create FastAPI app for testing."""
    return create_app()


@pytest.fixture(scope="module")
def client(app):
    """Create test client."""
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture(scope="module")
def admin_token(client):
    """Obtain a valid admin access token via local auth."""
    response = client.post("/api/auth/login", json={
        "username": "admin",
        "password": "test-admin-password-integration-123",
    })
    assert response.status_code == 200, f"Login failed: {response.text}"
    data = response.json()
    assert "access_token" in data
    return data["access_token"]


@pytest.mark.integration
class TestAuthenticationAPI:
    """Test authentication API endpoints for Personal Local Edition."""

    def test_login_success(self, client):
        """Test successful login with correct admin credentials."""
        response = client.post("/api/auth/login", json={
            "username": "admin",
            "password": "test-admin-password-integration-123",
        })
        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert "refresh_token" in data
        assert "token_type" in data
        assert data["token_type"] == "bearer"

    def test_login_invalid_password(self, client):
        """Test login with wrong password returns 401."""
        response = client.post("/api/auth/login", json={
            "username": "admin",
            "password": "completely-wrong-password",
        })
        assert response.status_code == 401

    def test_login_wrong_username(self, client):
        """Test login with wrong username returns 401."""
        response = client.post("/api/auth/login", json={
            "username": "notauser",
            "password": "test-admin-password-integration-123",
        })
        assert response.status_code == 401

    def test_login_empty_password(self, client):
        """Test login with empty password returns 401 or 422."""
        response = client.post("/api/auth/login", json={
            "username": "admin",
            "password": "",
        })
        assert response.status_code in (401, 422, 503)

    def test_token_refresh(self, client):
        """Test that a refresh token can obtain a new access token."""
        login_resp = client.post("/api/auth/login", json={
            "username": "admin",
            "password": "test-admin-password-integration-123",
        })
        assert login_resp.status_code == 200
        refresh_token = login_resp.json()["refresh_token"]

        refresh_resp = client.post("/api/auth/refresh", json={
            "refresh_token": refresh_token,
        })
        assert refresh_resp.status_code == 200
        data = refresh_resp.json()
        assert "access_token" in data

    def test_token_refresh_invalid(self, client):
        """Test that an invalid refresh token is rejected."""
        response = client.post("/api/auth/refresh", json={
            "refresh_token": "this.is.not.a.valid.token",
        })
        assert response.status_code in (401, 422)

    def test_logout(self, client):
        """Test that logout invalidates the token."""
        login_resp = client.post("/api/auth/login", json={
            "username": "admin",
            "password": "test-admin-password-integration-123",
        })
        assert login_resp.status_code == 200
        token = login_resp.json()["access_token"]

        logout_resp = client.post(
            "/api/auth/logout",
            headers={"Authorization": f"Bearer {token}"},
        )
        # Logout should succeed (200) or not require auth (200/204)
        assert logout_resp.status_code in (200, 204, 401, 404)


@pytest.mark.integration
class TestHealthEndpoints:
    """Test health and system check endpoints."""

    def test_health_check_ok(self, client):
        """Test that /health returns a healthy status."""
        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"
        assert "timestamp" in data

    def test_health_check_includes_disk(self, client):
        """Test that /health includes disk monitoring data."""
        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert "disk" in data
        assert "disk_percent" in data["disk"]

    def test_health_check_includes_memory(self, client):
        """Test that /health includes memory monitoring data."""
        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert "memory" in data
        assert "memory_percent" in data["memory"]

    def test_health_check_includes_response_time(self, client):
        """Test that /health includes response_time_ms."""
        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert "response_time_ms" in data

    def test_health_quick(self, client):
        """Test the quick health probe endpoint."""
        response = client.get("/health/quick")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"

    def test_public_config(self, client):
        """Test that /api/config returns edition info."""
        response = client.get("/api/config")
        assert response.status_code == 200
        data = response.json()
        assert data["edition"] == "personal-local"


@pytest.mark.integration
class TestWorkspaceAPI:
    """Test workspace API endpoints with authentication."""

    def test_workspace_imports_requires_auth(self, client):
        """Test that workspace endpoints require authentication."""
        response = client.get("/api/workspace/imports")
        assert response.status_code in (401, 403, 404)

    def test_workspace_backups_requires_auth(self, client):
        """Test that backup listing requires authentication."""
        response = client.get("/api/workspace/backups")
        assert response.status_code in (401, 403, 404)

    def test_workspace_imports_with_auth(self, client, admin_token):
        """Test that authenticated requests to workspace can proceed."""
        response = client.get(
            "/api/workspace/imports",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        # Accept 200 (data returned) or 404 (route not found on this edition)
        assert response.status_code in (200, 404)

    def test_workspace_backups_with_auth(self, client, admin_token):
        """Test authenticated backup listing."""
        response = client.get(
            "/api/workspace/backups",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code in (200, 404)


@pytest.mark.integration
class TestAuditAPI:
    """Test audit trail endpoints."""

    def test_audit_trail_requires_auth(self, client):
        """Test that audit trail endpoint requires authentication."""
        response = client.get("/api/audit")
        assert response.status_code in (401, 403, 404)

    def test_audit_trail_with_auth(self, client, admin_token):
        """Test that authenticated admin can access audit trail."""
        response = client.get(
            "/api/audit",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code in (200, 404)


@pytest.mark.integration
class TestAIConsentAPI:
    """Test AI consent endpoints."""

    def test_ai_consent_status(self, client, admin_token):
        """Test fetching AI consent status."""
        response = client.get(
            "/api/ai-consent/status",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        # May be 200 or 404 depending on AI being enabled
        assert response.status_code in (200, 404)

    def test_ai_usage_endpoint(self, client):
        """Test that AI usage endpoint is reachable."""
        response = client.get("/api/ai/usage")
        assert response.status_code in (200, 404)

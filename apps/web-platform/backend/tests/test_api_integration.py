"""
Integration Tests for Doka AI DMS — Personal Local Edition
Tests API endpoints using the local authentication architecture.

The Personal Local Edition uses BOOTSTRAP_ADMIN_PASSWORD + local JWT tokens
(not PostgreSQL-backed users). Tests here patch runtime `settings` per-test
via `monkeypatch` so state is completely isolated from other test modules.
"""
from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.core.config import settings
from app.main import create_app

TEST_ADMIN_USERNAME = "admin"
TEST_ADMIN_PASSWORD = "test-admin-password-integration-123"


@pytest.fixture(autouse=True)
def local_auth_settings(monkeypatch, tmp_path):
    """Configure isolated Personal Local auth settings for each integration test."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "LOCAL_ADMIN_USERNAME", TEST_ADMIN_USERNAME)
    monkeypatch.setattr(settings, "BOOTSTRAP_ADMIN_PASSWORD", TEST_ADMIN_PASSWORD)
    monkeypatch.setattr(settings, "LOCAL_AUTH_STATE_PATH", tmp_path / "integration_auth.sqlite3")


@pytest.fixture
def client():
    """Create a fresh TestClient per test."""
    return TestClient(create_app(), raise_server_exceptions=False)


@pytest.fixture
def admin_token(client):
    """Obtain a valid admin access token via local auth."""
    response = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    assert response.status_code == 200, f"Login failed: {response.text}"
    data = response.json()
    assert "access_token" in data
    return data["access_token"]


@pytest.mark.integration
class TestAuthenticationAPI:
    """Test authentication API endpoints for Personal Local Edition."""

    def test_login_success(self, client):
        """Test successful login with correct admin credentials."""
        response = client.post(
            "/api/auth/login",
            json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        )
        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert "refresh_token" in data
        assert data["token_type"] == "bearer"

    def test_login_invalid_password(self, client):
        """Test login with wrong password returns 401."""
        response = client.post(
            "/api/auth/login",
            json={"username": TEST_ADMIN_USERNAME, "password": "completely-wrong-password"},
        )
        assert response.status_code == 401

    def test_login_wrong_username(self, client):
        """Test login with wrong username returns 401."""
        response = client.post(
            "/api/auth/login",
            json={"username": "notauser", "password": TEST_ADMIN_PASSWORD},
        )
        assert response.status_code == 401

    def test_login_empty_password(self, client):
        """Test login with empty password returns 401."""
        response = client.post(
            "/api/auth/login",
            json={"username": TEST_ADMIN_USERNAME, "password": ""},
        )
        assert response.status_code == 401

    def test_get_current_user(self, client, admin_token):
        """Test getting current authenticated local admin."""
        response = client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["username"] == TEST_ADMIN_USERNAME

    def test_token_refresh(self, client):
        """Test that a refresh token can obtain a new access token."""
        login_resp = client.post(
            "/api/auth/login",
            json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        )
        assert login_resp.status_code == 200
        refresh_token = login_resp.json()["refresh_token"]

        refresh_resp = client.post(
            "/api/auth/refresh",
            json={"refresh_token": refresh_token},
        )
        assert refresh_resp.status_code == 200
        data = refresh_resp.json()
        assert "access_token" in data
        assert "refresh_token" in data

    def test_token_refresh_invalid(self, client):
        """Test that an invalid refresh token is rejected."""
        response = client.post(
            "/api/auth/refresh",
            json={"refresh_token": "this.is.not.a.valid.token"},
        )
        assert response.status_code == 401

    def test_logout_invalidates_token(self, client):
        """Test that logout invalidates the access token for subsequent /me calls."""
        login_resp = client.post(
            "/api/auth/login",
            json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        )
        assert login_resp.status_code == 200
        tokens = login_resp.json()
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        logout_resp = client.post(
            "/api/auth/logout",
            headers=headers,
            json={"refresh_token": tokens["refresh_token"]},
        )
        assert logout_resp.status_code == 200

        me_after = client.get("/api/auth/me", headers=headers)
        assert me_after.status_code == 401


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
        assert response.status_code == 401

    def test_workspace_backups_requires_auth(self, client):
        """Test that backup listing requires authentication."""
        response = client.get("/api/workspace/backups")
        assert response.status_code == 401

    def test_workspace_imports_with_auth(self, client, admin_token):
        """Test that authenticated requests to workspace succeed."""
        response = client.get(
            "/api/workspace/imports",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        assert "imports" in response.json()

    def test_workspace_backups_with_auth(self, client, admin_token):
        """Test authenticated backup listing."""
        response = client.get(
            "/api/workspace/backups",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        assert "backups" in response.json()


@pytest.mark.integration
class TestAuditBoundaryAPI:
    """Test legacy DB-backed audit endpoints reject unauthenticated & local-session tokens."""

    def test_audit_trail_requires_auth(self, client):
        """Test that audit trail endpoint requires authentication."""
        response = client.get("/api/audit/logs")
        assert response.status_code == 401

    def test_audit_trail_rejects_local_token_boundary(self, client, admin_token):
        """Personal Local tokens cannot impersonate legacy DB User accounts."""
        response = client.get(
            "/api/audit/logs",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 401


@pytest.mark.integration
class TestAIConsentAPI:
    """Test AI consent & usage endpoints."""

    def test_ai_consent_requires_auth(self, client):
        """Test that AI consent requires authentication."""
        response = client.get("/api/ai/consent")
        assert response.status_code == 401

    def test_ai_consent_status_with_auth(self, client, admin_token):
        """Test fetching AI consent status for authenticated local admin."""
        response = client.get(
            "/api/ai/consent",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        assert "consents" in response.json()

    def test_ai_usage_endpoint(self, client):
        """Test that AI usage endpoint returns 200."""
        response = client.get("/api/ai/usage")
        assert response.status_code == 200

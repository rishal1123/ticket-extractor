"""
Unit tests for API endpoints.
"""

import os
import sys

# Add parent directory to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestHealthEndpoint:
    """Tests for health check endpoint."""

    def test_health_returns_200(self, client):
        """Test health endpoint returns 200."""
        response = client.get("/api/health")
        assert response.status_code == 200

    def test_health_returns_status(self, client):
        """Test health endpoint returns status field."""
        response = client.get("/api/health")
        data = response.json()

        assert 'status' in data
        assert data['status'] in ['healthy', 'degraded', 'unhealthy']

    def test_health_includes_checks(self, client):
        """Test health endpoint includes system checks."""
        response = client.get("/api/health")
        data = response.json()

        assert 'checks' in data
        assert 'database' in data['checks']


class TestStatsEndpoint:
    """Tests for stats endpoint."""

    def test_stats_returns_200(self, client):
        """Test stats endpoint returns 200."""
        response = client.get("/api/stats")
        assert response.status_code == 200

    def test_stats_returns_required_fields(self, client):
        """Test stats returns required fields."""
        response = client.get("/api/stats")
        data = response.json()

        required_fields = ['total', 'completed', 'by_portal', 'not_in_znuny']
        for field in required_fields:
            assert field in data


class TestTicketsEndpoint:
    """Tests for tickets endpoint."""

    def test_tickets_returns_200(self, client):
        """Test tickets endpoint returns 200."""
        response = client.get("/api/tickets")
        assert response.status_code == 200

    def test_tickets_returns_list(self, client):
        """Test tickets endpoint returns list structure."""
        response = client.get("/api/tickets")
        data = response.json()

        assert 'tickets' in data
        assert 'total' in data
        assert isinstance(data['tickets'], list)

    def test_tickets_pagination(self, client):
        """Test tickets endpoint pagination."""
        response = client.get("/api/tickets?page=1&page_size=10")
        assert response.status_code == 200

        data = response.json()
        assert len(data['tickets']) <= 10

    def test_tickets_filter_by_portal(self, client):
        """Test tickets filtering by portal."""
        response = client.get("/api/tickets?portal=dhiraagu")
        assert response.status_code == 200


class TestStaffEndpoint:
    """Tests for staff stats endpoint."""

    def test_staff_stats_returns_200(self, client):
        """Test staff stats returns 200."""
        response = client.get("/api/staff-stats")
        assert response.status_code == 200

    def test_staff_stats_detailed_returns_200(self, client):
        """Test detailed staff stats returns 200."""
        response = client.get("/api/staff-stats-detailed")
        assert response.status_code == 200

        data = response.json()
        assert 'stats' in data


class TestFieldVisitsEndpoint:
    """Tests for field visits endpoint."""

    def test_field_visits_returns_200(self, client):
        """Test field visits returns 200."""
        response = client.get("/api/field-visits")
        assert response.status_code == 200

    def test_field_visits_filter_by_status(self, client):
        """Test field visits filtering by status."""
        response = client.get("/api/field-visits?status=pending")
        assert response.status_code == 200


class TestAdminEndpoints:
    """Tests for admin endpoints."""

    def test_scheduler_status_returns_200(self, client):
        """Test scheduler status returns 200."""
        response = client.get("/api/admin/scheduler-status")
        assert response.status_code == 200

        data = response.json()
        assert 'running' in data

    def test_login_summary_returns_200(self, client):
        """Test login summary returns 200."""
        response = client.get("/api/admin/login-summary")
        assert response.status_code == 200

    def test_generate_staff_snapshots_returns_flattened_shape(self, client):
        """success_response's message must stay a string, with the data dict
        flattened into the response — not nested under 'message' as a dict."""
        response = client.post("/api/admin/generate-staff-snapshots")
        assert response.status_code == 200

        data = response.json()
        assert data["success"] is True
        assert isinstance(data["message"], str)
        assert "dates" in data
        assert "staff_rows" in data

    def test_staff_merge_preview_rejects_same_name(self, client):
        response = client.get("/api/admin/staff-merge-preview?source=Same&target=Same")
        assert response.status_code == 200
        assert response.json() == {"success": False, "message": "Source and target cannot be the same"}

    def test_staff_merge_preview_returns_preview_shape(self, client):
        response = client.get("/api/admin/staff-merge-preview?source=A&target=B")
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["preview"]["source"] == "A"
        assert data["preview"]["target"] == "B"

    def test_staff_merge_rejects_missing_fields(self, client):
        response = client.post("/api/admin/staff-merge", json={"source": "A"})
        assert response.status_code == 200
        assert response.json() == {"success": False, "message": "Both source and target names are required"}

    def test_staff_merge_executes_and_returns_result(self, client):
        response = client.post("/api/admin/staff-merge", json={"source": "A", "target": "B"})
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["message"] == "Merged 'A' into 'B'"
        assert "result" in data


class TestErrorHandling:
    """Tests for API error handling."""

    def test_invalid_ticket_id_returns_404(self, client):
        """Test invalid ticket ID returns 404."""
        response = client.get("/api/tickets/99999999")
        assert response.status_code == 404

    def test_invalid_endpoint_returns_404(self, client):
        """Test invalid endpoint returns 404."""
        response = client.get("/api/nonexistent")
        assert response.status_code == 404


class TestKioskPage:
    """The standalone wall-board page."""

    def test_kiosk_page_renders(self, client):
        response = client.get("/kiosk")
        assert response.status_code == 200
        assert "Waiting for Znuny" in response.text
        # Standalone: no navbar from base.html
        assert 'class="navbar' not in response.text

    def test_dashboard_links_to_kiosk(self, client):
        response = client.get("/")
        assert response.status_code == 200
        assert 'href="/kiosk"' in response.text


def test_apple_touch_icon_served_at_root(client):
    for path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
        r = client.get(path)
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/png"
        assert r.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_pages_link_png_apple_touch_icon(client):
    html = client.get("/").text
    assert 'rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png' in html
    assert 'name="apple-mobile-web-app-title"' in html

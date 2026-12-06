"""Hosting helpers: the panel page that shows which header holds the visitor's IP."""

PASSWORD = "test-admin-password"


def test_request_info_needs_a_logged_in_admin(make_client):
    client, _ = make_client(admin_password=PASSWORD, secret_key="k")
    assert client.get("/api/admin/request-info").status_code == 401


def test_request_info_shows_the_forwarding_headers_and_the_key_in_use(make_client):
    client, _ = make_client(admin_password=PASSWORD, secret_key="k", client_ip_header="cf-connecting-ip")
    client.post("/api/admin/login", json={"password": PASSWORD})

    info = client.get("/api/admin/request-info",
                      headers={"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": "198.51.100.1, 10.0.0.2"}).json()

    assert info["headers"]["cf-connecting-ip"] == "203.0.113.7"
    assert info["headers"]["x-forwarded-for"] == "198.51.100.1, 10.0.0.2"
    assert info["headers"]["true-client-ip"] is None
    assert info["client_ip_header"] == "cf-connecting-ip"
    assert info["visitor_key_used_for_limits"] == "203.0.113.7"


def test_an_empty_llm_provider_means_claude(monkeypatch):
    # Render can set a variable to an empty value; the app should still start.
    from app.config import Settings

    monkeypatch.setenv("LLM_PROVIDER", "")
    assert Settings.from_env().llm_provider == "claude"

"""Owner-only GBP OAuth flow: one-use state, encrypted grants, scope, tenant protection."""
from urllib.parse import urlparse, parse_qs

from cryptography.fernet import Fernet
import pytest
from sqlalchemy import select

from app.ingestion import ingest
from app.google_reviews import GoogleReviewAccessError
from app.models import GoogleConnection, GoogleOAuthAttempt, Location, Membership, Review
from .conftest import signup, csrf


@pytest.fixture
def approved(monkeypatch, client):
    import app.google_routes as routes
    org = signup(client)
    origin = "https://yorumpilot-web.onrender.com"
    callback = origin + f"/api/organizations/{org}/google/callback"
    monkeypatch.setenv("FRONTEND_URL", origin)
    monkeypatch.setenv("GOOGLE_BUSINESS_API_APPROVED", "true")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "synthetic.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "test-only-not-real")
    monkeypatch.setenv("GOOGLE_OAUTH_REDIRECT_URI", callback)
    monkeypatch.setenv("GOOGLE_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    return org, routes


def _start(client, org):
    response = client.post(f"/api/organizations/{org}/google/start",
                           headers=csrf(client))
    assert response.status_code == 200, response.text
    params = parse_qs(urlparse(response.json()["authorization_url"]).query)
    assert params["code_challenge_method"] == ["S256"]
    assert params["scope"] == ["https://www.googleapis.com/auth/business.manage"]
    assert params["access_type"] == ["offline"]
    assert params["redirect_uri"] == [
        f"https://yorumpilot-web.onrender.com/api/organizations/{org}/google/callback"]
    assert "client_secret" not in params
    return params["state"][0]


def test_google_oauth_not_enabled_without_external_approval(client):
    org = signup(client)
    response = client.post(f"/api/organizations/{org}/google/start",
                           headers=csrf(client))
    assert response.status_code == 503
    assert not response.text.find("token=") >= 0


def test_google_oauth_start_fails_closed_when_client_secret_is_missing(approved, client, monkeypatch):
    org, _ = approved
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET")

    response = client.post(f"/api/organizations/{org}/google/start", headers=csrf(client))

    assert response.status_code == 503
    with client.db_factory() as db:
        assert db.scalar(select(GoogleOAuthAttempt)) is None


def test_google_oauth_start_fails_closed_on_invalid_vault_key(approved, client, monkeypatch):
    org, _ = approved
    monkeypatch.setenv("GOOGLE_TOKEN_ENCRYPTION_KEY", "not-a-fernet-key")

    response = client.post(f"/api/organizations/{org}/google/start", headers=csrf(client))

    assert response.status_code == 503
    assert "encryption is not configured" in response.text
    with client.db_factory() as db:
        assert db.scalar(select(GoogleOAuthAttempt)) is None


def test_one_time_oauth_encrypted_refresh_and_safe_redirect(approved, client, monkeypatch):
    org, routes = approved
    assert client.post(f"/api/organizations/{org}/google/start").status_code == 403
    state = _start(client, org)
    called = []
    def exchange(data):
        called.append(data)
        return {"access_token": "access-secret",
                "refresh_token": "refresh-secret-not-real",
                "scope": "https://www.googleapis.com/auth/business.manage"}
    monkeypatch.setattr(routes, "_token_call", exchange)
    url = f"/api/organizations/{org}/google/callback"
    done = client.get(url, params={"state":state,"code":"test-auth-code"}, follow_redirects=False)
    assert done.status_code == 303
    assert "code=" not in done.headers["location"]
    assert "access-secret" not in done.text
    assert called[0]["grant_type"] == "authorization_code"
    assert len(called[0]["code_verifier"]) >= 43
    with client.db_factory() as db:
        grant = db.get(GoogleConnection, org)
        assert grant is not None
        assert "refresh-secret" not in grant.refresh_ciphertext
        assert grant.revoked_at is None
        assert db.scalar(select(GoogleOAuthAttempt)).used_at is not None
    again = client.get(url, params={"state":state,"code":"test-auth-code"})
    assert again.status_code == 409
    assert len(called) == 1


def test_denied_oauth_consumes_state_and_scope_is_required(approved, client, monkeypatch):
    org, routes = approved
    state = _start(client, org)
    url = f"/api/organizations/{org}/google/callback"
    assert client.get(url, params={"state":state,"error":"access_denied"}).status_code == 400
    assert client.get(url, params={"state":state,"code":"abc"}).status_code == 409
    other = _start(client, org)
    monkeypatch.setattr(routes, "_token_call",
                        lambda _: (_ for _ in ()).throw(__import__("fastapi").HTTPException(
                            403, "Required Google Business Profile scope was not granted")))
    assert client.get(url, params={"state":other,"code":"abc"}).status_code == 403
    with client.db_factory() as db:
        assert db.get(GoogleConnection, org) is None


def test_owner_scope_disconnect_and_tenant_isolation(approved, client, monkeypatch):
    org, routes = approved
    state = _start(client, org)
    monkeypatch.setattr(routes, "_token_call", lambda _: {
        "access_token": "access-token", "refresh_token": "refresh-token",
        "scope": "https://www.googleapis.com/auth/business.manage"})
    client.get(f"/api/organizations/{org}/google/callback",
               params={"state":state,"code":"code"},follow_redirects=False)
    class DummyClient:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def post(self, *args, **kwargs):
            class Reply:
                status_code = 200
            return Reply()
    monkeypatch.setattr(routes, "_http", lambda: DummyClient())
    assert client.get(f"/api/organizations/{org}/google/status").json()["connected"]
    status = client.post(f"/api/organizations/{org}/google/disconnect",
                         headers=csrf(client))
    assert status.status_code == 200
    assert not status.json()["connected"]
    with client.db_factory() as db:
        grant = db.get(GoogleConnection, org)
        assert grant.refresh_ciphertext == ""
        assert grant.revoked_at is not None


def test_demo_not_touched_and_no_unverified_location_mapping(approved, client, monkeypatch):
    org, routes = approved
    state = _start(client, org)
    monkeypatch.setattr(routes, "_token_call", lambda _: {
        "access_token": "access-token", "refresh_token": "refresh-token",
        "scope": "https://www.googleapis.com/auth/business.manage"})
    client.get(f"/api/organizations/{org}/google/callback",
               params={"state":state,"code":"test-code"},follow_redirects=False)
    monkeypatch.setattr(routes, "discover_accounts",
                        lambda token: [type("A", (), {"name":"accounts/1"})()])
    monkeypatch.setattr(routes, "discover_locations",
                        lambda token, account: [type("L", (), {
                            "name":"locations/2", "title":"Verified owner location",
                            "review_parent":"accounts/1/locations/2"})()])
    forbidden = client.post(f"/api/organizations/{org}/google/select-location",
                            json={"account_name":"accounts/1","location_name":"locations/999"},
                            headers=csrf(client))
    assert forbidden.status_code == 403
    ok = client.post(f"/api/organizations/{org}/google/select-location",
                     json={"account_name":"accounts/1","location_name":"locations/2"},
                     headers=csrf(client))
    assert ok.status_code == 200, ok.text
    location_id = ok.json()["location_id"]
    dup = client.post(f"/api/organizations/{org}/google/select-location",
                      json={"account_name":"accounts/1","location_name":"locations/2"},
                      headers=csrf(client))
    assert dup.status_code == 200 and dup.json()["location_id"] == location_id
    with client.db_factory() as db:
        entries = db.scalars(select(Location).where(Location.organization_id==org)).all()
        assert sum(location.is_demo for location in entries) == 1
        assert sum(not location.is_demo for location in entries) == 1


def test_revoked_refresh_token_is_removed_from_database(approved, client, monkeypatch):
    from fastapi import HTTPException
    org, routes = approved
    state = _start(client, org)
    monkeypatch.setattr(routes, "_token_call", lambda _: {
        "access_token":"synthetic", "refresh_token":"refresh-token-for-test",
        "scope":"https://www.googleapis.com/auth/business.manage"})
    callback = client.get(f"/api/organizations/{org}/google/callback",
                          params={"state":state,"code":"synthetic-code"}, follow_redirects=False)
    assert callback.status_code == 303

    def revoked(_):
        raise HTTPException(401, "Google authorization expired or revoked")
    monkeypatch.setattr(routes, "_token_call", revoked)
    response = client.get(f"/api/organizations/{org}/google/accounts")
    assert response.status_code == 401
    with client.db_factory() as db:
        conn = db.get(GoogleConnection,org)
        assert conn.refresh_ciphertext == ""
        assert conn.revoked_at is not None


def test_only_organization_owner_can_connect_google(approved, client):
    from app.models import Membership
    org, _ = approved
    with client.db_factory() as db:
        member = db.scalar(select(Membership).where(Membership.organization_id == org))
        member.role = "viewer"
        db.commit()
    response = client.post(f"/api/organizations/{org}/google/start",
                           headers=csrf(client))
    assert response.status_code == 404
    assert client.get(f"/api/organizations/{org}/google/status").status_code == 404


def test_real_review_cannot_be_simulated_as_google_publication(client):
    from app.ingestion import ingest
    from app.models import Review
    org=signup(client)
    with client.db_factory() as db:
        loc=db.scalar(select(Location).where(Location.organization_id==org))
        loc.is_demo=False
        loc.google_resource_name="accounts/100/locations/200"
        db.flush()
        review, _=ingest(db,org,loc.id,"review-safe-001","v1","Harika",5)
        review_id=review.id
        db.commit()
    base=f"/api/organizations/{org}/reviews/{review_id}"
    assert client.post(base+"/approve",headers=csrf(client)).status_code==200
    sent=client.post(base+"/publish",headers=csrf(client),
                     json={"confirm":True,"idempotency_key":"must-not-publish-real-001"})
    assert sent.status_code==409
    with client.db_factory() as db:
        saved=db.get(Review,review_id)
        assert saved.status=="approved"


def _connect_location(client, org, routes):
    with client.db_factory() as db:
        member = db.scalar(select(Membership).where(Membership.organization_id == org))
        location = db.scalar(select(Location).where(Location.organization_id == org))
        location.is_demo = False
        location.google_resource_name = "accounts/100/locations/200"
        db.add(GoogleConnection(
            organization_id=org, user_id=member.user_id,
            refresh_ciphertext=routes._vault().encrypt(b"synthetic-refresh-token").decode(),
        ))
        db.commit()
        return location.id


def _mock_google_access(routes, monkeypatch):
    monkeypatch.setattr(routes, "_token_call", lambda _: {
        "access_token": "synthetic-access-token",
        "scope": "https://www.googleapis.com/auth/business.manage",
    })
    monkeypatch.setattr(routes, "discover_accounts",
                        lambda _: [type("A", (), {"name": "accounts/100"})()])
    monkeypatch.setattr(routes, "discover_locations",
                        lambda *_: [type("L", (), {
                            "name": "locations/200", "title": "Verified location",
                            "review_parent": "accounts/100/locations/200",
                        })()])


def test_manual_google_sync_revalidates_owner_and_commits_review(approved, client, monkeypatch):
    org, routes = approved
    location_id = _connect_location(client, org, routes)
    _mock_google_access(routes, monkeypatch)

    def prepare(db, org_id, loc_id, token):
        _, created = ingest(db, org_id, loc_id, "manual-google-review", "rev-1", "Harika", 5)
        return {"read": 1, "drafts_created_or_refreshed": int(created),
                "google_replies_published": 0}

    monkeypatch.setattr(routes, "prepare_review_drafts", prepare)
    response = client.post(
        f"/api/organizations/{org}/google/sync/{location_id}", headers=csrf(client))

    assert response.status_code == 200, response.text
    assert response.json() == {"read": 1, "drafts_created_or_refreshed": 1,
                               "google_replies_published": 0}
    with client.db_factory() as db:
        review = db.scalar(select(Review).where(Review.external_id == "manual-google-review"))
        assert review is not None and review.location_id == location_id


def test_manual_google_sync_rolls_back_when_review_read_fails(approved, client, monkeypatch):
    org, routes = approved
    location_id = _connect_location(client, org, routes)
    _mock_google_access(routes, monkeypatch)

    def partial_then_fail(db, org_id, loc_id, token):
        ingest(db, org_id, loc_id, "must-rollback", "rev-1", "Harika", 5)
        raise GoogleReviewAccessError("Google review read transport unavailable")

    monkeypatch.setattr(routes, "prepare_review_drafts", partial_then_fail)
    response = client.post(
        f"/api/organizations/{org}/google/sync/{location_id}", headers=csrf(client))

    assert response.status_code == 424
    with client.db_factory() as db:
        assert db.scalar(select(Review).where(
            Review.organization_id == org, Review.external_id == "must-rollback")) is None


def test_full_owner_google_flow_is_read_only_and_offline(approved, client, monkeypatch):
    """Exercise consent through draft approval with every Google boundary mocked."""
    org, routes = approved
    token_requests = []

    def token_call(payload):
        token_requests.append(dict(payload))
        return {
            "access_token": "synthetic-access-token",
            "refresh_token": "synthetic-refresh-token",
            "scope": "https://www.googleapis.com/auth/business.manage",
        }

    monkeypatch.setattr(routes, "_token_call", token_call)
    state = _start(client, org)
    callback = client.get(
        f"/api/organizations/{org}/google/callback",
        params={"state": state, "code": "synthetic-code"},
        follow_redirects=False,
    )
    assert callback.status_code == 303

    monkeypatch.setattr(routes, "discover_accounts",
                        lambda _: [type("A", (), {"name": "accounts/100"})()])
    monkeypatch.setattr(routes, "discover_locations",
                        lambda *_: [type("L", (), {
                            "name": "locations/200", "title": "Verified test location",
                            "review_parent": "accounts/100/locations/200",
                        })()])
    accounts = client.get(f"/api/organizations/{org}/google/accounts")
    locations = client.get(f"/api/organizations/{org}/google/accounts/100/locations")
    assert accounts.status_code == locations.status_code == 200
    assert accounts.json() == {"accounts": [{"name": "accounts/100"}]}
    assert locations.json() == {"locations": [{"name": "locations/200",
                                                "title": "Verified test location"}]}

    selected = client.post(
        f"/api/organizations/{org}/google/select-location",
        json={"account_name": "accounts/100", "location_name": "locations/200"},
        headers=csrf(client),
    )
    assert selected.status_code == 200, selected.text
    location_id = selected.json()["location_id"]

    def prepare(db, org_id, loc_id, access_token):
        _, created = ingest(db, org_id, loc_id, "e2e-google-review", "rev-1", "Harika", 5)
        return {"read": 1, "drafts_created_or_refreshed": int(created),
                "google_replies_published": 0}

    monkeypatch.setattr(routes, "prepare_review_drafts", prepare)
    synced = client.post(f"/api/organizations/{org}/google/sync/{location_id}",
                         headers=csrf(client))
    assert synced.status_code == 200, synced.text
    assert synced.json()["google_replies_published"] == 0

    reviews = client.get(f"/api/organizations/{org}/reviews")
    real_review = next(item for item in reviews.json()
                       if item["source"] == "GOOGLE_BUSINESS_PROFILE"
                       and item["content"] == "Harika")
    assert real_review["source"] == "GOOGLE_BUSINESS_PROFILE"
    approved_reply = client.post(
        f"/api/organizations/{org}/reviews/{real_review['id']}/approve",
        headers=csrf(client),
    )
    assert approved_reply.status_code == 200
    publish = client.post(
        f"/api/organizations/{org}/reviews/{real_review['id']}/publish",
        headers=csrf(client),
        json={"confirm": True, "idempotency_key": "offline-google-e2e-key"},
    )
    assert publish.status_code == 409

    assert [item["grant_type"] for item in token_requests] == [
        "authorization_code", "refresh_token", "refresh_token",
        "refresh_token", "refresh_token"]
    with client.db_factory() as db:
        connection = db.get(GoogleConnection, org)
        assert connection is not None and connection.revoked_at is None
        assert "synthetic-refresh-token" not in connection.refresh_ciphertext
        saved = db.scalar(select(Review).where(Review.external_id == "e2e-google-review"))
        assert saved.status == "approved"

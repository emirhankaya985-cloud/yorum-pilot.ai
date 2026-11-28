"""Headless cron logic: DB-backed locks, owner-only reports and no blind resend."""
from datetime import datetime, timezone, timedelta
from sqlalchemy import select
from fastapi import HTTPException
from types import SimpleNamespace
import app.autonomous as autonomous
from app.autonomous import run_once, slot_key, next_nominal, daily_counts, record_org, digest_business_day
from app.ingestion import ingest
from app.models import (AutonomousRun, AutonomousDigest, AutonomousOrgRun,
                        AutonomousSyncBlock, GoogleConnection, Location,
                        Membership, Review)
from .conftest import signup
from .test_telegram_bot import activate, link


TIME = datetime(2026, 11, 2, 20, 59, tzinfo=timezone.utc)


def _connect_google(client, org, *, second_location=False):
    with client.db_factory() as db:
        member = db.scalar(select(Membership).where(Membership.organization_id == org))
        db.add(GoogleConnection(organization_id=org, user_id=member.user_id,
                                refresh_ciphertext="synthetic-ciphertext", updated_at=TIME))
        locations = db.scalars(select(Location).where(Location.organization_id == org)).all()
        location = locations[0]
        location.is_demo = False
        location.google_resource_name = "accounts/1/locations/2"
        if second_location:
            other = Location(organization_id=org, name="Second verified location",
                             google_resource_name="accounts/1/locations/3", is_demo=False)
            db.add(other)
        db.commit()
    return location.id


def _mock_google_owner(monkeypatch, resources):
    monkeypatch.setenv("GOOGLE_BUSINESS_API_APPROVED", "true")
    monkeypatch.setattr(autonomous, "_access", lambda db, conn, org_id: "synthetic-access-token")
    monkeypatch.setattr(autonomous, "discover_accounts",
                        lambda token: [SimpleNamespace(name="accounts/1")])
    monkeypatch.setattr(autonomous, "discover_locations",
                        lambda token, account: [SimpleNamespace(review_parent=r) for r in resources])


def test_google_sync_imports_verified_reviews_and_clears_stale_grant_block(client, monkeypatch):
    org = signup(client)
    location_id = _connect_google(client, org)
    _mock_google_owner(monkeypatch, ["accounts/1/locations/2"])
    with client.db_factory() as db:
        db.add(AutonomousSyncBlock(organization_id=org,
                                   grant_version="older-grant-version",
                                   reason_code="GOOGLE_PERMISSION_REVOKED"))
        db.commit()

    def prepare(db, org_id, loc_id, token):
        _, created = ingest(db, org_id, loc_id, "google-review-1", "revision-1", "Harika", 5)
        return {"read": 1, "drafts_created_or_refreshed": int(created)}

    monkeypatch.setattr(autonomous, "prepare_review_drafts", prepare)
    counts, status, code = autonomous.google_sync(client.db_factory, "sync:success")

    assert (counts, status, code) == ({"read": 1, "new": 1, "updated": 0}, "success", None)
    with client.db_factory() as db:
        assert db.get(AutonomousSyncBlock, org) is None
        row = db.get(AutonomousOrgRun, f"sync:success:{org}")
        assert (row.status, row.read_count, row.new_count, row.updated_count) == ("success", 1, 1, 0)
        review = db.scalar(select(Review).where(Review.organization_id == org))
        assert review is not None and review.location_id == location_id


def test_google_sync_persists_permission_denial_and_skips_unchanged_grant(client, monkeypatch):
    org = signup(client)
    _connect_google(client, org)
    _mock_google_owner(monkeypatch, ["accounts/1/locations/2"])
    attempts = []

    def denied(*_):
        attempts.append(1)
        raise HTTPException(403, "owner permission removed")

    monkeypatch.setattr(autonomous, "_access", denied)
    first = autonomous.google_sync(client.db_factory, "sync:denied-1")
    second = autonomous.google_sync(client.db_factory, "sync:denied-2")

    assert first == ({"read": 0, "new": 0, "updated": 0}, "blocked", "GOOGLE_PERMISSION_REVOKED")
    assert second == first
    assert attempts == [1]
    with client.db_factory() as db:
        block = db.get(AutonomousSyncBlock, org)
        assert block.reason_code == "GOOGLE_PERMISSION_REVOKED"
        assert db.get(AutonomousOrgRun, f"sync:denied-2:{org}").status == "blocked"


def test_google_sync_classifies_quota_without_permanently_blocking_grant(client, monkeypatch):
    org = signup(client)
    _connect_google(client, org)
    _mock_google_owner(monkeypatch, ["accounts/1/locations/2"])

    def quota(_token):
        raise autonomous.GoogleReviewAccessError("Google review read rejected (HTTP 429)")

    monkeypatch.setattr(autonomous, "discover_accounts", quota)
    result = autonomous.google_sync(client.db_factory, "sync:quota")

    assert result == ({"read": 0, "new": 0, "updated": 0}, "blocked", "GOOGLE_QUOTA_LIMIT")
    with client.db_factory() as db:
        assert db.get(AutonomousSyncBlock, org) is None
        assert db.get(AutonomousOrgRun, f"sync:quota:{org}").error_code == "GOOGLE_QUOTA_LIMIT"


def test_google_sync_rolls_back_all_locations_when_a_later_read_fails(client, monkeypatch):
    org = signup(client)
    first_location_id = _connect_google(client, org, second_location=True)
    resources = ["accounts/1/locations/2", "accounts/1/locations/3"]
    _mock_google_owner(monkeypatch, resources)
    calls = []

    def prepare(db, org_id, loc_id, token):
        calls.append(loc_id)
        if len(calls) == 1:
            ingest(db, org_id, loc_id, "partial-review", "revision-1", "Harika", 5)
            return {"read": 1, "drafts_created_or_refreshed": 1}
        raise autonomous.GoogleReviewAccessError("Google review read transport unavailable")

    monkeypatch.setattr(autonomous, "prepare_review_drafts", prepare)
    result = autonomous.google_sync(client.db_factory, "sync:partial")

    assert result == ({"read": 0, "new": 0, "updated": 0}, "blocked", "GOOGLE_PROVIDER_UNAVAILABLE")
    assert len(calls) == 2 and first_location_id in calls
    with client.db_factory() as db:
        assert db.scalar(select(Review).where(
            Review.organization_id == org, Review.external_id == "partial-review")) is None
        row = db.get(AutonomousOrgRun, f"sync:partial:{org}")
        assert row.status == "blocked" and row.error_code == "GOOGLE_PROVIDER_UNAVAILABLE"


def test_hourly_sync_ledger_survives_new_sessions_and_deduplicates(client):
    calls = []
    def sync(_):
        calls.append(1)
        return {"read": 4, "new": 2, "updated": 1}, "success", None
    first = run_once("sync", now=TIME, factory=client.db_factory, syncer=sync)
    second = run_once("sync", now=TIME, factory=client.db_factory, syncer=sync)
    assert first["status"] == "success"
    assert second["status"] == "already_claimed"
    assert len(calls) == 1
    with client.db_factory() as db:
        run = db.get(AutonomousRun, slot_key("sync", TIME))
        assert run.status == "success" and run.new_count == 2
    tomorrow = run_once("sync", now=TIME + timedelta(hours=1),
                        factory=client.db_factory, syncer=sync)
    assert tomorrow["status"] == "success" and len(calls) == 2


def test_disabled_google_api_has_persistent_sanitized_block(client, monkeypatch):
    monkeypatch.delenv("GOOGLE_BUSINESS_API_APPROVED", raising=False)
    result = run_once("sync", now=TIME, factory=client.db_factory)
    assert result["status"] == "blocked"
    assert result["error_code"] == "GBP_API_APPROVAL_MISSING"
    assert run_once("sync", now=TIME, factory=client.db_factory)["status"] == "already_claimed"


def test_transient_failure_is_limited_and_no_raw_exception_in_status(client):
    def explode(_):
        raise RuntimeError("sensitive provider details must not reach output")
    for _ in range(3):
        answer = run_once("sync", now=TIME, factory=client.db_factory, syncer=explode)
        assert answer.get("error_code") == "UNEXPECTED_AUTOMATION_ERROR"
        assert "sensitive" not in str(answer)
    assert run_once("sync", now=TIME, factory=client.db_factory,
                    syncer=explode)["status"] == "already_claimed"


def test_nominal_turkey_times_dont_claim_exact_dispatch(client):
    values = next_nominal(datetime(2026, 11, 2, 19, 20, tzinfo=timezone.utc))
    assert values["digest"].startswith("2026-11-02T23:59")
    assert "+03:00" in values["digest"]
    assert values["sync"].startswith("2026-11-02T23:17")


def test_daily_digest_uses_private_confirmed_chat_and_one_receipt(client, monkeypatch):
    sent = activate(monkeypatch)
    org = signup(client)
    link(client, org, sent, update_id=81001)
    delivered = []
    async def send(method, payload):
        delivered.append((method, payload))
        return {"message_id": 321}
    first = run_once("digest", now=TIME, factory=client.db_factory, sender=send)
    second = run_once("digest", now=TIME, factory=client.db_factory, sender=send)
    assert first["status"] == "success"
    assert second["status"] == "already_claimed"
    assert len(delivered) == 1 and delivered[0][0] == "sendMessage"
    message = delivered[0][1]["text"]
    assert "Yeni yorum: 0" in message and "Son başarılı senkronizasyon" in message
    assert "DEMO" not in message
    assert "SiteNöbet:" in message and "doğrulanmış site verisi bağlı değil" in message
    with client.db_factory() as db:
        rows = db.scalars(select(AutonomousDigest)).all()
        assert len(rows) == 1 and rows[0].receipt_id == 321 and rows[0].status == "sent"


def test_ambiguous_telegram_send_never_replays(client, monkeypatch):
    sent = activate(monkeypatch)
    org = signup(client)
    link(client, org, sent, update_id=81002)
    calls = []
    async def flaky(method, payload):
        calls.append(1)
        raise RuntimeError("provider may have accepted")
    result = run_once("digest", now=TIME, factory=client.db_factory, sender=flaky)
    assert result["status"] == "partial"
    assert result["error_code"] == "TELEGRAM_DELIVERY_UNCERTAIN"
    assert run_once("digest", now=TIME, factory=client.db_factory, sender=flaky)["status"] == "already_claimed"
    assert len(calls) == 1
    with client.db_factory() as db:
        row = db.scalar(select(AutonomousDigest))
        assert row.status == "unknown" and row.receipt_id is None


def test_unlinked_or_demoted_owner_receives_no_report(client, monkeypatch):
    org = signup(client)
    delivery = []
    async def mock_sender(*_):
        delivery.append(1)
        return {"message_id": 99}
    result = run_once("digest", now=TIME, factory=client.db_factory, sender=mock_sender)
    assert result["error_code"] == "TELEGRAM_OWNER_NOT_LINKED"
    sent = activate(monkeypatch)
    link(client, org, sent, update_id=81003)
    with client.db_factory() as db:
        member = db.scalar(select(Membership).where(Membership.organization_id == org))
        member.role = "viewer"
        db.commit()
    future = run_once("digest", now=TIME + timedelta(days=1),
                      factory=client.db_factory, sender=mock_sender)
    assert future["status"] == "blocked"
    assert not delivery


def test_daily_metrics_are_strictly_org_scoped(client):
    first = signup(client)
    client.cookies.clear()
    second = signup(client, "other-autonomy@example.com", "Other org")
    with client.db_factory() as db:
        record_org(db, "sync:2026110220", first, "success",
                   {"read": 3, "new": 2, "updated": 1})
        record_org(db, "sync:2026110220", second, "success",
                   {"read": 10, "new": 9, "updated": 1})
    with client.db_factory() as db:
        for row in db.scalars(select(AutonomousOrgRun)).all():
            row.finished_at = TIME - timedelta(minutes=1)
        db.commit()
    with client.db_factory() as db:
        one = daily_counts(db, TIME, first)
        two = daily_counts(db, TIME, second)
    assert one["new"] == 2 and one["updated"] == 1
    assert two["new"] == 9 and two["updated"] == 1
    assert one["new"] != two["new"]



def test_delayed_daily_schedule_uses_yesterdays_slot_and_real_lease(client):
    """GitHub may execute a 23:59 scheduled run after local midnight."""
    late = datetime(2026, 11, 3, 21, 21, tzinfo=timezone.utc)
    anchor = digest_business_day(late)
    assert slot_key("digest", anchor) == "digest:20261103"
    assert slot_key("digest", late) == "digest:20261104"
    assert digest_business_day(datetime(2026, 11, 3, 21, 59, tzinfo=timezone.utc)) == anchor

    signup(client)
    calls = []
    async def sender(method, payload):
        calls.append(1)
        return {"message_id": 991}
    # With no paired owner, only a failed/blocked durable digest slot is made.
    result = run_once("digest", now=late, factory=client.db_factory, sender=sender)
    assert result["status"] == "blocked"
    with client.db_factory() as db:
        row = db.get(AutonomousRun, "digest:20261103")
        assert row.status == "blocked"
        assert row.lease_until is None
        assert row.started_at == late or row.started_at.replace(tzinfo=timezone.utc) == late
    assert not calls


def test_same_slot_organization_write_is_idempotent(client):
    org = signup(client)
    with client.db_factory() as db:
        record_org(db, "sync:repeat", org, "failed",
                   {"read": 0, "new": 0, "updated": 0}, "GOOGLE_PROVIDER_UNAVAILABLE")
        record_org(db, "sync:repeat", org, "success",
                   {"read": 2, "new": 1, "updated": 1})
    with client.db_factory() as db:
        rows = db.scalars(select(AutonomousOrgRun).where(
            AutonomousOrgRun.organization_id == org)).all()
        assert len(rows) == 1
        assert rows[0].status == "success"
        assert rows[0].new_count == 1
        assert rows[0].error_code is None

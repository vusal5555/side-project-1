"""Integration tests for hotel filter, property ACLs, and organization isolation.

The real FastAPI routes and PostgreSQL queries run. Clerk user context and AI
extraction are deterministic test doubles. This does NOT test JWT signatures.
All database changes roll back after each test; require hotel_inquiry_test.
"""

import importlib.util
import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from side_project_v1.app import auth as auth_module
from side_project_v1.app import main as main_module
from side_project_v1.app.db.models import (
    Base,
    Enquiry,
    Hotel,
    HotelStaffAccess,
    Reservation,
)
from side_project_v1.app.db.session import get_db
from side_project_v1.app.schemas.reservation import RoomBooking, RoomPeriod

worker_path = Path(__file__).resolve().parents[1] / "scripts" / "gmail_worker.py"

spec = importlib.util.spec_from_file_location("gmail_worker_under_test", worker_path)
gmail_worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gmail_worker)


@pytest.fixture
def scenario(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL", "")
    if not url or make_url(url).database != "hotel_inquiry_test":
        pytest.fail(
            "Set TEST_DATABASE_URL to the dedicated 'hotel_inquiry_test' database"
        )

    engine = create_engine(url)
    Base.metadata.create_all(engine)
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    app = main_module.app
    old_overrides = app.dependency_overrides.copy()

    actor = {"user_id": "user_alpha_admin", "org_id": "org_alpha", "is_admin": True}

    def get_session():
        yield session

    def org_user():
        return auth_module.OrganizationUser(**actor)

    def org_admin():
        if not actor["is_admin"]:
            raise HTTPException(403, "Organization admin required")
        return actor["org_id"]

    app.dependency_overrides[get_db] = get_session
    app.dependency_overrides[auth_module.require_user] = lambda: actor["user_id"]
    app.dependency_overrides[auth_module.require_organization_user] = org_user
    app.dependency_overrides[auth_module.require_org_admin] = org_admin

    def fake_extract(email: str, email_date: date) -> RoomBooking:
        return RoomBooking(
            reservations=[
                RoomPeriod(
                    arrival_date=date(2026, 12, 10),
                    departure_date=date(2026, 12, 12),
                    num_rooms=1,
                    num_adults=2,
                    num_children=None,
                    children_ages=[],
                    room_type="double",
                )
            ]
        )

    monkeypatch.setattr(main_module, "extract_room_bookings", fake_extract)

    class FakeClerk:
        def __init__(self, **kwargs):
            self.organization_memberships = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def list(self, *, organization_id, user_id, limit):
            assert limit == 1
            target = user_id[0]
            member = organization_id == "org_alpha" and target == "user_alpha_employee"
            return SimpleNamespace(
                data=[SimpleNamespace(public_user_data=SimpleNamespace(user_id=target))]
                if member
                else []
            )

    monkeypatch.setattr(main_module, "Clerk", FakeClerk)
    monkeypatch.setenv("CLERK_SECRET_KEY", "test-only-not-a-real-key")

    try:
        hotels = {
            "a1": Hotel(name="Alpha First", clerk_organization_id="org_alpha"),
            "a2": Hotel(name="Alpha Second", clerk_organization_id="org_alpha"),
            "b1": Hotel(name="Beta Only", clerk_organization_id="org_beta"),
        }
        session.add_all(hotels.values())
        session.flush()
        session.add(
            HotelStaffAccess(
                hotel_id=hotels["a1"].id,
                clerk_user_id="user_alpha_employee",
            )
        )
        session.flush()

        with TestClient(app) as client:
            enquiry_ids = {}
            for key, org_id in (
                ("a1", "org_alpha"),
                ("a2", "org_alpha"),
                ("b1", "org_beta"),
            ):
                actor["org_id"] = org_id
                response = client.post(
                    "/api/v1/enquiries",
                    json={
                        "email": f"Booking enquiry for {key}",
                        "email_date": "2026-11-30",
                        "hotel_id": hotels[key].id,
                    },
                )
                assert response.status_code == 201, response.text
                enquiry_ids[key] = response.json()["id"]
            actor.update(org_id="org_alpha", user_id="user_alpha_admin", is_admin=True)
            reservation = session.scalar(
                select(Reservation).where(Reservation.enquiry_id == enquiry_ids["a2"])
            )
            assert reservation is not None
            yield {
                "client": client,
                "actor": actor,
                "hotels": {key: hotel.id for key, hotel in hotels.items()},
                "enquiries": enquiry_ids,
                "reservation_id": reservation.id,
                "db": session,
            }
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(old_overrides)
        session.close()
        transaction.rollback()
        connection.close()
        engine.dispose()


def as_employee(scenario):
    scenario["actor"].update(
        org_id="org_alpha",
        user_id="user_alpha_employee",
        is_admin=False,
    )


def test_admin_can_filter_by_owned_hotel_only(scenario):
    client = scenario["client"]
    hotels, ids = scenario["hotels"], scenario["enquiries"]

    all_rows = client.get("/api/v1/enquiries")
    assert all_rows.status_code == 200
    assert {row["id"] for row in all_rows.json()} == {ids["a1"], ids["a2"]}

    a2_rows = client.get("/api/v1/enquiries", params={"hotel_id": hotels["a2"]})
    assert a2_rows.status_code == 200, a2_rows.text
    assert [(row["id"], row["hotel_id"]) for row in a2_rows.json()] == [
        (ids["a2"], hotels["a2"])
    ]

    blocked = client.get("/api/v1/enquiries", params={"hotel_id": hotels["b1"]})
    assert blocked.status_code == 404
    assert client.get("/api/v1/enquiries?hotel_id=-1").status_code == 422
    assert client.get("/api/v1/enquiries?hotel_id=abc").status_code == 422


def test_employee_only_sees_and_filters_assigned_hotel(scenario):
    as_employee(scenario)
    client = scenario["client"]
    hotels, ids = scenario["hotels"], scenario["enquiries"]

    available = client.get("/api/v1/hotels")
    assert available.status_code == 200
    assert {h["id"] for h in available.json()} == {hotels["a1"]}

    all_rows = client.get("/api/v1/enquiries")
    assert all_rows.status_code == 200
    assert {r["id"] for r in all_rows.json()} == {ids["a1"]}

    own = client.get("/api/v1/enquiries", params={"hotel_id": hotels["a1"]})
    assert own.status_code == 200
    assert [row["id"] for row in own.json()] == [ids["a1"]]

    for denied in (hotels["a2"], hotels["b1"]):
        assert (
            client.get("/api/v1/enquiries", params={"hotel_id": denied}).status_code
            == 404
        )


def test_employee_cannot_create_read_modify_or_delete_other_hotels_enquiries(scenario):
    as_employee(scenario)
    client = scenario["client"]
    hotels, ids = scenario["hotels"], scenario["enquiries"]
    reservation_id = scenario["reservation_id"]
    payload = {"email": "Unauthorized", "email_date": "2026-11-30"}

    assert (
        client.post(
            "/api/v1/enquiries",
            json={
                **payload,
                "hotel_id": hotels["a1"],
            },
        ).status_code
        == 201
    )
    for denied in (hotels["a2"], hotels["b1"]):
        assert (
            client.post(
                "/api/v1/enquiries",
                json={
                    **payload,
                    "hotel_id": denied,
                },
            ).status_code
            == 404
        )
    assert client.get(f"/api/v1/enquiries/{ids['a2']}").status_code == 404
    assert (
        client.patch(
            f"/api/v1/reservations/{reservation_id}",
            json={
                "num_adults": 7,
            },
        ).status_code
        == 404
    )
    assert client.post(f"/api/v1/enquiries/{ids['a2']}/approve").status_code == 404
    assert client.delete(f"/api/v1/enquiries/{ids['a2']}").status_code == 404

    enquiry = scenario["db"].get(Enquiry, ids["a2"])
    reservation = scenario["db"].get(Reservation, reservation_id)
    scenario["db"].refresh(enquiry)
    scenario["db"].refresh(reservation)
    assert enquiry.status == "needs_review"
    assert reservation.num_adults == 2


def test_employee_cannot_perform_admin_only_operations(scenario):
    as_employee(scenario)
    client = scenario["client"]
    hotel_id = scenario["hotels"]["a1"]
    assert (
        client.post("/api/v1/hotels", json={"name": "Not allowed"}).status_code == 403
    )
    assert (
        client.post("/api/v1/hotels/bulk", json={"names": ["Not allowed"]}).status_code
        == 403
    )
    assert client.delete(f"/api/v1/hotels/{hotel_id}").status_code == 403
    assert (
        client.get(
            "/api/v1/hotel-access", params={"clerk_user_id": "user_alpha_employee"}
        ).status_code
        == 403
    )
    assert (
        client.put(
            "/api/v1/staff/user_alpha_employee/hotels",
            json={"hotel_ids": [scenario["hotels"]["a2"]]},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/hotels/{hotel_id}/staff",
            json={"clerk_user_id": "user_alpha_employee"},
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/v1/hotels/{hotel_id}/staff/user_alpha_employee"
        ).status_code
        == 403
    )


def test_admin_cannot_assign_foreign_hotel_and_can_revoke_access(scenario):
    client = scenario["client"]
    hotels = scenario["hotels"]

    invalid = client.put(
        "/api/v1/staff/user_alpha_employee/hotels",
        json={
            "hotel_ids": [hotels["a1"], hotels["b1"]],
        },
    )
    assert invalid.status_code == 404

    before = client.get(
        "/api/v1/hotel-access", params={"clerk_user_id": "user_alpha_employee"}
    )
    assert before.status_code == 200
    assert set(before.json()["hotel_ids"]) == {hotels["a1"]}

    ok = client.put(
        "/api/v1/staff/user_alpha_employee/hotels",
        json={
            "hotel_ids": [hotels["a2"]],
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["hotel_ids"] == [hotels["a2"]]

    as_employee(scenario)
    visible = client.get("/api/v1/hotels")
    assert {h["id"] for h in visible.json()} == {hotels["a2"]}
    assert (
        client.get("/api/v1/enquiries", params={"hotel_id": hotels["a1"]}).status_code
        == 404
    )


def test_organizations_cannot_access_each_others_data(scenario):
    client = scenario["client"]
    hotels, ids = scenario["hotels"], scenario["enquiries"]
    # Admin of Beta is not authorized to access Alpha, even if they know IDs.
    scenario["actor"].update(
        org_id="org_beta", user_id="user_beta_admin", is_admin=True
    )
    own = client.get("/api/v1/enquiries")
    assert own.status_code == 200
    assert {e["id"] for e in own.json()} == {ids["b1"]}
    assert (
        client.get("/api/v1/enquiries", params={"hotel_id": hotels["a1"]}).status_code
        == 404
    )
    assert client.get(f"/api/v1/enquiries/{ids['a1']}").status_code == 404
    assert client.delete(f"/api/v1/enquiries/{ids['a1']}").status_code == 404
    assert client.post(f"/api/v1/enquiries/{ids['a1']}/approve").status_code == 404
    assert (
        client.post(
            "/api/v1/enquiries",
            json={
                "email": "No access",
                "email_date": "2026-11-30",
                "hotel_id": hotels["a1"],
            },
        ).status_code
        == 404
    )
    assert client.delete(f"/api/v1/hotels/{hotels['a1']}").status_code == 404


def test_admin_cannot_assign_nonmember_or_modify_foreign_hotel_staff(scenario):
    client = scenario["client"]
    hotels = scenario["hotels"]
    # Clerk membership validation must reject an arbitrary user ID.
    assert (
        client.put(
            "/api/v1/staff/user_outsider/hotels", json={"hotel_ids": [hotels["a1"]]}
        ).status_code
        == 403
    )
    # An admin of Alpha still cannot change Beta's hotel staff assignments.
    assert (
        client.post(
            f"/api/v1/hotels/{hotels['b1']}/staff",
            json={"clerk_user_id": "user_alpha_employee"},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/api/v1/hotels/{hotels['b1']}/staff/user_alpha_employee"
        ).status_code
        == 404
    )


def test_gmail_connection_permissions(scenario, monkeypatch):
    client = scenario["client"]
    actor = scenario["actor"]
    hotels = scenario["hotels"]

    # Configure test-only Google OAuth values
    monkeypatch.setenv(
        "GOOGLE_CLIENT_ID",
        "test-google-client-id",
    )
    monkeypatch.setenv(
        "GOOGLE_REDIRECT_URI",
        "http://localhost:3000/api/v1/auth/google/callback",
    )

    # 1. Admin connects Gmail to their own hotel
    response = client.get(
        f"/api/v1/hotels/{hotels['a1']}/gmail/connect",
        follow_redirects=False,
    )

    assert response.status_code in (302, 307)
    assert response.headers["location"].startswith("https://accounts.google.com/")
    assert response.cookies.get("gmail_oauth_state")

    # 2. Employee cannot connect Gmail
    actor.update(
        org_id="org_alpha",
        user_id="user_alpha_employee",
        is_admin=False,
    )

    response = client.get(
        f"/api/v1/hotels/{hotels['a1']}/gmail/connect",
        follow_redirects=False,
    )

    assert response.status_code == 403

    # 3. Admin cannot connect Gmail to another organization's hotel
    actor.update(
        org_id="org_alpha",
        user_id="user_alpha_admin",
        is_admin=True,
    )

    response = client.get(
        f"/api/v1/hotels/{hotels['b1']}/gmail/connect",
        follow_redirects=False,
    )

    assert response.status_code == 404


def test_gmail_oauth_callback_rejects_invalid_expired_and_reused_state(
    scenario,
):
    import hashlib
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from sqlalchemy import select

    from side_project_v1.app.db.models import GmailOAuthState

    client = scenario["client"]
    db = scenario["db"]
    hotel_id = scenario["hotels"]["a1"]

    callback_url = "/api/v1/auth/google/callback"

    # 1. Reject an unknown OAuth state
    unknown_state = uuid4().hex

    client.cookies.set(
        "gmail_oauth_state",
        unknown_state,
        path=callback_url,
    )

    response = client.get(
        callback_url,
        params={"code": "fake-code", "state": unknown_state},
    )

    assert response.status_code == 400
    assert "Invalid OAuth state" in response.text

    # 2. Create an expired OAuth state
    expired_state = uuid4().hex
    state_hash = hashlib.sha256(expired_state.encode()).hexdigest()

    db.add(
        GmailOAuthState(
            state_hash=state_hash,
            hotel_id=hotel_id,
            clerk_org_id="org_alpha",
            clerk_user_id="user_alpha_admin",
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
    )
    db.flush()

    client.cookies.set(
        "gmail_oauth_state",
        expired_state,
        path=callback_url,
    )

    response = client.get(
        callback_url,
        params={"code": "fake-code", "state": expired_state},
    )

    assert response.status_code == 400
    assert "OAuth state expired" in response.text

    # 3. The expired state must also be consumed
    saved_state = db.scalar(
        select(GmailOAuthState).where(GmailOAuthState.state_hash == state_hash)
    )

    assert saved_state is None

    # 4. Reusing that state must fail
    response = client.get(
        callback_url,
        params={"code": "fake-code", "state": expired_state},
    )

    assert response.status_code == 400
    assert "Invalid OAuth state" in response.text


def test_gmail_oauth_callback_rejects_invalid_expired_and_reused_state(
    scenario,
):
    import hashlib
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from sqlalchemy import select

    from side_project_v1.app.db.models import GmailOAuthState

    client = scenario["client"]
    db = scenario["db"]
    hotel_id = scenario["hotels"]["a1"]

    callback_url = "/api/v1/auth/google/callback"

    # 1. Reject an unknown OAuth state
    unknown_state = uuid4().hex

    client.cookies.set(
        "gmail_oauth_state",
        unknown_state,
        path=callback_url,
    )

    response = client.get(
        callback_url,
        params={"code": "fake-code", "state": unknown_state},
    )

    assert response.status_code == 400
    assert "Invalid OAuth state" in response.text

    # 2. Create an expired OAuth state
    expired_state = uuid4().hex
    state_hash = hashlib.sha256(expired_state.encode()).hexdigest()

    db.add(
        GmailOAuthState(
            state_hash=state_hash,
            hotel_id=hotel_id,
            clerk_org_id="org_alpha",
            clerk_user_id="user_alpha_admin",
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
    )
    db.flush()

    client.cookies.set(
        "gmail_oauth_state",
        expired_state,
        path=callback_url,
    )

    response = client.get(
        callback_url,
        params={"code": "fake-code", "state": expired_state},
    )

    assert response.status_code == 400
    assert "OAuth state expired" in response.text

    # 3. The expired state must also be consumed
    saved_state = db.scalar(
        select(GmailOAuthState).where(GmailOAuthState.state_hash == state_hash)
    )

    assert saved_state is None

    # 4. Reusing that state must fail
    response = client.get(
        callback_url,
        params={"code": "fake-code", "state": expired_state},
    )

    assert response.status_code == 400
    assert "Invalid OAuth state" in response.text


def test_gmail_callback_allows_valid_admin(scenario, monkeypatch):
    import hashlib
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    from sqlalchemy import select

    from side_project_v1.app.db.models import (
        GmailConnection,
        GmailOAuthState,
    )

    client = scenario["client"]
    db = scenario["db"]
    hotel_id = scenario["hotels"]["a1"]

    # 1. Create valid OAuth state
    state = uuid4().hex
    state_hash = hashlib.sha256(state.encode()).hexdigest()

    db.add(
        GmailOAuthState(
            state_hash=state_hash,
            hotel_id=hotel_id,
            clerk_org_id="org_alpha",
            clerk_user_id="user_alpha_admin",
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
    )
    db.flush()

    # 2. Simulate Clerk confirming an active administrator
    class FakeClerk:
        def __init__(self, **kwargs):
            self.organization_memberships = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def list(self, *, organization_id, user_id, limit):
            assert organization_id == "org_alpha"
            assert user_id == ["user_alpha_admin"]

            return SimpleNamespace(
                data=[
                    SimpleNamespace(
                        public_user_data=SimpleNamespace(user_id="user_alpha_admin"),
                        role="org:admin",
                    )
                ]
            )

    monkeypatch.setattr(main_module, "Clerk", FakeClerk)

    # 3. Mock Google APIs — no real Google requests
    monkeypatch.setattr(
        main_module,
        "exchange_google_code",
        lambda code: {
            "access_token": "fake-access-token",
            "refresh_token": "fake-refresh-token",
        },
    )

    monkeypatch.setattr(
        main_module,
        "get_gmail_address",
        lambda token: "test-hotel@gmail.com",
    )

    monkeypatch.setattr(
        main_module,
        "encrypt_refresh_token",
        lambda token: "encrypted-test-token",
    )

    # 4. Complete OAuth callback
    callback_url = "/api/v1/auth/google/callback"

    client.cookies.set(
        "gmail_oauth_state",
        state,
        path=callback_url,
    )

    response = client.get(
        callback_url,
        params={"code": "fake-code", "state": state},
    )

    # 5. Verify success
    assert response.status_code == 200, response.text
    assert response.json()["gmail_address"] == "test-hotel@gmail.com"

    # 6. Verify Gmail connection was stored
    connection = db.scalar(
        select(GmailConnection).where(GmailConnection.hotel_id == hotel_id)
    )

    assert connection is not None
    assert connection.gmail_address == "test-hotel@gmail.com"
    assert connection.encrypted_refresh_token == "encrypted-test-token"

    # 7. Verify OAuth state was consumed
    remaining_state = db.scalar(
        select(GmailOAuthState).where(GmailOAuthState.state_hash == state_hash)
    )

    assert remaining_state is None


def test_gmail_disconnect_permissions(scenario, monkeypatch):
    from cryptography.fernet import Fernet
    from sqlalchemy import select

    from side_project_v1.app.db.models import GmailConnection

    client = scenario["client"]
    actor = scenario["actor"]
    hotels = scenario["hotels"]
    db = scenario["db"]

    # Create encrypted test credentials
    key = Fernet.generate_key()
    monkeypatch.setenv(
        "GMAIL_TOKEN_ENCRYPTION_KEY",
        key.decode(),
    )

    encrypted_token = Fernet(key).encrypt(b"test-refresh-token").decode()

    db.add(
        GmailConnection(
            hotel_id=hotels["a1"],
            gmail_address="test@gmail.com",
            encrypted_refresh_token=encrypted_token,
        )
    )
    db.flush()

    revoked_tokens = []

    def fake_revoke(token):
        revoked_tokens.append(token)

    monkeypatch.setattr(
        main_module,
        "revoke_google_refresh_token",
        fake_revoke,
    )

    endpoint = f"/api/v1/hotels/{hotels['a1']}/gmail"

    # 1. Employee cannot disconnect Gmail
    actor.update(
        org_id="org_alpha",
        user_id="user_alpha_employee",
        is_admin=False,
    )

    assert client.delete(endpoint).status_code == 403
    assert revoked_tokens == []

    # 2. Admin cannot disconnect another organization's Gmail
    actor.update(
        org_id="org_alpha",
        user_id="user_alpha_admin",
        is_admin=True,
    )

    foreign_endpoint = f"/api/v1/hotels/{hotels['b1']}/gmail"

    assert client.delete(foreign_endpoint).status_code == 404
    assert revoked_tokens == []

    # 3. Admin can disconnect their own hotel's Gmail
    response = client.delete(endpoint)

    assert response.status_code == 200, response.text
    assert revoked_tokens == ["test-refresh-token"]

    # 4. Connection credentials must be deleted
    connection = db.scalar(
        select(GmailConnection).where(GmailConnection.hotel_id == hotels["a1"])
    )

    assert connection is None


def test_gmail_disconnect_keeps_connection_if_revocation_fails(scenario, monkeypatch):
    import httpx
    from cryptography.fernet import Fernet
    from sqlalchemy import select

    from side_project_v1.app.db.models import GmailConnection

    client = scenario["client"]
    db = scenario["db"]
    hotel_id = scenario["hotels"]["a1"]

    # 1. Create a Gmail connection with test credentials
    key = Fernet.generate_key()
    monkeypatch.setenv(
        "GMAIL_TOKEN_ENCRYPTION_KEY",
        key.decode(),
    )

    encrypted_token = Fernet(key).encrypt(b"test-refresh-token").decode()

    db.add(
        GmailConnection(
            hotel_id=hotel_id,
            gmail_address="test@gmail.com",
            encrypted_refresh_token=encrypted_token,
        )
    )
    db.flush()

    # 2. Simulate Google being unavailable
    def fake_revoke(token):
        assert token == "test-refresh-token"
        raise httpx.ConnectError("Google unavailable")

    monkeypatch.setattr(
        main_module,
        "revoke_google_refresh_token",
        fake_revoke,
    )

    # 3. Attempt to disconnect
    response = client.delete(f"/api/v1/hotels/{hotel_id}/gmail")

    # 4. Verify the failure response
    assert response.status_code == 502

    # 5. Verify the Gmail connection still exists
    db.expire_all()

    connection = db.scalar(
        select(GmailConnection).where(GmailConnection.hotel_id == hotel_id)
    )

    assert connection is not None
    assert connection.encrypted_refresh_token == encrypted_token


def test_worker_skips_hotel_after_gmail_disconnect(scenario, monkeypatch):
    import importlib.util
    from contextlib import contextmanager
    from pathlib import Path

    from cryptography.fernet import Fernet
    from sqlalchemy import select

    worker_path = Path(__file__).resolve().parents[1] / "scripts" / "gmail_worker.py"
    spec = importlib.util.spec_from_file_location(
        "gmail_worker_under_test", worker_path
    )
    gmail_worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gmail_worker)
    from side_project_v1.app.db.models import GmailConnection

    client = scenario["client"]
    db = scenario["db"]
    hotel_id = scenario["hotels"]["a1"]

    # 1. Create a Gmail connection
    key = Fernet.generate_key()
    monkeypatch.setenv(
        "GMAIL_TOKEN_ENCRYPTION_KEY",
        key.decode(),
    )

    encrypted_token = Fernet(key).encrypt(b"test-refresh-token").decode()

    db.add(
        GmailConnection(
            hotel_id=hotel_id,
            gmail_address="worker-test@gmail.com",
            encrypted_refresh_token=encrypted_token,
        )
    )
    db.flush()

    # 2. Make the worker use our test database session
    test_engine = object()

    monkeypatch.setattr(gmail_worker, "engine", test_engine)

    @contextmanager
    def fake_session(engine):
        assert engine is test_engine
        yield db

    monkeypatch.setattr(gmail_worker, "Session", fake_session)

    # 3. Track which hotels the worker processes
    processed_hotels = []

    def fake_process_gmail_inbox(*, session, hotel_id, max_messages):
        assert session is db
        processed_hotels.append(hotel_id)
        return {"created": 0, "skipped": 0}

    monkeypatch.setattr(
        gmail_worker,
        "process_gmail_inbox",
        fake_process_gmail_inbox,
    )

    # 4. Before disconnection, worker processes hotel
    gmail_worker.run_gmail_worker()

    assert processed_hotels.count(hotel_id) == 1

    # 5. Mock Google token revocation
    def fake_revoke(token):
        assert token == "test-refresh-token"

    monkeypatch.setattr(
        main_module,
        "revoke_google_refresh_token",
        fake_revoke,
    )

    # 6. Disconnect Gmail through the real API
    response = client.delete(f"/api/v1/hotels/{hotel_id}/gmail")

    assert response.status_code == 200, response.text

    # 7. Verify connection is gone
    connection = db.scalar(
        select(GmailConnection).where(GmailConnection.hotel_id == hotel_id)
    )

    assert connection is None

    # 8. Run the worker again
    gmail_worker.run_gmail_worker()

    # Hotel must not be processed again
    assert processed_hotels.count(hotel_id) == 1


def test_worker_skips_disconnect_between_selection_and_processing(
    scenario, monkeypatch
):
    import importlib.util
    from contextlib import contextmanager
    from pathlib import Path
    from types import SimpleNamespace

    from cryptography.fernet import Fernet

    from side_project_v1.app.db.models import GmailConnection

    db = scenario["db"]
    client = scenario["client"]
    hotel_id = scenario["hotels"]["a1"]

    # Create a test Gmail connection
    key = Fernet.generate_key()
    monkeypatch.setenv(
        "GMAIL_TOKEN_ENCRYPTION_KEY",
        key.decode(),
    )

    db.add(
        GmailConnection(
            hotel_id=hotel_id,
            gmail_address="race-test@gmail.com",
            encrypted_refresh_token=Fernet(key).encrypt(b"test-refresh-token").decode(),
        )
    )
    db.flush()

    # Load the existing worker
    worker_path = Path(__file__).resolve().parents[1] / "scripts" / "gmail_worker.py"

    spec = importlib.util.spec_from_file_location(
        "gmail_worker_race_test",
        worker_path,
    )
    assert spec is not None and spec.loader is not None

    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)

    test_engine = object()
    monkeypatch.setattr(worker, "engine", test_engine)

    revoked = []

    def fake_revoke(token):
        revoked.append(token)

    monkeypatch.setattr(
        main_module,
        "revoke_google_refresh_token",
        fake_revoke,
    )

    session_calls = []

    @contextmanager
    def fake_session(engine):
        assert engine is test_engine
        session_calls.append(1)

        if len(session_calls) == 1:
            # Worker discovers this connected hotel
            yield SimpleNamespace(
                scalars=lambda query: SimpleNamespace(all=lambda: [hotel_id])
            )
        else:
            # Admin disconnects before processing starts
            response = client.delete(f"/api/v1/hotels/{hotel_id}/gmail")
            assert response.status_code == 200, response.text
            yield db

    monkeypatch.setattr(worker, "Session", fake_session)

    def unexpected_processing(**kwargs):
        pytest.fail("Disconnected hotel was processed")

    monkeypatch.setattr(
        worker,
        "process_gmail_inbox",
        unexpected_processing,
    )

    worker.run_gmail_worker()

    assert len(session_calls) == 2
    assert revoked == ["test-refresh-token"]

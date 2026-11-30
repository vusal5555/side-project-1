"""Integration tests for hotel filter, property ACLs, and organization isolation.

The real FastAPI routes and PostgreSQL queries run. Clerk user context and AI
extraction are deterministic test doubles. This does NOT test JWT signatures.
All database changes roll back after each test; require hotel_inquiry_test.
"""

import os
from datetime import date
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

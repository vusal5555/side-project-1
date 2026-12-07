import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from side_project_v1.app.db.models import (
    GmailProcessedMessage,
    Hotel,
)
from side_project_v1.app.services import gmail_service


def test_two_workers_cannot_claim_same_email(monkeypatch):
    # 1. Connect only to our test database
    url = os.environ["TEST_DATABASE_URL"]

    assert make_url(url).database == "hotel_inquiry_test"

    engine = create_engine(url)
    message_id = f"concurrency_test_{uuid4().hex}"
    hotel_id = None

    first_started = Event()
    release_first = Event()
    lock = Lock()
    gmail_calls = 0

    try:
        # 2. Use an existing test hotel

        # 2. Create a temporary hotel for this test
        with Session(engine) as session:
            hotel = Hotel(
                name="Concurrency Test Hotel",
                clerk_organization_id=f"org_test_{uuid4().hex}",
            )

            session.add(hotel)
            session.commit()

            hotel_id = hotel.id

        # 3. Simulate a slow Gmail API request
        def fake_get_gmail_message(session, hotel_id, message_id):
            nonlocal gmail_calls

            with lock:
                gmail_calls += 1

            first_started.set()

            if not release_first.wait(timeout=15):
                raise TimeoutError("Test synchronization timed out")

            raise RuntimeError("Simulated Gmail failure")

        monkeypatch.setattr(
            gmail_service,
            "get_gmail_message",
            fake_get_gmail_message,
        )

        # Each worker must have its own session
        def run_worker():
            with Session(engine) as session:
                return gmail_service.process_gmail_enquiry(
                    session=session,
                    hotel_id=hotel_id,
                    message_id=message_id,
                )

        # 4. Start two workers
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run_worker)

            assert first_started.wait(timeout=10), "First worker never reached Gmail"

            try:
                second = pool.submit(run_worker)
                second_result = second.result(timeout=10)
            finally:
                release_first.set()

            # First worker encounters our simulated failure
            with pytest.raises(
                RuntimeError,
                match="Simulated Gmail failure",
            ):
                first.result(timeout=10)

        # 5. Verify only one worker called Gmail
        assert second_result["status"] == "skipped"
        assert gmail_calls == 1

        # 6. Verify PostgreSQL recorded one attempt
        with Session(engine) as session:
            record = session.scalar(
                select(GmailProcessedMessage).where(
                    GmailProcessedMessage.hotel_id == hotel_id,
                    GmailProcessedMessage.gmail_message_id == message_id,
                )
            )

            assert record is not None
            assert record.attempt_count == 1
            assert record.status == "failed"

    finally:
        if hotel_id is not None:
            with Session(engine) as session:
                session.execute(
                    delete(GmailProcessedMessage).where(
                        GmailProcessedMessage.hotel_id == hotel_id,
                        GmailProcessedMessage.gmail_message_id == message_id,
                    )
                )
                session.execute(delete(Hotel).where(Hotel.id == hotel_id))
                session.commit()

        engine.dispose()

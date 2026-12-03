import base64
import logging
import os
from datetime import UTC, datetime, timedelta

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from side_project_v1.app.db.models import (
    Enquiry,
    GmailConnection,
    GmailProcessedMessage,
)
from side_project_v1.app.services.enquiry_service import save_enquiry
from side_project_v1.app.services.room_booking_agent import (
    RoomBooking,
    extract_room_bookings,
)


def get_gmail_access_token(
    session: Session,
    hotel_id: int,
) -> str:

    # 1. Find the hotel's Gmail connection
    connection = session.scalar(
        select(GmailConnection).where(GmailConnection.hotel_id == hotel_id)
    )

    if connection is None:
        raise ValueError("Hotel has no Gmail connection")

    # 2. Decrypt the saved refresh token
    key = os.environ["GMAIL_TOKEN_ENCRYPTION_KEY"]
    fernet = Fernet(key.encode())

    refresh_token = fernet.decrypt(connection.encrypted_refresh_token.encode()).decode()

    # 3. Request a new access token from Google
    token_data = {
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }

    with httpx.Client(timeout=10.0) as client:
        response = client.post(
            "https://oauth2.googleapis.com/token",
            data=token_data,
        )
        response.raise_for_status()

    # 4. Return the new access token
    access_token = response.json().get("access_token")

    if not access_token:
        raise RuntimeError("Google did not return an access token")

    return access_token


def fetch_gmail_messages(
    session: Session,
    hotel_id: int,
) -> list[dict]:

    # 1. Get a valid Gmail access token
    access_token = get_gmail_access_token(session, hotel_id)

    # 2. Prepare authorization
    headers = {"Authorization": f"Bearer {access_token}"}

    connection = session.scalar(
        select(GmailConnection).where(GmailConnection.hotel_id == hotel_id)
    )

    if connection is None:
        raise ValueError("Hotel has no Gmail connection")

    cutoff = int(connection.connected_at.timestamp())

    messages = []
    page_token = None

    while True:
        params = {
            "maxResults": 100,
            "q": f"in:inbox after:{cutoff}",
        }
        if page_token:
            params["pageToken"] = page_token

        # 3. Request this page of message IDs (100 per request)
        with httpx.Client(timeout=10.0) as client:
            response = client.get(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages",
                headers=headers,
                params=params,
            )

            response.raise_for_status()

        data = response.json()

        messages.extend(data.get("messages", []))

        page_token = data.get("nextPageToken")

        if not page_token:
            break

    return messages


def extract_email_text(part: dict) -> str | None:
    if part.get("mimeType") == "text/plain":
        data = part.get("body", {}).get("data")

        if data:
            decoded = base64.urlsafe_b64decode(data)
            return decoded.decode("utf-8", errors="replace")

    for child in part.get("parts", []):
        text = extract_email_text(child)
        if text:
            return text

    return None


def get_gmail_message(
    session: Session,
    hotel_id: int,
    message_id: str,
) -> str:
    # 1. Get Gmail access token
    access_token = get_gmail_access_token(session, hotel_id)

    # 2. Retrieve the email from Google
    with httpx.Client(timeout=10.0) as client:
        response = client.get(
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"format": "full"},
        )

        response.raise_for_status()

    # 3. Extract email content
    message = response.json()
    email_text = extract_email_text(message["payload"])

    if not email_text:
        raise ValueError("Email has no readable plain-text body")

    # Extract the email subject
    headers = message["payload"].get("headers", [])

    subject = next(
        (header["value"] for header in headers if header["name"].lower() == "subject"),
        "(No subject)",
    )

    # Convert Gmail's timestamp to a Python date
    timestamp = int(message["internalDate"]) / 1000

    email_date = datetime.fromtimestamp(timestamp, UTC).date()

    return {
        "id": message["id"],
        "subject": subject,
        "email": email_text,
        "email_date": email_date,
    }


def extract_gmail_reservation(
    session: Session,
    hotel_id: int,
    message_id: str,
) -> RoomBooking:

    # 1. Retrieve the email from Gmail
    email = get_gmail_message(
        session=session,
        hotel_id=hotel_id,
        message_id=message_id,
    )

    # 2. Pass the email to our AI agent
    booking = extract_room_bookings(
        email=email["email"],
        email_date=email["email_date"],
        subject=email["subject"],
    )

    # 3. Return extracted reservation details
    return booking


def process_gmail_enquiry(
    session: Session,
    hotel_id: int,
    message_id: str,
) -> dict:

    max_attempts = 4  # Initial attempt + 3 retries
    retry_delays = (60, 300, 900)
    now = datetime.now(UTC)

    # 1. Check for an already saved enquiry
    existing = session.scalar(
        select(Enquiry).where(
            Enquiry.hotel_id == hotel_id,
            Enquiry.gmail_message_id == message_id,
        )
    )

    if existing is not None:
        # Ensure the tracking record matches the saved enquiry
        stmt = (
            insert(GmailProcessedMessage)
            .values(
                hotel_id=hotel_id,
                gmail_message_id=message_id,
                status="processed",
            )
            .on_conflict_do_update(
                constraint="uq_gmail_processed_message",
                set_={
                    "status": "processed",
                    "next_retry_at": None,
                    "lease_expires_at": None,
                },
            )
        )

        session.execute(stmt)
        session.commit()

        return {
            "status": "skipped",
            "enquiry_id": existing.id,
        }

    # 2. Create a pending record if it doesn't exist
    stmt = (
        insert(GmailProcessedMessage)
        .values(
            hotel_id=hotel_id,
            gmail_message_id=message_id,
            status="pending",
        )
        .on_conflict_do_nothing(
            constraint="uq_gmail_processed_message",
        )
    )

    session.execute(stmt)
    session.commit()

    # 3. Atomically claim the message
    claim = (
        update(GmailProcessedMessage)
        .where(
            GmailProcessedMessage.hotel_id == hotel_id,
            GmailProcessedMessage.gmail_message_id == message_id,
            GmailProcessedMessage.attempt_count < max_attempts,
            or_(
                and_(
                    GmailProcessedMessage.status.in_(["pending", "failed"]),
                    or_(
                        GmailProcessedMessage.next_retry_at.is_(None),
                        GmailProcessedMessage.next_retry_at <= now,
                    ),
                ),
                and_(
                    GmailProcessedMessage.status == "processing",
                    GmailProcessedMessage.lease_expires_at <= now,
                ),
            ),
        )
        .values(
            status="processing",
            attempt_count=GmailProcessedMessage.attempt_count + 1,
            next_retry_at=None,
            lease_expires_at=now + timedelta(minutes=10),
        )
        .returning(GmailProcessedMessage.attempt_count)
    )

    attempt = session.scalar(claim)
    session.commit()

    if attempt is None:
        return {
            "status": "skipped",
            "reason": "Already processing, processed, or retry not due",
        }

    # Pin the Gmail connection used by this attempt. A new connection to the
    # same hotel must not let an old email be saved after disconnect/reconnect.
    connection_id = session.scalar(
        select(GmailConnection.id).where(GmailConnection.hotel_id == hotel_id)
    )

    # 4. Fetch, extract, and save the email
    try:
        email = get_gmail_message(
            session=session,
            hotel_id=hotel_id,
            message_id=message_id,
        )

        booking = extract_room_bookings(
            email=email["email"],
            email_date=email["email_date"],
            subject=email["subject"],
        )

        # Serialize final save against another worker reclaiming an expired
        # lease. A stale worker must not save after losing the claim.
        current_claim = session.scalar(
            select(GmailProcessedMessage.id)
            .where(
                GmailProcessedMessage.hotel_id == hotel_id,
                GmailProcessedMessage.gmail_message_id == message_id,
                GmailProcessedMessage.status == "processing",
                GmailProcessedMessage.attempt_count == attempt,
            )
            .with_for_update()
        )
        if current_claim is None:
            session.rollback()
            return {"status": "skipped", "reason": "Processing lease taken over"}

        # Lock the original connection through save_enquiry's transaction.
        # If disconnect already deleted it, do not save a new enquiry.
        active_connection = session.scalar(
            select(GmailConnection.id)
            .where(
                GmailConnection.hotel_id == hotel_id,
                GmailConnection.id == connection_id,
            )
            .with_for_update()
        )
        if active_connection is None:
            session.execute(
                update(GmailProcessedMessage)
                .where(
                    GmailProcessedMessage.hotel_id == hotel_id,
                    GmailProcessedMessage.gmail_message_id == message_id,
                    GmailProcessedMessage.status == "processing",
                    GmailProcessedMessage.attempt_count == attempt,
                )
                .values(
                    status="ignored",
                    next_retry_at=None,
                    lease_expires_at=None,
                )
            )
            session.commit()
            return {"status": "skipped", "reason": "Gmail disconnected"}

        enquiry = save_enquiry(
            session,
            hotel_id,
            email["email"],
            email["email_date"],
            booking,
            gmail_message_id=message_id,
        )

    except Exception as exc:
        session.rollback()

        # Another worker may have saved this enquiry
        existing = session.scalar(
            select(Enquiry).where(
                Enquiry.hotel_id == hotel_id,
                Enquiry.gmail_message_id == message_id,
            )
        )

        if isinstance(exc, IntegrityError) and existing is not None:
            session.execute(
                update(GmailProcessedMessage)
                .where(
                    GmailProcessedMessage.hotel_id == hotel_id,
                    GmailProcessedMessage.gmail_message_id == message_id,
                )
                .values(
                    status="processed",
                    next_retry_at=None,
                    lease_expires_at=None,
                )
            )
            session.commit()

            return {
                "status": "skipped",
                "enquiry_id": existing.id,
            }

        # Calculate the next retry time
        next_retry = None

        if attempt < max_attempts:
            delay = retry_delays[attempt - 1]
            next_retry = datetime.now(UTC) + timedelta(seconds=delay)

        # Mark this attempt as failed
        session.execute(
            update(GmailProcessedMessage)
            .where(
                GmailProcessedMessage.hotel_id == hotel_id,
                GmailProcessedMessage.gmail_message_id == message_id,
                GmailProcessedMessage.status == "processing",
                GmailProcessedMessage.attempt_count == attempt,
            )
            .values(
                status="failed",
                next_retry_at=next_retry,
                lease_expires_at=None,
            )
        )

        session.commit()
        raise

    # 5. Mark successful processing
    session.execute(
        update(GmailProcessedMessage)
        .where(
            GmailProcessedMessage.hotel_id == hotel_id,
            GmailProcessedMessage.gmail_message_id == message_id,
            GmailProcessedMessage.status == "processing",
            GmailProcessedMessage.attempt_count == attempt,
        )
        .values(
            status="processed",
            next_retry_at=None,
            lease_expires_at=None,
        )
    )

    session.commit()

    return {
        "status": "created",
        "enquiry_id": enquiry.id,
    }


def process_gmail_inbox(
    session: Session,
    hotel_id: int,
    max_messages: int = 10,
) -> list[dict]:

    if max_messages < 1:
        raise ValueError("max_messages must be at least 1")

    logger = logging.getLogger(__name__)

    # 1. Fetch Gmail message IDs
    messages = fetch_gmail_messages(session, hotel_id)

    # 2. Find enquiries already saved for this hotel.
    saved_ids = set(
        session.scalars(
            select(Enquiry.gmail_message_id).where(
                Enquiry.hotel_id == hotel_id,
                Enquiry.gmail_message_id.is_not(None),
            )
        ).all()
    )

    # 3. Read retry/lease state so skipped messages do not consume the batch.
    #    Otherwise, 10 exhausted failures at the start of the Gmail listing
    #    could permanently starve every later email.
    tracking = {
        record.gmail_message_id: record
        for record in session.scalars(
            select(GmailProcessedMessage).where(
                GmailProcessedMessage.hotel_id == hotel_id
            )
        ).all()
    }

    now = datetime.now(UTC)
    max_attempts = 4  # Match process_gmail_enquiry's retry budget.
    eligible_ids = []
    seen_ids = set()

    for message in messages:
        message_id = message.get("id")
        if not message_id or message_id in saved_ids or message_id in seen_ids:
            continue
        seen_ids.add(message_id)

        record = tracking.get(message_id)
        if record is not None:
            if record.status in ("processed", "ignored"):
                continue
            if record.attempt_count >= max_attempts:
                continue
            if record.status == "processing":
                if record.lease_expires_at is None or record.lease_expires_at > now:
                    continue
            elif record.status in ("pending", "failed"):
                if record.next_retry_at is not None and record.next_retry_at > now:
                    continue
            else:
                continue

        eligible_ids.append(message_id)
        if len(eligible_ids) >= max_messages:
            break

    # 4. Process eligible messages independently.
    # Concurrent workers still rely on process_gmail_enquiry's atomic claim.
    results = []
    for message_id in eligible_ids:
        try:
            result = process_gmail_enquiry(
                session=session,
                hotel_id=hotel_id,
                message_id=message_id,
            )
            results.append(result)
        except Exception as exc:
            session.rollback()
            logger.exception(
                "Gmail processing failed for hotel %s, message %s",
                hotel_id,
                message_id,
            )
            results.append(
                {
                    "status": "failed",
                    "message_id": message_id,
                    "error": type(exc).__name__,
                }
            )

    return results

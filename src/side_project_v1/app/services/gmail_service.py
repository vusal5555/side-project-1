import base64
import logging
import os
from datetime import UTC, datetime

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from side_project_v1.app.db.models import (
    Enquiry,
    GmailConnection,
    GmailProcessedMessage,
)
from side_project_v1.app.helpers.helpers import (
    claim_gmail_message,
    ensure_tracking_record,
    extract_and_save_gmail_enquiry,
    handle_gmail_processing_error,
    mark_gmail_processed,
    skip_if_enquiry_exists,
)
from side_project_v1.app.services.room_booking_agent import (
    RoomBooking,
    extract_room_bookings,
)


def get_gmail_access_token(hotel_id: int, session: Session) -> str:

    connection = session.scalar(
        select(GmailConnection).where(GmailConnection.hotel_id == hotel_id)
    )

    if connection is None:
        raise ValueError("Hotel has no Gmail connection")

    key = os.environ["GMAIL_TOKEN_ENCRYPTION_KEY"]

    fernet = Fernet(key.encode())

    refresh_token = fernet.decrypt(connection.encrypted_refresh_token.encode()).decode()

    params = {
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }

    with httpx.Client(timeout=10.0) as client:
        response = client.post(
            "https://oauth2.googleapis.com/token",
            data=params,
        )
        response.raise_for_status()

    access_token = response.json().get("access_token")

    if not access_token:
        raise ValueError("Failed to refresh Gmail access token")

    return access_token


def fetch_gmail_message_ids(hotel_id: int, session: Session) -> list[str]:

    access_token = get_gmail_access_token(hotel_id, session)

    headers = {
        "Authorization": f"Bearer {access_token}",
    }

    connection = session.scalar(
        select(GmailConnection).where(GmailConnection.hotel_id == hotel_id)
    )

    if connection is None:
        raise ValueError("Hotel has no Gmail connection")

    messages = []
    page_token = None

    cutoff = int(connection.connected_at.timestamp())

    while True:
        params = {"maxResults": 100, "q": f"in:inbox after:{cutoff}"}

        if page_token:
            params["pageToken"] = page_token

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
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")

    if part.get("mimeType") == "text/html":
        data = part.get("body", {}).get("data")
        if data:
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")

    for child in part.get("parts", []):
        text = extract_email_text(child)
        if text:
            return text

    return None


def get_gmail_message(session: Session, hotel_id: int, message_id: str) -> dict:
    access_token = get_gmail_access_token(hotel_id, session)

    headers = {
        "Authorization": f"Bearer {access_token}",
    }

    with httpx.Client(timeout=10.0) as client:
        response = client.get(
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}",
            headers=headers,
            params={"format": "full"},
        )
        response.raise_for_status()

    message = response.json()

    email_text = extract_email_text(message["payload"])

    if not email_text:
        raise ValueError("Email has no readable text or HTML body")

    headers = message["payload"].get("headers", [])

    subject = next(
        (header["value"] for header in headers if header["name"].lower() == "subject"),
        "(No subject)",
    )

    timestamp = int(message["internalDate"]) / 1000

    email_date = datetime.fromtimestamp(timestamp, UTC).date()

    return {
        "id": message["id"],
        "email": email_text,
        "email_date": email_date,
        "subject": subject,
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

    # 1. Check whether the enquiry already exists
    saved = skip_if_enquiry_exists(session, hotel_id, message_id)

    if saved is not None:
        return saved

    # 2. Create a tracking record
    ensure_tracking_record(session, hotel_id, message_id)

    # 3. Claim the email for processing
    attempt = claim_gmail_message(session, hotel_id, message_id)

    if attempt is None:
        return {
            "status": "skipped",
            "reason": "Already processing, processed, or retry not due",
        }

    # 4. Get the current Gmail connection ID
    connection_id = session.scalar(
        select(GmailConnection.id).where(GmailConnection.hotel_id == hotel_id)
    )

    # 5. Extract and save the reservation
    try:
        result = extract_and_save_gmail_enquiry(
            session, hotel_id, message_id, attempt, connection_id
        )

    except Exception as exc:
        recovered = handle_gmail_processing_error(
            session, hotel_id, message_id, attempt, exc
        )

        if recovered is not None:
            return recovered

        raise

    # 6. Mark successful processing
    if result["status"] == "created":
        mark_gmail_processed(session, hotel_id, message_id, attempt)

    return result


def process_gmail_inbox(
    session: Session,
    hotel_id: int,
    max_messages: int = 10,
) -> list[dict]:

    if max_messages < 1:
        raise ValueError("max_messages must be at least 1")

    logger = logging.getLogger(__name__)

    # 1. Fetch Gmail message IDs
    messages = fetch_gmail_message_ids(hotel_id=hotel_id, session=session)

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

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from side_project_v1.app.db.models import GmailConnection
from side_project_v1.app.db.session import engine
from side_project_v1.app.services.gmail_service import (
    process_gmail_inbox,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

logger = logging.getLogger(__name__)

POLL_INTERVAL = 60
BATCH_SIZE = 10


def run_gmail_worker():
    # 1. Find hotels with connected Gmail accounts
    with Session(engine) as session:
        hotel_ids = session.scalars(select(GmailConnection.hotel_id).distinct()).all()

    # 2. Process each hotel independently
    for hotel_id in hotel_ids:
        with Session(engine) as session:
            try:
                # Recheck in case Gmail was disconnected
                # after the hotel list was fetched
                connection_exists = session.scalar(
                    select(GmailConnection.id).where(
                        GmailConnection.hotel_id == hotel_id
                    )
                )

                if connection_exists is None:
                    logger.info(
                        "Skipping disconnected hotel %s",
                        hotel_id,
                    )
                    continue

                results = process_gmail_inbox(
                    session=session,
                    hotel_id=hotel_id,
                    max_messages=BATCH_SIZE,
                )

                logger.info(
                    "Hotel %s: %s",
                    hotel_id,
                    results,
                )

            except Exception:
                session.rollback()
                logger.exception(
                    "Gmail processing failed for hotel %s",
                    hotel_id,
                )

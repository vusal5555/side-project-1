from sqlalchemy.orm import Session

from side_project_v1.app.db.session import engine
from side_project_v1.app.services.gmail_service import fetch_gmail_messages

with Session(engine) as session:
    messages = fetch_gmail_messages(
        session=session,
        hotel_id=1,
    )

    ids = [message["id"] for message in messages]

    print("Total emails fetched:", len(ids))
    print("Message IDs:", ids)

    assert len(ids) >= 3, "Expected at least 3 emails"
    assert len(ids) == len(set(ids)), "Duplicate message IDs detected"

    print("Pagination test passed!")

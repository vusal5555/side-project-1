from datetime import UTC, datetime
from types import SimpleNamespace

from side_project_v1.app.services import gmail_service


def test_fetch_gmail_messages_follows_all_pages(monkeypatch):
    cutoff_date = datetime(2026, 12, 1, tzinfo=UTC)
    calls = []

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, *, headers, params):
            assert url.endswith("/users/me/messages")
            assert headers == {"Authorization": "Bearer fake-access-token"}
            assert params["q"] == f"in:inbox after:{int(cutoff_date.timestamp())}"
            assert params["maxResults"] == 100
            calls.append(dict(params))

            if "pageToken" not in params:
                return FakeResponse(
                    {
                        "messages": [{"id": "m1"}, {"id": "m2"}],
                        "nextPageToken": "page-two",
                    }
                )
            assert params["pageToken"] == "page-two"
            return FakeResponse({"messages": [{"id": "m3"}]})

    monkeypatch.setattr(
        gmail_service,
        "get_gmail_access_token",
        lambda session, hotel_id: "fake-access-token",
    )
    monkeypatch.setattr(gmail_service.httpx, "Client", FakeClient)

    # The service only reads the GmailConnection.connected_at timestamp.
    fake_session = SimpleNamespace(
        scalar=lambda stmt: SimpleNamespace(connected_at=cutoff_date)
    )

    messages = gmail_service.fetch_gmail_message_ids(session=fake_session, hotel_id=7)

    assert [m["id"] for m in messages] == ["m1", "m2", "m3"]
    assert len(calls) == 2
    assert "pageToken" not in calls[0]
    assert calls[1]["pageToken"] == "page-two"


def test_fetch_gmail_messages_empty_inbox(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, *, headers, params):
            return FakeResponse()

    monkeypatch.setattr(
        gmail_service,
        "get_gmail_access_token",
        lambda session, hotel_id: "fake-access-token",
    )
    monkeypatch.setattr(gmail_service.httpx, "Client", FakeClient)

    fake_session = SimpleNamespace(
        scalar=lambda stmt: SimpleNamespace(
            connected_at=datetime(2026, 12, 1, tzinfo=UTC)
        )
    )
    assert gmail_service.fetch_gmail_message_ids(session=fake_session, hotel_id=7) == []

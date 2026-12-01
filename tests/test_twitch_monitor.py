import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
import twitch_monitor
from twitch_monitor import get_stream_event


class FakeDatabase:
    """Stands in for Database; records logged events."""

    def __init__(self, logged_events):
        self.logged_events = logged_events

    async def log_twitch_event(self, **kwargs):
        self.logged_events.append(kwargs)


def test_offline_to_offline():
    previous_state = {
        "live": False,
        "title": None,
        "game": None,
    }

    assert get_stream_event(previous_state, None) is None


def test_offline_to_live():
    previous_state = {
        "live": False,
        "title": None,
        "game": None,
    }

    current_stream = {
        "title": "Playing Minecraft",
        "game_name": "Minecraft",
    }

    assert get_stream_event(previous_state, current_stream) == "LIVE"


def test_live_to_offline():
    previous_state = {
        "live": True,
        "title": "Playing Minecraft",
        "game": "Minecraft",
    }

    assert get_stream_event(previous_state, None) == "OFFLINE"


def test_live_with_no_changes():
    previous_state = {
        "live": True,
        "title": "Playing Minecraft",
        "game": "Minecraft",
    }

    current_stream = {
        "title": "Playing Minecraft",
        "game_name": "Minecraft",
    }

    assert get_stream_event(previous_state, current_stream) is None


def test_live_with_title_change():
    previous_state = {
        "live": True,
        "title": "Playing Minecraft",
        "game": "Minecraft",
    }

    current_stream = {
        "title": "Playing Minecraft with friends!",
        "game_name": "Minecraft",
    }

    assert get_stream_event(previous_state, current_stream) == "STREAM_UPDATE"


def test_live_with_game_change():
    previous_state = {
        "live": True,
        "title": "Playing Minecraft",
        "game": "Minecraft",
    }

    current_stream = {
        "title": "Playing Minecraft",
        "game_name": "Fortnite",
    }

    assert get_stream_event(previous_state, current_stream) == "STREAM_UPDATE"


def test_live_with_title_and_game_change():
    previous_state = {
        "live": True,
        "title": "Playing Minecraft",
        "game": "Minecraft",
    }

    current_stream = {
        "title": "Playing Fortnite!",
        "game_name": "Fortnite",
    }

    assert get_stream_event(previous_state, current_stream) == "STREAM_UPDATE"


def test_two_monitors_have_separate_state():
    first = twitch_monitor.TwitchMonitor(object(), object())
    second = twitch_monitor.TwitchMonitor(object(), object())
    first._stream_state["teststreamer"] = {
        "live": True,
        "title": None,
        "game": None,
    }

    # No shared module state: seeding one monitor leaves the other empty.
    assert second._stream_state == {}
    assert second._startup_summary == []


@pytest.mark.asyncio
async def test_check_streamer_live(monkeypatch):

    async def fake_get_stream_data(username):
        return {
            "data": [
                {
                    "id": "123456",
                    "user_id": "999",
                    "user_login": username,
                    "user_name": "TestStreamer",
                    "title": "Testing my stream",
                    "game_name": "Just Chatting",
                }
            ]
        }

    logged_events = []

    monitor = twitch_monitor.TwitchMonitor(
        object(), FakeDatabase(logged_events)
    )
    monkeypatch.setattr(monitor, "get_stream_data", fake_get_stream_data)

    await monitor.check_streamer({"username": "teststreamer"})

    assert monitor._stream_state["teststreamer"]["live"] is True

    assert monitor._stream_state["teststreamer"]["title"] == ("Testing my stream")

    assert monitor._stream_state["teststreamer"]["game"] == ("Just Chatting")

    assert logged_events[0]["event_type"] == "STARTUP_LIVE"

    # Startup detection has no stream message to queue.
    assert "notify_chat_id" not in logged_events[0]
    assert "notify_message" not in logged_events[0]


@pytest.mark.asyncio
async def test_check_streamer_goes_live(monkeypatch):

    async def fake_get_stream_data(username):
        return {
            "data": [
                {
                    "id": "123456",
                    "user_id": "999",
                    "user_login": username,
                    "user_name": "TestStreamer",
                    "title": "Testing my stream",
                    "game_name": "Just Chatting",
                }
            ]
        }

    logged_events = []

    monitor = twitch_monitor.TwitchMonitor(
        object(), FakeDatabase(logged_events)
    )
    monkeypatch.setattr(monitor, "get_stream_data", fake_get_stream_data)
    monitor._stream_state["teststreamer"] = {
        "live": False,
        "title": None,
        "game": None,
    }

    await monitor.check_streamer({"username": "teststreamer"})

    assert monitor._stream_state["teststreamer"]["live"] is True

    assert monitor._stream_state["teststreamer"]["title"] == ("Testing my stream")

    assert monitor._stream_state["teststreamer"]["game"] == ("Just Chatting")

    assert logged_events[0]["event_type"] == "LIVE"

    assert logged_events[0]["notify_chat_id"] == twitch_monitor.STREAM_LOG_CHAT_ID

    assert logged_events[0]["notify_parse_mode"] == "HTML"

    # The notification is queued for the worker; nothing is sent directly.
    assert "TestStreamer" in logged_events[0]["notify_message"]
    assert "LIVE" in logged_events[0]["notify_message"]


@pytest.mark.asyncio
async def test_check_streamer_goes_offline(monkeypatch):

    async def fake_get_stream_data(username):
        return {"data": []}

    logged_events = []

    monitor = twitch_monitor.TwitchMonitor(
        object(), FakeDatabase(logged_events)
    )
    monkeypatch.setattr(monitor, "get_stream_data", fake_get_stream_data)
    monitor._stream_state["teststreamer"] = {
        "live": True,
        "title": "Testing my stream",
        "game": "Just Chatting",
    }

    await monitor.check_streamer({"username": "teststreamer"})

    assert monitor._stream_state["teststreamer"]["live"] is False

    assert monitor._stream_state["teststreamer"]["title"] is None

    assert monitor._stream_state["teststreamer"]["game"] is None

    assert logged_events[0]["event_type"] == "OFFLINE"

    assert logged_events[0]["old_title"] == "Testing my stream"

    assert logged_events[0]["old_game_name"] == "Just Chatting"

    assert logged_events[0]["notify_chat_id"] == twitch_monitor.STREAM_LOG_CHAT_ID

    # The offline message uses <b> tags, so HTML is queued like the others.
    assert logged_events[0]["notify_parse_mode"] == "HTML"

    # The notification is queued for the worker; nothing is sent directly.
    assert "TestStreamer" not in logged_events[0]["notify_message"]

    assert "OFFLINE" in logged_events[0]["notify_message"]


@pytest.mark.asyncio
async def test_check_streamer_title_update(monkeypatch):

    async def fake_get_stream_data(username):
        return {
            "data": [
                {
                    "id": "123456",
                    "user_id": "999",
                    "user_login": username,
                    "user_name": "TestStreamer",
                    "title": "New stream title",
                    "game_name": "Just Chatting",
                }
            ]
        }

    logged_events = []

    monitor = twitch_monitor.TwitchMonitor(
        object(), FakeDatabase(logged_events)
    )
    monkeypatch.setattr(monitor, "get_stream_data", fake_get_stream_data)
    monitor._stream_state["teststreamer"] = {
        "live": True,
        "title": "Old stream title",
        "game": "Just Chatting",
    }

    await monitor.check_streamer({"username": "teststreamer"})

    assert monitor._stream_state["teststreamer"]["live"] is True

    assert monitor._stream_state["teststreamer"]["title"] == ("New stream title")

    assert monitor._stream_state["teststreamer"]["game"] == ("Just Chatting")

    assert logged_events[0]["event_type"] == "STREAM_UPDATE"

    assert logged_events[0]["old_title"] == "Old stream title"

    assert logged_events[0]["old_game_name"] == "Just Chatting"

    assert logged_events[0]["notify_chat_id"] == twitch_monitor.STREAM_LOG_CHAT_ID

    assert logged_events[0]["notify_parse_mode"] == "HTML"

    # The notification is queued for the worker; nothing is sent directly.
    assert "New stream title" in logged_events[0]["notify_message"]

    assert "Old stream title" in logged_events[0]["notify_message"]


@pytest.mark.asyncio
async def test_check_streamer_game_update(monkeypatch):

    async def fake_get_stream_data(username):
        return {
            "data": [
                {
                    "id": "123456",
                    "user_id": "999",
                    "user_login": username,
                    "user_name": "TestStreamer",
                    "title": "Playing something",
                    "game_name": "Fortnite",
                }
            ]
        }

    logged_events = []

    monitor = twitch_monitor.TwitchMonitor(
        object(), FakeDatabase(logged_events)
    )
    monkeypatch.setattr(monitor, "get_stream_data", fake_get_stream_data)
    monitor._stream_state["teststreamer"] = {
        "live": True,
        "title": "Playing something",
        "game": "Minecraft",
    }

    await monitor.check_streamer({"username": "teststreamer"})

    assert monitor._stream_state["teststreamer"]["live"] is True

    assert monitor._stream_state["teststreamer"]["title"] == ("Playing something")

    assert monitor._stream_state["teststreamer"]["game"] == ("Fortnite")

    assert logged_events[0]["event_type"] == "STREAM_UPDATE"

    assert logged_events[0]["old_title"] == "Playing something"

    assert logged_events[0]["old_game_name"] == "Minecraft"

    assert logged_events[0]["notify_chat_id"] == twitch_monitor.STREAM_LOG_CHAT_ID

    assert logged_events[0]["notify_parse_mode"] == "HTML"

    # The notification is queued for the worker; nothing is sent directly.
    assert "Minecraft" in logged_events[0]["notify_message"]

    assert "Fortnite" in logged_events[0]["notify_message"]


@pytest.mark.asyncio
async def test_check_streamer_title_and_game_update(monkeypatch):

    async def fake_get_stream_data(username):
        return {
            "data": [
                {
                    "id": "123456",
                    "user_id": "999",
                    "user_login": username,
                    "user_name": "TestStreamer",
                    "title": "New title",
                    "game_name": "Fortnite",
                }
            ]
        }

    logged_events = []

    monitor = twitch_monitor.TwitchMonitor(
        object(), FakeDatabase(logged_events)
    )
    monkeypatch.setattr(monitor, "get_stream_data", fake_get_stream_data)
    monitor._stream_state["teststreamer"] = {
        "live": True,
        "title": "Old title",
        "game": "Minecraft",
    }

    await monitor.check_streamer({"username": "teststreamer"})

    assert monitor._stream_state["teststreamer"]["live"] is True

    assert monitor._stream_state["teststreamer"]["title"] == ("New title")

    assert monitor._stream_state["teststreamer"]["game"] == ("Fortnite")

    assert logged_events[0]["event_type"] == "STREAM_UPDATE"

    assert logged_events[0]["old_title"] == "Old title"

    assert logged_events[0]["old_game_name"] == "Minecraft"

    assert logged_events[0]["title"] == "New title"

    assert logged_events[0]["game_name"] == "Fortnite"

    assert logged_events[0]["notify_chat_id"] == twitch_monitor.STREAM_LOG_CHAT_ID

    assert logged_events[0]["notify_parse_mode"] == "HTML"

    # The notification is queued for the worker; nothing is sent directly.
    message = logged_events[0]["notify_message"]

    assert "Old title" in message
    assert "New title" in message
    assert "Minecraft" in message
    assert "Fortnite" in message


@pytest.mark.asyncio
async def test_check_all_refreshes_expired_token(monkeypatch):

    calls = []
    token_refreshes = []

    monitor = twitch_monitor.TwitchMonitor(object(), object())

    async def fake_check_streamer(streamer):

        calls.append(streamer["username"])

        if len(calls) == 1:
            raise twitch_monitor.TwitchTokenExpiredError()

        monitor._stream_state[streamer["username"]] = {
            "live": False,
            "title": None,
            "game": None,
        }

    async def fake_get_access_token():
        token_refreshes.append(True)

    monkeypatch.setattr(monitor, "check_streamer", fake_check_streamer)

    monkeypatch.setattr(monitor, "get_access_token", fake_get_access_token)

    original_streamers = twitch_monitor.TWITCH_STREAMERS

    twitch_monitor.TWITCH_STREAMERS = [{"username": "teststreamer"}]

    try:
        await monitor.check_all()
    finally:
        twitch_monitor.TWITCH_STREAMERS = original_streamers

    assert calls == [
        "teststreamer",
        "teststreamer",
    ]

    assert token_refreshes == [True]


@pytest.mark.asyncio
async def test_check_all_handles_token_refresh_failure(monkeypatch):

    calls = []
    refresh_attempts = []

    monitor = twitch_monitor.TwitchMonitor(object(), object())

    async def fake_check_streamer(streamer):

        calls.append(streamer["username"])

        raise twitch_monitor.TwitchTokenExpiredError()

    async def fake_get_access_token():

        refresh_attempts.append(True)

        raise RuntimeError("Unable to refresh Twitch token")

    monkeypatch.setattr(monitor, "check_streamer", fake_check_streamer)

    monkeypatch.setattr(monitor, "get_access_token", fake_get_access_token)

    original_streamers = twitch_monitor.TWITCH_STREAMERS

    twitch_monitor.TWITCH_STREAMERS = [
        {"username": "teststreamer1"},
        {"username": "teststreamer2"},
    ]

    try:
        await monitor.check_all()
    finally:
        twitch_monitor.TWITCH_STREAMERS = original_streamers

    assert calls == [
        "teststreamer1",
        "teststreamer2",
    ]

    assert refresh_attempts == [
        True,
        True,
    ]


@pytest.mark.asyncio
async def test_get_stream_data_success():

    monitor = twitch_monitor.TwitchMonitor(object(), object())

    class FakeResponse:

        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            pass

        def raise_for_status(self):
            pass

        async def json(self):
            return {
                "data": [
                    {
                        "id": "123456",
                        "user_name": "TestStreamer",
                        "title": "Testing my stream",
                        "game_name": "Just Chatting",
                    }
                ]
            }

    class FakeSession:

        def get(self, url, headers):
            assert url == "https://api.twitch.tv/helix/streams?user_login=teststreamer"

            assert headers["Client-ID"] == twitch_monitor.TWITCH_CLIENT_ID

            assert headers["Authorization"] == (f"Bearer {monitor._access_token}")

            return FakeResponse()

    monitor._access_token = "test-access-token"
    monitor._session = FakeSession()

    result = await monitor.get_stream_data("teststreamer")

    assert result["data"][0]["id"] == "123456"

    assert result["data"][0]["user_name"] == "TestStreamer"

    assert result["data"][0]["title"] == "Testing my stream"

    assert result["data"][0]["game_name"] == "Just Chatting"


@pytest.mark.asyncio
async def test_get_stream_data_token_expired():

    monitor = twitch_monitor.TwitchMonitor(object(), object())

    class FakeResponse:

        status = 401

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            pass

        def raise_for_status(self):
            pass

        async def json(self):
            return {}

    class FakeSession:

        def get(self, url, headers):
            return FakeResponse()

    monitor._session = FakeSession()

    with pytest.raises(twitch_monitor.TwitchTokenExpiredError):
        await monitor.get_stream_data("teststreamer")


@pytest.mark.asyncio
async def test_get_stream_data_offline():

    monitor = twitch_monitor.TwitchMonitor(object(), object())

    class FakeResponse:

        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            pass

        def raise_for_status(self):
            pass

        async def json(self):
            return {"data": []}

    class FakeSession:

        def get(self, url, headers):
            return FakeResponse()

    monitor._session = FakeSession()

    result = await monitor.get_stream_data("teststreamer")

    assert result == {"data": []}


@pytest.mark.asyncio
async def test_get_stream_data_without_session():

    monitor = twitch_monitor.TwitchMonitor(object(), object())

    with pytest.raises(RuntimeError, match="Twitch session is not initialized"):
        await monitor.get_stream_data("teststreamer")


@pytest.mark.asyncio
async def test_get_access_token_success():

    monitor = twitch_monitor.TwitchMonitor(object(), object())

    class FakeResponse:

        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            pass

        def raise_for_status(self):
            pass

        async def json(self):
            return {"access_token": "new-test-token"}

    class FakeSession:

        def post(self, url, params):

            assert url == "https://id.twitch.tv/oauth2/token"

            assert params["client_id"] == twitch_monitor.TWITCH_CLIENT_ID

            assert params["client_secret"] == (twitch_monitor.TWITCH_CLIENT_SECRET)

            assert params["grant_type"] == "client_credentials"

            return FakeResponse()

    monitor._session = FakeSession()
    monitor._access_token = None

    await monitor.get_access_token()

    assert monitor._access_token == "new-test-token"

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config


def test_friend_group_chat_id_is_optional(monkeypatch):
    # Unset: the Twitch side must work without it.
    monkeypatch.delenv("FRIEND_GROUP_CHAT_ID", raising=False)
    importlib.reload(config)
    assert config.FRIEND_GROUP_CHAT_ID is None

    monkeypatch.setenv("FRIEND_GROUP_CHAT_ID", "-100123456")
    importlib.reload(config)
    assert config.FRIEND_GROUP_CHAT_ID == "-100123456"

    # Leave the module as the unset state for anything after this test.
    monkeypatch.delenv("FRIEND_GROUP_CHAT_ID", raising=False)
    importlib.reload(config)
    assert config.FRIEND_GROUP_CHAT_ID is None

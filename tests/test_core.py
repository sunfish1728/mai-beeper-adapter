from __future__ import annotations

import ast
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from maibot_sdk import PluginContext, PluginPaths

from mai_beeper_adapter.core import MaiBeeperAdapterPlugin


class FakeGateway:
    def __init__(self) -> None:
        self.states: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []

    async def update_state(self, **kwargs: Any) -> None:
        self.states.append(kwargs)

    async def route_message(self, **kwargs: Any) -> bool:
        self.messages.append(kwargs)
        return True


class FakeClient:
    def __init__(self) -> None:
        self.uploads: list[tuple[bytes, str, str]] = []
        self.sends: list[dict[str, Any]] = []

    async def upload_file(self, data: bytes, file_name: str, mime_type: str) -> dict[str, Any]:
        self.uploads.append((data, file_name, mime_type))
        return {
            "uploadID": f"upload-{len(self.uploads)}",
            "fileName": file_name,
            "mimeType": mime_type,
            "width": 64,
            "height": 32,
        }

    async def send_message(self, chat_id: str, **kwargs: Any) -> dict[str, Any]:
        payload = {"chat_id": chat_id, **kwargs}
        self.sends.append(payload)
        return {"pendingMessageID": f"pending-{len(self.sends)}"}


class FakeSyncClient(FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.pages: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, Any]] = []

    async def list_messages(self, chat_id: str, *, cursor: str = "", direction: str = "before") -> dict[str, Any]:
        self.list_calls.append({"chat_id": chat_id, "cursor": cursor, "direction": direction})
        return self.pages.pop(0)


class FakeDiscoveryClient(FakeSyncClient):
    def __init__(self) -> None:
        super().__init__()
        self.chat_pages: list[dict[str, Any]] = []

    async def list_chats(self) -> dict[str, Any]:
        return self.chat_pages.pop(0)

    async def get_chat(self, chat_id: str) -> dict[str, Any]:
        return {"id": chat_id, "title": chat_id, "type": "single"}


def configured_plugin(tmp_path: Path) -> tuple[MaiBeeperAdapterPlugin, FakeGateway]:
    plugin = MaiBeeperAdapterPlugin()
    gateway = FakeGateway()
    fake_context = SimpleNamespace(
        gateway=gateway,
        paths=PluginPaths(data_dir=tmp_path / "data", runtime_dir=tmp_path / "runtime"),
        logger=SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        ),
    )
    plugin._set_context(cast(PluginContext, fake_context))
    plugin.set_plugin_config(
        {
            "plugin": {"enabled": False, "config_version": "1.0.0"},
            "beeper": {"chat_names": ["測試聊天"], "pairing_phrase": "#MaiBot配對5827"},
        }
    )
    plugin._paired_chats = {"測試聊天": "chat-1"}
    return plugin, gateway


@pytest.mark.asyncio
async def test_disabled_lifecycle_reports_not_ready(tmp_path: Path) -> None:
    plugin, gateway = configured_plugin(tmp_path)
    await plugin.on_load()
    assert gateway.states[-1]["ready"] is False
    assert gateway.states[-1]["metadata"]["reason"] == "插件未啟用"


@pytest.mark.asyncio
async def test_outbound_text_and_multiple_images_preserve_order(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    client = FakeClient()
    plugin._client = cast(Any, client)
    results = await plugin._send_outbound(
        "chat-1",
        {
            "raw_message": [
                {"type": "reply", "data": {"target_message_id": "original"}},
                {"type": "text", "data": "第一張"},
                {
                    "type": "image",
                    "data": {"mime_type": "image/png", "file_name": "one.png"},
                    "binary_data_base64": "b25l",
                },
                {"type": "text", "data": "第二張"},
                {
                    "type": "image",
                    "data": {"mime_type": "image/jpeg", "file_name": "two.jpg"},
                    "binary_data_base64": "dHdv",
                },
                {"type": "text", "data": "結尾"},
            ]
        },
    )
    assert len(results) == 3
    assert client.uploads == [(b"one", "one.png", "image/png"), (b"two", "two.jpg", "image/jpeg")]
    assert client.sends[0]["text"] == "第一張"
    assert client.sends[0]["reply_to_message_id"] == "original"
    assert client.sends[0]["attachment"]["uploadID"] == "upload-1"
    assert client.sends[1]["text"] == "第二張"
    assert client.sends[1]["reply_to_message_id"] == ""
    assert client.sends[2]["text"] == "結尾"


@pytest.mark.asyncio
async def test_outbound_voice_base64_is_uploaded_as_audio_attachment(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    client = FakeClient()
    plugin._client = cast(Any, client)

    results = await plugin._send_outbound(
        "chat-1",
        {
            "raw_message": [
                {
                    "type": "voice",
                    "data": {"mime_type": "audio/wav", "file_name": "voice.wav"},
                    "binary_data_base64": "UklGRg==",
                }
            ]
        },
    )

    assert len(results) == 1
    assert client.uploads == [(b"RIFF", "voice.wav", "audio/wav")]
    assert client.sends[0]["attachment"]["type"] == "audio"


def test_outbound_chat_id_prefers_beeper_specific_target() -> None:
    target = MaiBeeperAdapterPlugin._outbound_chat_id(
        {
            "message_info": {
                "additional_config": {
                    "beeper_chat_id": "right-chat",
                    "platform_io_target_user_id": "wrong-user",
                },
                "group_info": {"group_id": "wrong-group"},
            }
        },
        {"chat_id": "route-chat"},
    )
    assert target == "right-chat"


def test_sync_state_round_trip(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    plugin._cursors = {"chat-1": "cursor-9"}
    plugin._initialized_chats = {"chat-1", "empty-chat"}
    plugin._paired_chats = {"測試聊天": "chat-1"}
    plugin._save_state()

    restored, _ = configured_plugin(tmp_path)
    restored._load_state()
    assert restored._cursors == {"chat-1": "cursor-9"}
    assert restored._initialized_chats == {"chat-1"}
    assert restored._paired_chats == {"測試聊天": "chat-1"}


@pytest.mark.asyncio
async def test_chat_name_is_not_allowed_until_new_pairing_phrase_is_seen(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    plugin.set_plugin_config(
        {
            "plugin": {"enabled": False, "config_version": "1.0.0"},
            "beeper": {"chat_names": ["家人群組"], "pairing_phrase": "#MaiBot配對5827"},
        }
    )
    plugin._paired_chats = {}
    client = FakeDiscoveryClient()
    client.chat_pages = [
        {"items": [{"id": "family-chat", "title": "家人群組", "preview": {"id": "old", "text": "早安"}}]},
        {
            "items": [
                {
                    "id": "family-chat",
                    "title": "家人群組",
                    "preview": {"id": "pair", "text": "#MaiBot配對5827"},
                }
            ]
        },
    ]
    plugin._client = cast(Any, client)

    await plugin._refresh_chat_cache()
    assert plugin._allowed_chat_ids() == set()
    await plugin._refresh_chat_cache(scan_pairing=True)

    assert plugin._allowed_chat_ids() == {"family-chat"}
    assert plugin._paired_chats == {"家人群組": "family-chat"}


@pytest.mark.asyncio
async def test_pairing_requires_configured_exact_chat_name(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    plugin.set_plugin_config(
        {
            "plugin": {"enabled": False, "config_version": "1.0.0"},
            "beeper": {"chat_names": ["正確聊天"], "pairing_phrase": "#MaiBot配對5827"},
        }
    )
    plugin._paired_chats = {}
    client = FakeDiscoveryClient()
    client.chat_pages = [
        {
            "items": [
                {
                    "id": "chat-old",
                    "title": "正確聊天",
                    "preview": {"id": "old-preview", "text": "#MaiBot配對5827"},
                }
            ]
        },
        {
            "items": [
                {
                    "id": "wrong-chat",
                    "title": "未設定聊天",
                    "preview": {"id": "wrong-preview", "text": "#MaiBot配對5827"},
                }
            ]
        },
        {
            "items": [
                {
                    "id": "chat-new",
                    "title": "正確聊天",
                    "preview": {"id": "new-preview", "text": "#MaiBot配對5827"},
                }
            ]
        },
    ]
    plugin._client = cast(Any, client)

    await plugin._refresh_chat_cache()
    assert plugin._paired_chats == {}
    await plugin._refresh_chat_cache(scan_pairing=True)
    assert plugin._paired_chats == {}
    await plugin._refresh_chat_cache(scan_pairing=True)

    assert plugin._paired_chats == {"正確聊天": "chat-new"}
    assert plugin._allowed_chat_ids() == {"chat-new"}
    restored, _ = configured_plugin(tmp_path)
    restored.set_plugin_config(
        {
            "plugin": {"enabled": False, "config_version": "1.0.0"},
            "beeper": {"chat_names": ["正確聊天"], "pairing_phrase": "#MaiBot配對5827"},
        }
    )
    restored._load_state()
    assert restored._paired_chats == {"正確聊天": "chat-new"}


@pytest.mark.asyncio
async def test_first_enable_sets_cursor_without_replaying_then_routes_new_message(tmp_path: Path) -> None:
    plugin, gateway = configured_plugin(tmp_path)
    client = FakeSyncClient()
    client.pages = [
        {
            "items": [
                {
                    "id": "old-message",
                    "chatID": "chat-1",
                    "senderID": "old-user",
                    "text": "這是以前的訊息",
                }
            ],
            "hasMore": False,
            "newestCursor": "cursor-now",
        },
        {
            "items": [
                {
                    "id": "new-message",
                    "accountID": "signal-account",
                    "chatID": "chat-1",
                    "senderID": "new-user",
                    "senderName": "新訊息使用者",
                    "timestamp": "2026-08-28T12:00:00Z",
                    "text": "這是新增的訊息",
                    "isSender": False,
                    "attachments": [],
                }
            ],
            "hasMore": False,
            "newestCursor": "cursor-next",
        },
    ]
    plugin._client = cast(Any, client)
    plugin._chat_cache["chat-1"] = {"id": "chat-1", "title": "測試私聊", "type": "single"}

    await plugin._initialize_new_chats()
    assert gateway.messages == []
    assert plugin._cursors["chat-1"] == "cursor-now"

    await plugin._reconcile_chat("chat-1")
    assert client.list_calls[-1] == {"chat_id": "chat-1", "cursor": "cursor-now", "direction": "after"}
    assert len(gateway.messages) == 1
    assert gateway.messages[0]["message"]["message_id"] == "new-message"
    assert gateway.messages[0]["route_metadata"]["self_id"] == "beeper-desktop"
    assert plugin._cursors["chat-1"] == "cursor-next"


@pytest.mark.asyncio
async def test_gateway_blocks_outbound_chat_outside_allowlist(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    client = FakeClient()
    plugin._client = cast(Any, client)
    plugin._ready = True
    result = await plugin.handle_beeper_gateway(
        {
            "message_info": {"additional_config": {"beeper_chat_id": "not-allowed"}},
            "raw_message": [{"type": "text", "data": "不應送出"}],
        }
    )
    assert result["success"] is False
    assert "不在 Beeper 白名單" in result["error"]
    assert client.sends == []


@pytest.mark.asyncio
async def test_removing_chat_name_revokes_saved_id_and_stops_inbound(tmp_path: Path) -> None:
    plugin, gateway = configured_plugin(tmp_path)
    plugin._initialized_chats = {"chat-1"}
    plugin._cursors = {"chat-1": "cursor-old"}
    plugin._save_state()

    await plugin.on_config_update(
        "self",
        {
            "plugin": {"enabled": False, "config_version": "1.0.0"},
            "beeper": {"chat_names": [], "pairing_phrase": "#MaiBot配對5827"},
        },
        "1.0.0",
    )

    assert plugin._allowed_chat_ids() == set()
    assert plugin._paired_chats == {}
    assert "chat-1" not in plugin._initialized_chats
    assert "chat-1" not in plugin._cursors

    plugin._client = cast(Any, FakeClient())
    await plugin._route_inbound(
        {
            "id": "message-after-removal",
            "chatID": "chat-1",
            "senderID": "sender-1",
            "text": "不應再收到",
            "isSender": False,
            "attachments": [],
        }
    )
    assert gateway.messages == []


@pytest.mark.asyncio
async def test_inbound_route_matches_registered_gateway_route(tmp_path: Path) -> None:
    plugin, gateway = configured_plugin(tmp_path)
    plugin._client = cast(Any, FakeClient())
    plugin._chat_cache["chat-1"] = {"id": "chat-1", "title": "測試聊天", "type": "single"}
    await plugin._set_ready(True)

    await plugin._route_inbound(
        {
            "id": "incoming-1",
            "accountID": "facebook-account",
            "chatID": "chat-1",
            "senderID": "sender-1",
            "senderName": "測試使用者",
            "timestamp": "2026-08-28T15:53:52Z",
            "text": "測試訊息",
            "isSender": False,
            "attachments": [],
        }
    )

    registered = gateway.states[-1]
    inbound = gateway.messages[-1]["route_metadata"]
    assert inbound["self_id"] == registered["account_id"]
    assert inbound["connection_id"] == registered["scope"]


@pytest.mark.asyncio
async def test_inbound_audio_is_routed_as_voice_segment(tmp_path: Path) -> None:
    plugin, gateway = configured_plugin(tmp_path)
    plugin._client = cast(Any, FakeClient())
    plugin._chat_cache["chat-1"] = {"id": "chat-1", "title": "測試聊天", "type": "single"}
    audio_path = tmp_path / "voice.ogg"
    audio_path.write_bytes(b"OggS-audio")

    await plugin._route_inbound(
        {
            "id": "incoming-voice",
            "accountID": "facebook-account",
            "chatID": "chat-1",
            "senderID": "sender-1",
            "senderName": "測試使用者",
            "timestamp": "2026-08-30T02:38:33Z",
            "text": "",
            "isSender": False,
            "attachments": [
                {
                    "id": "attachment-opaque-id",
                    "type": "audio",
                    "fileName": "voice.ogg",
                    "mimeType": "audio/ogg",
                    "srcURL": str(audio_path),
                    "isVoiceNote": True,
                }
            ],
        }
    )

    raw_message = gateway.messages[-1]["message"]["raw_message"]
    assert raw_message[0]["type"] == "voice"
    assert raw_message[0]["data"]["mime_type"] == "audio/ogg"
    assert raw_message[0]["data"]["is_voice_note"] is True
    assert raw_message[0]["binary_data_base64"] == "T2dnUy1hdWRpbw=="


async def receive_private(plugin: MaiBeeperAdapterPlugin, chat_id: str = "chat-1", sender: str = "sender-1") -> None:
    plugin._chat_cache[chat_id] = {"id": chat_id, "title": "測試聊天", "type": "single"}
    await plugin._route_inbound(
        {"id": f"incoming-{chat_id}", "chatID": chat_id, "senderID": sender, "text": "你好"}
    )


def private_reply(sender: str = "sender-1", **additional: str) -> dict[str, Any]:
    # MaiBot 1.2 rebuilds reply metadata from the session, dropping beeper_chat_id.
    return {
        "message_info": {"additional_config": {"platform_io_target_user_id": sender, **additional}},
        "raw_message": [{"type": "text", "data": "你好"}],
    }


@pytest.mark.asyncio
async def test_private_reply_resolves_sender_to_paired_chat(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    client = FakeClient()
    plugin._client = cast(Any, client)
    plugin._ready = True
    await receive_private(plugin)
    result = await plugin.handle_beeper_gateway(message=private_reply())
    assert result["success"] is True, result
    assert client.sends[0]["chat_id"] == "chat-1"


@pytest.mark.asyncio
async def test_private_reply_mapping_survives_reload(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    await receive_private(plugin)
    restored, _ = configured_plugin(tmp_path)
    restored._load_state()
    client = FakeClient()
    restored._client = cast(Any, client)
    restored._ready = True
    result = await restored.handle_beeper_gateway(message=private_reply())
    assert result["success"] is True, result
    assert client.sends[0]["chat_id"] == "chat-1"


@pytest.mark.asyncio
async def test_deleted_private_mapping_is_not_reused_when_name_is_added_back(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    await receive_private(plugin)
    plugin._revoke_chat_names({"測試聊天"})
    plugin._paired_chats = {"測試聊天": "chat-1"}
    client = FakeClient()
    plugin._client = cast(Any, client)
    plugin._ready = True
    result = await plugin.handle_beeper_gateway(message=private_reply())
    assert result["success"] is False
    assert client.sends == []


@pytest.mark.asyncio
async def test_explicit_removed_chat_does_not_fall_back_to_private_mapping(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    await receive_private(plugin)
    client = FakeClient()
    plugin._client = cast(Any, client)
    plugin._ready = True
    result = await plugin.handle_beeper_gateway(message=private_reply(beeper_chat_id="removed-chat"))
    assert result["success"] is False
    assert client.sends == []


@pytest.mark.asyncio
async def test_group_sender_does_not_create_private_reply_mapping(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    plugin._chat_cache["chat-1"] = {"id": "chat-1", "type": "group"}
    await plugin._route_inbound({"id": "group-message", "chatID": "chat-1", "senderID": "sender-1", "text": "hi"})
    client = FakeClient()
    plugin._client = cast(Any, client)
    plugin._ready = True
    result = await plugin.handle_beeper_gateway(message=private_reply())
    assert result["success"] is False
    assert client.sends == []


@pytest.mark.asyncio
async def test_ambiguous_private_sender_is_not_sent_to_arbitrary_chat(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    config = plugin.get_plugin_config_data()
    config["beeper"]["chat_names"] = ["測試聊天", "另一個私聊"]
    plugin.set_plugin_config(config)
    plugin._paired_chats["另一個私聊"] = "chat-2"
    await receive_private(plugin, "chat-1")
    await receive_private(plugin, "chat-2")
    client = FakeClient()
    plugin._client = cast(Any, client)
    plugin._ready = True
    result = await plugin.handle_beeper_gateway(message=private_reply())
    assert result["success"] is False
    assert "多個" in result["error"]
    assert client.sends == []


@pytest.mark.asyncio
async def test_private_mapping_is_pruned_on_config_reload(tmp_path: Path) -> None:
    plugin, _ = configured_plugin(tmp_path)
    await receive_private(plugin)
    restored, _ = configured_plugin(tmp_path)
    config = restored.get_plugin_config_data()
    config["beeper"]["chat_names"] = []
    restored.set_plugin_config(config)
    restored._load_state()
    assert restored._private_chat_users == {}
    assert restored._paired_chats == {}


@pytest.mark.asyncio
async def test_private_reply_through_installed_host_metadata(tmp_path: Path) -> None:
    host_root = os.environ.get("MAIBOT_HOST_ROOT")
    if not host_root:
        pytest.skip("Set MAIBOT_HOST_ROOT to replay the installed MaiBot send boundary")
    namespace: dict[str, Any] = {}
    # Execute the actual Host helpers without importing Host startup/database side effects.
    for relative, name in (
        ("src/platform_io/route_key_factory.py", "RouteKeyFactory"),
        ("src/services/send_service.py", "_inherit_platform_io_route_metadata"),
    ):
        path = Path(host_root) / relative
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        node = next(item for item in tree.body if getattr(item, "name", None) == name)
        future = ast.parse("from __future__ import annotations").body[0]
        exec(compile(ast.Module(body=[future, node], type_ignores=[]), str(path), "exec"), namespace)
    plugin, gateway = configured_plugin(tmp_path)
    await receive_private(plugin)
    incoming = gateway.messages[-1]["message"]
    stream = SimpleNamespace(
        user_id=incoming["message_info"]["user_info"]["user_id"],
        group_id=None,
        context=SimpleNamespace(message=SimpleNamespace(
            message_info=SimpleNamespace(additional_config=incoming["message_info"]["additional_config"])
        )),
    )
    outgoing = private_reply()
    outgoing["message_info"]["additional_config"] = namespace["_inherit_platform_io_route_metadata"](stream)
    client = FakeClient()
    plugin._client = cast(Any, client)
    plugin._ready = True
    result = await plugin.handle_beeper_gateway(
        message=outgoing,
        route={"platform": "beeper", "account_id": "beeper-desktop", "scope": "beeper-desktop"},
    )
    assert result["success"] is True, result
    assert client.sends[0]["chat_id"] == "chat-1"

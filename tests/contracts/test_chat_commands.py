"""命令监听总开关与工作台配置的持久化一致性。"""

from unittest.mock import AsyncMock, call

import json

import pytest

from maimai_tts_contract.infrastructure.storage import ConfigStore


@pytest.mark.asyncio
async def test_commit_error_restores_command_listening(tmp_path, monkeypatch):
    store = ConfigStore(tmp_path)
    snapshot = store.snapshot()
    snapshot["feature"]["command_enabled"] = False
    sync = AsyncMock()

    def reject_write(_):
        raise OSError("test configuration write failure")

    monkeypatch.setattr(store, "_write", reject_write)
    with pytest.raises(OSError, match="test configuration write failure"):
        await store.save(snapshot, 0, sync_chat_commands=sync)

    assert store.features.command_enabled and store.config.revision == 0
    assert sync.await_args_list == [call(False), call(True)]



@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listen", "speech", "expected"), [(True, True, True), (False, True, False), (True, False, False)],
)
async def test_saved_commands_use_a_single_switch(tmp_path, listen, speech, expected):
    store = ConfigStore(tmp_path)
    store.path.write_text(
        json.dumps({"feature": {"chat_commands_enabled": listen, "command_enabled": speech}}), encoding="utf-8",
    )

    await store.load()

    features = store.snapshot()["feature"]
    assert features["command_enabled"] is expected
    assert "chat_commands_enabled" not in features

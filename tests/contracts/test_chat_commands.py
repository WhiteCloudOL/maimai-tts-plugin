"""命令监听总开关与工作台配置的持久化一致性。"""

from unittest.mock import AsyncMock, call

import pytest

from maimai_tts_contract.infrastructure.storage import ConfigStore


@pytest.mark.asyncio
async def test_commit_error_restores_command_listening(tmp_path, monkeypatch):
    store = ConfigStore(tmp_path)
    snapshot = store.snapshot()
    snapshot["feature"]["chat_commands_enabled"] = False
    sync = AsyncMock()

    def reject_write(_):
        raise OSError("test configuration write failure")

    monkeypatch.setattr(store, "_write", reject_write)
    with pytest.raises(OSError, match="test configuration write failure"):
        await store.save(snapshot, 0, sync_chat_commands=sync)

    assert store.features.chat_commands_enabled and store.config.revision == 0
    assert sync.await_args_list == [call(False), call(True)]

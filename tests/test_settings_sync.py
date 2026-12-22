import pytest
from unittest.mock import AsyncMock
from aiogram.methods import SetMySettings
from aiogram.types import BotFullInfo

from savebox.platform10.settings_sync import desired_settings, sync_bot_settings


def me(**kw):
    base = dict(id=1, is_bot=True, first_name="SaveBox", username="savebox_bot")
    for name, field in BotFullInfo.model_fields.items():
        if name not in base and field.is_required():
            base[name] = False
    base.update(can_join_groups=True)
    base.update(kw)
    return BotFullInfo(**base)


def test_desired_settings_reads_only_set_vars():
    env = {"TG_SUPPORTS_GUEST_QUERIES": "1", "TG_CAN_JOIN_GROUPS": "", "TG_READ_ALL_GROUP_MESSAGES": "0"}
    assert desired_settings(env) == {"supports_guest_queries": True, "can_read_all_group_messages": False}


def test_desired_settings_rejects_garbage():
    with pytest.raises(ValueError):
        desired_settings({"TG_SUPPORTS_GUEST_QUERIES": "maybe"})


@pytest.mark.asyncio
async def test_no_call_when_already_matching():
    bot = AsyncMock()
    bot.get_me.return_value = me(supports_guest_queries=True)
    assert await sync_bot_settings(bot, {"supports_guest_queries": True}) is True
    bot.assert_not_awaited()


@pytest.mark.asyncio
async def test_calls_with_only_changed_fields():
    bot = AsyncMock()
    bot.get_me.return_value = me()
    ok = await sync_bot_settings(bot, {"supports_guest_queries": True, "can_join_groups": True})
    assert ok is True
    (method,), _ = bot.call_args
    assert isinstance(method, SetMySettings)
    assert method.supports_guest_queries is True
    assert method.can_join_groups is None  # unchanged → not sent


@pytest.mark.asyncio
async def test_api_error_does_not_crash_startup():
    bot = AsyncMock()
    bot.get_me.return_value = me()
    bot.side_effect = RuntimeError("Bad Request")
    assert await sync_bot_settings(bot, {"supports_guest_queries": True}) is False


@pytest.mark.asyncio
async def test_empty_desired_is_noop():
    bot = AsyncMock()
    assert await sync_bot_settings(bot, {}) is True
    bot.get_me.assert_not_awaited()

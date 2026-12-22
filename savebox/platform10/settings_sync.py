"""Keep bot settings in code via setMySettings (Bot API 10.5).

Before 10.5 these switches lived only in BotFather; now a deploy can set them,
so staging and production bots stay identical and a rollback is a config change.
"""
from __future__ import annotations

import logging
from typing import Mapping

from aiogram.methods import SetMySettings

log = logging.getLogger(__name__)

# env var -> SetMySettings / BotFullInfo field
ENV_TO_FIELD = {
    "TG_SUPPORTS_GUEST_QUERIES": "supports_guest_queries",
    "TG_CAN_JOIN_GROUPS": "can_join_groups",
    "TG_READ_ALL_GROUP_MESSAGES": "can_read_all_group_messages",  # False = privacy mode on
    "TG_SUPPORTS_INLINE": "supports_inline_queries",
}

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def desired_settings(env: Mapping[str, str]) -> dict[str, bool]:
    """Read only variables that are set; empty/missing means 'leave as is'."""
    out: dict[str, bool] = {}
    for var, field in ENV_TO_FIELD.items():
        raw = (env.get(var) or "").strip().lower()
        if not raw:
            continue
        if raw in _TRUE:
            out[field] = True
        elif raw in _FALSE:
            out[field] = False
        else:
            raise ValueError(f"{var} must be 0/1, got {raw!r}")
    return out


async def sync_bot_settings(bot, desired: Mapping[str, bool]) -> bool:
    """Send only fields that differ from getMe(). Never raises: startup must not fail."""
    if not desired:
        return True
    try:
        me = await bot.get_me()
        changed = {k: v for k, v in desired.items() if getattr(me, k, None) != v}
        if not changed:
            log.info("bot settings already in sync")
            return True
        await bot(SetMySettings(**changed))
        log.info("bot settings updated: %s", changed)
        return True
    except Exception as exc:  # API/network error must not stop the bot
        log.warning("bot settings sync failed: %s", exc)
        return False

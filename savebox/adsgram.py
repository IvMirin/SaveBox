"""AdsGram: an ad network for Telegram bots. It fills the ad slot when no direct sponsor is running.
Docs: https://docs.adsgram.ai/bots/block-integration (checked 2026-12-22). The answer when there is no ad is not
documented, so anything that is not a complete ad means "no ad"."""
import logging
from dataclasses import dataclass

import aiohttp

log = logging.getLogger("savebox")

API_URL = "https://api.adsgram.ai/advbot"


@dataclass(frozen=True)
class NetAd:
    text: str
    image: str
    buttons: tuple  # ((label, https link), ...)


def parse_ad(raw):
    if not isinstance(raw, dict):
        return None
    word = lambda key: raw[key].strip() if isinstance(raw.get(key), str) else ""  # noqa: E731
    link = lambda key: word(key) if word(key).startswith("https://") else ""  # noqa: E731
    if not word("text_html") or not link("click_url"):
        return None
    buttons = [(word("button_name")[:64] or "➡️", link("click_url"))]
    if link("reward_url") and word("button_reward_name"):
        buttons.append((word("button_reward_name")[:64], link("reward_url")))
    return NetAd(word("text_html"), link("image_url"), tuple(buttons))


async def fetch_ad(block: int, token: str, user_id: int, lang: str):
    """One ad for this user, or None. Never raises and never takes long: an ad must not delay anything."""
    query = {"tgid": str(user_id), "blockid": str(block), "language": lang}
    if token:
        query["token"] = token
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as http:
            async with http.get(API_URL, params=query) as r:
                if r.status != 200:
                    log.info("ad network: HTTP %s", r.status)
                    return None
                return parse_ad(await r.json(content_type=None))
    except (aiohttp.ClientError, TimeoutError, ValueError) as e:  # never log the URL: it has the token
        log.info("ad network: %s", type(e).__name__)
        return None

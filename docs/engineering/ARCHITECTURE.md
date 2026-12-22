# Architecture

One Python process (bot and, optionally, the page), SQLite, no Redis/Celery/Kubernetes. Scale only after measured demand.

```
Telegram update
 → pick URL (private: any message; group: /dl, @mention, reply)
 → App.submit: one queue per user, one download at a time (3 waiting on Free, 10 on PRO);
   links refused by the paywall wait in memory and are delivered from App.paid
 → resolve_url: every redirect hop validated against SSRF, max 5 hops     [thread]
 → YouTube rule, layer 1 (link): full video on the free plan → PRO offer, nothing spent
 → one active download per user → atomic quota reservation (pro / daily / bonus; paid-only: pro / bonus)
 → file_id cache hit? → send at once (no download, no bandwidth)
 → priority slots (PRO first) → yt-dlp: inspect formats, pick best that fits,
   refuse known-too-large before downloading, size + time guard            [thread]
   YouTube rule, layer 2 (match_filter on metadata): free + YouTube extractor + longer than 3 min → refund, PRO offer
 → sendVideo / sendAudio / sendDocument → remember file_id
 → temp dir removed → refund on failure → events table
 → free private chat: at most ONE extra message —
   quota ran out > PRO offer (10th file, then every 5th) > sponsor ad

guest mode (Bot API 10.0, off by default): "@bot <link>" in any chat → placeholder → same quota, YouTube rule,
 slots and download → upload to a staging channel → edit the placeholder into the file → cleanup

group notices (limit, YouTube, cap, busy) → ephemeral message for the asker only, plain reply if refused

page (WEB_SERVER=1, behind Caddy): POST /api/get → same quota, YouTube rule, SSRF checks and slots (visitors last)
 → GET /api/job/<id> until ready → /file/<id> (only for the same browser, 10 min) → copy to the connected chat

picture without a link → Claude Haiku copies the address or the title → link: normal flow;
 title on YouTube/SoundCloud: yt-dlp search → one button to confirm; otherwise a hint

push_loop (every 15 min, inside PUSH_HOURS_UTC, PUSH_ENABLED=0 by default): running push ads →
 free, active, not opted out, not blocked users without a push this week → 20 msg/s
```

| Module | Role |
|---|---|
| `savebox/config.py` | settings, products and prices |
| `savebox/db.py` | users, quota, payments, referrals, cache, events, `/stats`; in-place schema upgrades |
| `savebox/media.py` | URL safety, redirects, format choice, download, failure reasons |
| `savebox/priority.py` | PRO-first queue |
| `savebox/i18n.py` | all user texts, 13 languages |
| `savebox/web.py`, `web/download.js` | the page that downloads by itself |
| `savebox/vision.py` | screenshot → link |
| `savebox/adsgram.py` | ad network, when there is no direct sponsor |
| `web/`, `scripts/build_web.py` | static page per language; packs a link into `t.me/<bot>?start=u_…` |
| `savebox/platform10/` | Bot API 10.x: guest mode handler, `setMySettings` sync |
| `savebox/bot.py` | handlers, shop, payments, ads, upsell, push rounds, admin panel, reminders |

Tables: `users`, `payments`, `referrals`, `events`, `cache`, `ads`, `ad_sends`, `web_sessions` (hashes only). No links and no media are stored.

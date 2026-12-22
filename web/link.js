// Turns a video link into a Telegram link that opens the bot with it. Same rules as savebox/media.py (link_to_start).
const START_MAX = 64; // Telegram: a start parameter is at most 64 characters of A-Z a-z 0-9 _ -
const TRACKING = /^(utm_\w+|si|pp|igsh|igshid|fbclid|gclid|feature|ab_channel|is_from_webapp|sender_device|share_id|ref_src|ref_url)$/;

export function findLink(text) {
  const match = /https?:\/\/[^\s<>]+/i.exec(text || "")
    || /(?<![\w@./:-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,24}\/[^\s<>]+/i.exec(text || ""); // typed without https://
  if (!match) return null;
  try {
    const url = new URL(match[0].replace(/^(?!https?:)/i, "https://").replace(/[.,;:!?)\]}»"']+$/, ""));
    for (const key of [...url.searchParams.keys()]) if (TRACKING.test(key)) url.searchParams.delete(key);
    url.hash = "";
    return url.hostname.includes(".") ? url.href : null;
  } catch {
    return null;
  }
}

export function toStart(link) {
  if (!/^https:\/\//i.test(link)) return null;
  const bytes = new TextEncoder().encode(link.slice(8).replace(/^www\./i, "").replace(/\/$/, ""));
  const token = "u_" + btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return token.length <= START_MAX ? token : null;
}

// direct: the bot gets the link by itself after Start. Otherwise the link is only pre-typed in the chat.
export function botLink(bot, link) {
  const token = toStart(link);
  return token
    ? { href: `https://t.me/${bot}?start=${token}`, direct: true }
    : { href: `https://t.me/${bot}?text=${encodeURIComponent(link)}`, direct: false };
}

// The page as a downloader (savebox/web.py): link -> file in this browser, plus a copy in Telegram when connected.
import { findLink } from "./link.js";

const $ = (id) => document.getElementById(id);
const root = new URL(".", import.meta.url).href;
const lang = document.documentElement.lang;
const msg = $("msg");
let running = false; // one download at a time: a second click must not lose the file of the first one
let known = null; // the last answer of /api/me; null = this browser has no key yet
let retry = null; // the link that was refused: tried again right after Telegram is connected

const store = { // storage may be closed in private windows
  get: (k) => { try { return localStorage.getItem(k); } catch { return null; } },
  set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* the choice lives until the page is closed */ } },
};
const audio = () => document.querySelector("[name=kind]:checked").value === "audio";
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

async function call(path, body) {
  const post = body && { method: "POST", headers: { "Content-Type": "application/json", "X-SaveBox": "1" }, body: JSON.stringify(body) };
  const answer = await fetch(root + "api/" + path, post || {});
  if (!answer.ok) throw new Error(String(answer.status));
  return answer.json();
}

function show(state, mood = { work: "work", ready: "done" }[state] || "") {
  $("box").dataset.mood = mood; // Boxy, style.css
  $("go").disabled = state === "work";
  $("bar").hidden = state !== "work";
  $("result").hidden = state !== "ready";
  $("pro").hidden = true;
}

async function account() {
  const me = known = await call("me");
  $("account").hidden = false;
  $("guest").hidden = me.user;
  $("member").hidden = !me.user;
  if (me.user) {
    const day = me.until && new Date(me.until).toLocaleDateString(lang);
    $("plan").textContent = me.pro ? $("plan").dataset[me.renew ? "renew" : "until"].replace("{date}", day) : $("plan").dataset.free;
  }
  $("bills").hidden = !me.paid;
  $("left").textContent = me.left === null ? "" : $("left").dataset.text.replace("{n}", me.left);
  return me;
}

function refused(answer, link) {
  show("", answer.action ? "" : "fail"); // a limit is not a failure
  msg.textContent = answer.message;
  retry = answer.action ? link : null;
  if (answer.action === "pro") {
    $("pro").href = answer.href || $("pro").dataset.href;
    $("pro").hidden = false;
  }
  if (answer.action) $("account").scrollIntoView({ block: "nearest" });
}

function advert(ad) {
  $("ad").hidden = !ad;
  if (!ad) return;
  const [label, text, button] = $("ad").children;
  $("ad").querySelector?.("iframe")?.remove();
  label.textContent = ad.label;
  text.textContent = ad.text || "";
  button.hidden = !ad.url;
  if (ad.url) {
    button.textContent = ad.button;
    button.href = ad.url;
  } else { // an ad network: its code lives in a sandbox, see AD_HEADERS in savebox/web.py
    const frame = document.createElement("iframe");
    frame.title = ad.label;
    frame.setAttribute("sandbox", "allow-scripts allow-popups allow-popups-to-escape-sandbox");
    frame.src = root + ad.frame;
    $("ad").append(frame);
  }
}

async function give(ready) { // the ad of the free plan is seen first, then the file is saved by itself
  const save = $("save");
  show("ready");
  advert(ready.ad);
  save.removeAttribute("href");
  msg.textContent = "";
  $("go").disabled = ready.wait > 0; // the next link waits until this file is saved
  for (let s = ready.wait; s > 0; s--) {
    save.textContent = save.dataset.soon.replace("{n}", s);
    await sleep(1000);
  }
  $("go").disabled = false;
  save.textContent = save.dataset.text;
  save.href = root + ready.file.slice(1);
  save.download = ready.name;
  msg.textContent = msg.dataset.ready;
  save.click();
}

async function download(link) {
  if (running) return;
  running = true;
  retry = null;
  show("work");
  $("bar").removeAttribute("value");
  msg.textContent = msg.dataset.work;
  let lost = 0, saved = false;
  try {
    if (!known) await account(); // the first try may have failed: without its key the server refuses the browser
    const job = await call("get", {
      url: link, lang, copy: $("copyto").checked, audio: audio(),
    });
    if (job.state === "error") return refused(job, link);
    for (;;) {
      let now;
      try {
        now = await call("job/" + job.id);
        lost = 0;
      } catch (e) {
        if (++lost > 8 || e.message === "404") throw e; // a phone may lose the network for a moment
        await sleep(2000);
        continue;
      }
      if (now.state === "error") { refused(now, link); break; }
      if (now.state === "ready") {
        if (!saved) {
          saved = true;
          await give(now);
          running = false; // the file is here; the copy may still be on its way
        }
        if (running) return; // the next download has started meanwhile
        $("sent").textContent = now.sent ? $("sent").dataset[now.sent] : "";
        if (now.sent !== "sending") break;
      } else {
        msg.textContent = msg.dataset[now.state];
        if (now.done) $("bar").value = now.done;
      }
      await sleep(1000);
    }
    account().catch(() => {});
  } catch {
    if (!saved) { show("", "fail"); msg.textContent = msg.dataset.offline; }
  } finally {
    if (!saved) running = false;
  }
}

addEventListener("savebox:link", (e) => {
  const { link, member } = e.detail;
  if (member && !known?.user) { // PRO works here only after connecting: do not spend a visitor's download on it
    retry = link;
    msg.textContent = $("connect").textContent;
    $("account").scrollIntoView({ block: "center" });
    $("connect").focus();
    return;
  }
  download(link);
});

$("tg").addEventListener("click", async () => { // for people who want the file only in the chat
  const link = findLink($("link").value);
  const tell = (key, mood) => {
    msg.textContent = msg.dataset[key];
    if (!running) $("box").dataset.mood = mood;
  };
  if (!link) { tell("bad", "fail"); $("link").focus(); return; }
  try {
    const { href } = await call("handoff", { url: link, audio: audio() });
    tell("opened", "");
    location.href = href;
  } catch { tell("offline", "fail"); }
});

let waiting = 0; // a newer click stops the older waiting
async function telegram(ask, done, status) {
  const tab = open("about:blank", "_blank"); // opened inside the click, or the browser blocks it
  const mine = ++waiting;
  try {
    const { code, href, active } = await ask();
    if (active) { tab?.close(); status.textContent = status.dataset.active; return; }
    status.textContent = code ? $("code").dataset.text.replace("{code}", code) : status.dataset.wait;
    if (tab) { tab.opener = null; tab.location = href; } else location.href = href;
    for (let i = 0; i < 300 && mine === waiting; i++) {
      await sleep(2000);
      if (document.hidden) continue;
      const me = await account().catch(() => null);
      if (me && done(me)) return;
    }
  } catch { tab?.close(); status.textContent = msg.dataset.offline; }
}

for (const button of document.querySelectorAll("[data-buy]")) {
  button.addEventListener("click", () => {
    let since;
    telegram(async () => {
      const answer = await call("buy", { product: button.dataset.buy });
      since = answer.since;
      return answer;
    }, (me) => {
      if (!me.user) return false;
      const paid = me.paid > since; // both are the server's UTC time in one format
      $("pay").textContent = $("pay").dataset[paid ? "done" : "wait"]; // just signed in: the bot shows the plans
      return paid;
    }, $("pay"));
  });
}

$("bills").addEventListener("toggle", async () => {
  if (!$("bills").open) return;
  const list = $("bills").querySelector("ul");
  try {
    const { payments } = await call("account?lang=" + lang);
    list.replaceChildren(...payments.map((p) => {
      const item = document.createElement("li");
      item.textContent = `${new Date(p.date).toLocaleDateString(lang)}: ${p.name}${p.refunded ? ` (${list.dataset.refunded})` : ""}`;
      return item;
    }));
  } catch { list.textContent = msg.dataset.offline; }
});

$("connect").addEventListener("click", () => telegram(() => call("connect", {}), (me) => {
  if (!me.user) return false;
  $("code").textContent = "";
  if (retry) { const link = retry; retry = null; download(link); }
  return true;
}, $("code")));

$("logout").addEventListener("click", async () => {
  try { await call("logout", {}); await account(); } catch { msg.textContent = msg.dataset.offline; }
});

$("copyto").checked = store.get("copy") !== "0";
$("copyto").addEventListener("change", (e) => store.set("copy", e.target.checked ? "1" : "0"));

// also gives this browser its key; a link shared to the page waits for it (app.js awaits this module)
await account().catch(() => {});

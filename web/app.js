import { botLink, findLink } from "./link.js";

const page = document.documentElement.dataset;
const $ = (id) => document.getElementById(id);
const field = $("link");
const box = $("box");
const say = (key, bad = false) => {
  $("msg").textContent = key ? $("msg").dataset[key] : "";
  field.setAttribute("aria-invalid", bad);
};
const refresh = () => {
  box.classList.toggle("full", Boolean(findLink(field.value)));
  if (box.dataset.mood !== "work") box.dataset.mood = ""; // Boxy: the last result is over
};

async function send() {
  const link = findLink(field.value);
  if (!link) {
    say("bad", true);
    box.dataset.mood = "fail";
    field.focus();
    return;
  }
  if (page.api) { // the page of our own server: download.js brings the file here
    dispatchEvent(new CustomEvent("savebox:link", { detail: { link } }));
    return;
  }
  const target = botLink(page.bot, link);
  if (!target.direct) {
    try { await navigator.clipboard.writeText(link); } catch { /* the link is pre-typed in the chat anyway */ }
  }
  say(target.direct ? "opened" : "copied");
  location.href = target.href;
}

field.addEventListener("input", () => { say(""); refresh(); });
$("form").addEventListener("submit", (e) => { e.preventDefault(); send(); });

$("paste").addEventListener("click", async () => {
  if ($("go")?.disabled) return; // a download is running: its file must arrive first
  try {
    field.value = await navigator.clipboard.readText();
  } catch {
    say("blocked");
    field.focus();
    return;
  }
  refresh();
  send();
});

$("copy").addEventListener("click", async (e) => {
  const button = e.currentTarget;
  const label = button.textContent;
  try {
    await navigator.clipboard.writeText($("address").textContent);
    button.textContent = button.dataset.ok;
    setTimeout(() => { button.textContent = label; }, 2000);
  } catch {
    getSelection().selectAllChildren($("address"));
  }
});

$("lang").addEventListener("change", (e) => { location.href = e.target.value; });

// the way that fits this device comes first
const agent = navigator.userAgent;
const device = /android/i.test(agent) ? "android" : /iphone|ipad|ipod/i.test(agent) ? "iphone" : "desktop";
$(device).classList.add("first");
document.querySelector(".ways").classList.add("ready");
$("bookmark").addEventListener("click", (e) => e.preventDefault()); // it is for dragging, not for clicking here

let install;
addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  install = e;
  $("install").hidden = false;
});
$("install").addEventListener("click", () => install?.prompt());

// opened by "Share → SaveBox", by the iPhone shortcut or by the bookmark: go straight to the bot
// (the iPhone shortcut adds the link as it is, so everything after "url=" belongs to the link, "&" included)
await (page.api && import("./download.js"));
const query = new URLSearchParams(location.search);
const fromBot = query.get("pro") === "1"; // a PRO user sent here by the bot because of a big file
const raw = /[?&]url=(https?:\/\/.+)$/i.exec(location.search)?.[1];
const shared = [raw, query.get("url"), query.get("text"), query.get("title")].map(findLink).find(Boolean);
if (shared) {
  history.replaceState(null, "", location.pathname); // Back must not send the link again
  field.value = shared;
  refresh();
  if (page.api && fromBot) dispatchEvent(new CustomEvent("savebox:link", { detail: { link: shared, member: true } }));
  else send();
}

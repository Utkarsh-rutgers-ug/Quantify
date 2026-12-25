// The frame every page shares: the header, the five themes, the New York clock and the command bar (⌘K).
// Load it right after <header class="chrome" data-page="..."></header>, so the header is filled in before the
// page is first painted. Pages add their own commands with shell.command({...}).

const shell = (() => {

const THEMES = [
  {id: "dark", name: "Dark", note: "Graphite and amber"},
  {id: "light", name: "Light", note: "White and blue"},
  {id: "deep-blue", name: "Deep Blue", note: "Midnight navy"},
  {id: "beige", name: "Beige", note: "Warm paper"},
  {id: "park", name: "Park Bronze", note: "After 270 Park Avenue, New York"},
];
const PAGES = [
  {id: "dashboard", name: "Dashboard", href: "/"},
  {id: "quantitator", name: "Quantitator", href: "/quantitator"},
  {id: "event", name: "Event study", href: "/research/ptc"},
  {id: "explorer", name: "Data", href: "/static/explorer.html"},
];
const SESSION = {regular: "Market open", pre: "Pre-market", post: "After hours", closed: "Market closed"};
const MAC = /Mac|iPhone|iPad/.test(navigator.platform);
const root = document.documentElement;
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const commands = [];

const store = {
  get(key){ try { return localStorage.getItem(key); } catch (_) { return null; } },
  set(key, value){ try { localStorage.setItem(key, value); } catch (_) { /* private mode: the choice lasts for the visit */ } },
};
const typing = el => el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));

// ---------- header ----------

const header = document.querySelector("header.chrome");
header.innerHTML = `
  <a class="brand" href="/" aria-label="Quantify, dashboard"><span class="brand-mark" aria-hidden="true"></span><span class="brand-name">Quantify</span></a>
  <nav class="tabs" aria-label="Pages">${PAGES.map(p =>
    `<a href="${p.href}"${p.id === header.dataset.page ? ' aria-current="page"' : ""}>${p.name}</a>`).join("")}</nav>
  <div class="chrome-tools">
    <div class="clock" title="New York time"><i></i><span></span><small></small><time></time></div>
    <button class="search-btn" type="button" aria-label="Search or jump to" aria-keyshortcuts="${MAC ? "Meta+K" : "Control+K"}">
      <span>Ticker or command</span><kbd>${MAC ? "⌘" : "Ctrl"} K</kbd></button>
    <div class="theme">
      <button class="btn btn-quiet btn-sm theme-btn" type="button" aria-haspopup="menu" aria-expanded="false" title="Theme">
        <i class="swatch"></i><span></span></button>
    </div>
  </div>`;
const clock = header.querySelector(".clock");
const themeBtn = header.querySelector(".theme-btn");
header.querySelector(".search-btn").addEventListener("click", () => openPalette());

// ---------- themes ----------

function theme(){ return root.dataset.theme || "dark"; }

function setTheme(id){
  if (!THEMES.some(t => t.id === id)) return;
  // Switch in one step: no control should ease from the old theme's colours to the new one's.
  root.classList.add("switching");
  root.dataset.theme = id;
  requestAnimationFrame(() => requestAnimationFrame(() => root.classList.remove("switching")));
  store.set("quantify-theme", id);
  showTheme();
  document.dispatchEvent(new CustomEvent("themechange", {detail: id}));
}

function showTheme(){
  const t = THEMES.find(t => t.id === theme()) || THEMES[0];
  themeBtn.querySelector(".swatch").dataset.themeSwatch = t.id;
  themeBtn.querySelector("span").textContent = t.name;
}
showTheme();

themeBtn.addEventListener("click", () => {
  const open = header.querySelector(".menu");
  if (open) return closeMenu();
  const menu = document.createElement("div");
  menu.className = "menu";
  menu.setAttribute("role", "menu");
  menu.innerHTML = `<div class="menu-title">Theme</div>` + THEMES.map(t =>
    `<button type="button" role="menuitemradio" aria-checked="${t.id === theme()}" data-theme-id="${t.id}">
       <i class="swatch" data-theme-swatch="${t.id}"></i><span>${escapeHTML(t.name)}<small>${escapeHTML(t.note)}</small></span></button>`).join("");
  themeBtn.after(menu);
  themeBtn.setAttribute("aria-expanded", "true");
  menu.querySelector('[aria-checked="true"]').focus();
  menu.addEventListener("click", e => {
    const pick = e.target.closest("[data-theme-id]");
    if (pick){ setTheme(pick.dataset.themeId); closeMenu(true); }
  });
  menu.addEventListener("keydown", e => {
    const items = [...menu.querySelectorAll("button")], at = items.indexOf(document.activeElement);
    if (e.key === "ArrowDown" || e.key === "ArrowUp"){
      e.preventDefault();
      items[(at + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length].focus();
    } else if (e.key === "Escape"){
      closeMenu(true);
    }
  });
});

function closeMenu(refocus){
  const menu = header.querySelector(".menu");
  if (!menu) return;
  // Focus leaves the menu before it goes, so its own focusout can't try to close it a second time.
  if (refocus || menu.contains(document.activeElement)) themeBtn.focus();
  menu.remove();
  themeBtn.setAttribute("aria-expanded", "false");
}
document.addEventListener("pointerdown", e => { if (!e.target.closest(".theme")) closeMenu(); });
header.querySelector(".theme").addEventListener("focusout", e => { if (!e.currentTarget.contains(e.relatedTarget)) closeMenu(); });

// ---------- charts: scroll or flat ----------

function chartsFlat(){
  const saved = store.get("quantify-charts");
  return saved ? saved === "flat" : reducedMotion.matches;
}
function setChartsFlat(flat){
  store.set("quantify-charts", flat ? "flat" : "scroll");
  document.dispatchEvent(new CustomEvent("chartmode", {detail: {flat}}));
}

// ---------- the New York clock ----------

const nyTime = new Intl.DateTimeFormat("en-US", {timeZone: "America/New_York", hour: "numeric", minute: "2-digit", second: "2-digit"});
let closesAt = null;
function tick(){
  clock.querySelector("time").textContent = nyTime.format(new Date()) + " ET";
}
async function readSession(){
  try {
    const data = await (await fetch("/api/clock")).json();
    clock.dataset.session = data.session === "pre" || data.session === "post" ? "extended" : data.session;
    closesAt = data.closes_at;
    clock.querySelector("span").textContent = SESSION[data.session] || "";
    const early = closesAt && closesAt !== "16:00"
      ? new Date(`2000-01-01T${closesAt.padStart(5, "0")}:00`).toLocaleTimeString("en-US", {hour: "numeric", minute: "2-digit"}) : null;
    clock.querySelector("small").textContent = early ? `closes ${early}` : "";
    clock.title = `New York time${early ? `; the market closes early today, at ${early}` : ""}`;
  } catch (_) {
    clock.querySelector("span").textContent = "";
  }
}
tick();
readSession();
setInterval(tick, 1000);
setInterval(() => { if (!document.hidden) readSession(); }, 60000);

// ---------- the command bar ----------

function command(c){ commands.push(c); }

function openSymbol(symbol){
  symbol = symbol.trim().toUpperCase();
  if (typeof window.openTicker === "function") window.openTicker(symbol);
  else location.href = "/?symbol=" + encodeURIComponent(symbol);
}

function builtIn(){
  return [
    ...PAGES.map(p => ({group: "Go to", label: p.name, hint: p.href, run: () => { location.href = p.href; }})),
    ...THEMES.map(t => ({group: "Theme", label: t.name, hint: t.id === theme() ? "current" : t.note, run: () => setTheme(t.id)})),
    {group: "Charts", label: chartsFlat() ? "Roll charts' history up again" : "Flatten charts", keywords: "scroll roll cylinder drum flat curve",
      run: () => setChartsFlat(!chartsFlat())},
    {group: "Charts", label: "Show every chart's whole history", keywords: "reset zoom",
      run: () => document.dispatchEvent(new CustomEvent("chartreset"))},
  ];
}

// Subsequence match: every typed character in order, closer together and earlier is better (lower), and a name
// that starts with what was typed beats them all. null when the characters aren't all there.
function score(query, text){
  text = text.toLowerCase();
  let at = -1, total = 0;
  for (const ch of query) {
    const found = text.indexOf(ch, at + 1);
    if (found < 0) return null;
    total += found - at;
    at = found;
  }
  return total + (text.startsWith(query) ? -50 : 0);
}

function openPalette(){
  if (document.querySelector(".palette-backdrop")) return;
  const returnTo = document.activeElement;
  const backdrop = document.createElement("div");
  backdrop.className = "palette-backdrop";
  backdrop.innerHTML = `
    <div class="palette" role="dialog" aria-modal="true" aria-label="Command bar">
      <input type="text" role="combobox" aria-expanded="true" aria-controls="palette-list" aria-autocomplete="list"
             placeholder="A symbol, a page, a theme, or what to do…" autocomplete="off" spellcheck="false">
      <div class="palette-list" id="palette-list" role="listbox" aria-label="Matches"></div>
      <div class="palette-foot"><span><kbd>↑</kbd> <kbd>↓</kbd> choose</span><span><kbd>↵</kbd> go</span><span><kbd>esc</kbd> close</span></div>
    </div>`;
  document.body.append(backdrop);
  const input = backdrop.querySelector("input"), list = backdrop.querySelector(".palette-list");
  let items = [], selected = 0;

  function show(){
    const query = input.value.trim().toLowerCase();
    const all = builtIn().concat(commands);
    // What was typed, as a symbol, ranks after commands whose names start with it and before looser matches.
    const symbol = /^[a-z][a-z0-9.\-]{0,9}$/i.test(query)
      ? [{c: {group: "Symbol", label: `Open ${query.toUpperCase()}`, hint: "price, news and risk", run: () => openSymbol(query)}, s: 0}] : [];
    items = query
      ? all.map(c => ({c, s: score(query, `${c.label} ${c.group} ${c.keywords || ""}`)})).filter(x => x.s != null)
          .concat(symbol).sort((a, b) => a.s - b.s).map(x => x.c)
      : all;
    selected = Math.min(selected, Math.max(0, items.length - 1));
    let group = null;
    list.innerHTML = items.length ? items.map((c, i) => {
      const head = c.group !== group ? `<div class="palette-group" role="presentation">${escapeHTML(group = c.group)}</div>` : "";
      return head + `<div class="palette-item" role="option" id="palette-${i}" data-i="${i}" aria-selected="${i === selected}">
        <span>${escapeHTML(c.label)}</span>${c.hint ? `<span class="hint">${escapeHTML(c.hint)}</span>` : ""}</div>`;
    }).join("") : `<div class="palette-group" role="presentation">Nothing matches</div>`;
    if (items.length) input.setAttribute("aria-activedescendant", `palette-${selected}`);
    else input.removeAttribute("aria-activedescendant");
    list.querySelector('[aria-selected="true"]')?.scrollIntoView({block: "nearest"});
  }
  function close(){
    backdrop.remove();
    if (returnTo && document.contains(returnTo)) returnTo.focus();
  }
  function run(i){
    const c = items[i];
    if (!c) return;
    close();
    c.run();
  }
  input.addEventListener("input", () => { selected = 0; show(); });
  input.addEventListener("keydown", e => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp"){
      e.preventDefault();
      selected = (selected + (e.key === "ArrowDown" ? 1 : items.length - 1)) % Math.max(1, items.length);
      show();
    } else if (e.key === "Enter"){
      e.preventDefault();
      run(selected);
    } else if (e.key === "Escape"){
      close();
    } else if (e.key === "Tab"){
      e.preventDefault();   // the bar is modal: focus stays in it until it closes
    }
  });
  list.addEventListener("pointermove", e => {
    const item = e.target.closest("[data-i]");
    if (item && Number(item.dataset.i) !== selected){ selected = Number(item.dataset.i); show(); }
  });
  list.addEventListener("click", e => { const item = e.target.closest("[data-i]"); if (item) run(Number(item.dataset.i)); });
  backdrop.addEventListener("pointerdown", e => { if (e.target === backdrop) close(); });
  show();
  input.focus();
}

document.addEventListener("keydown", e => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k"){
    e.preventDefault();
    openPalette();
  } else if (e.key === "Escape" && header.querySelector(".menu")){
    closeMenu(true);
  } else if (e.key === "/" && !typing(e.target) && !e.metaKey && !e.ctrlKey){
    const search = document.querySelector("[data-search]");
    if (search){ e.preventDefault(); search.focus(); search.select?.(); }
  }
});

// ---------- segmented controls: a thumb slides to the pressed button ----------

// A control that changes size (fonts arriving, a scrollbar, a section shown) is measured again.
const resized = new ResizeObserver(entries => entries.forEach(e => placeThumb(e.target)));
function placeThumb(seg){
  let thumb = seg.querySelector(":scope > .thumb");
  if (!thumb) {
    thumb = document.createElement("i");
    thumb.className = "thumb";
    thumb.setAttribute("aria-hidden", "true");
    seg.prepend(thumb);
    resized.observe(seg);
  }
  const on = seg.querySelector(':scope > button[aria-pressed="true"]');
  thumb.style.opacity = on ? 1 : 0;
  if (!on) return;
  thumb.style.left = on.offsetLeft + "px";
  thumb.style.width = on.offsetWidth + "px";
  thumb.dataset.tone = on.classList.contains("buy") ? "buy" : on.classList.contains("sell") ? "sell" : "";
}
document.addEventListener("DOMContentLoaded", () => document.querySelectorAll(".seg").forEach(placeThumb));
// Pages and components add controls and press buttons at any time, so the page is watched rather than asked.
new MutationObserver(records => {
  const touched = new Set();
  for (const r of records) {
    const seg = r.target.closest?.(".seg");
    if (seg) touched.add(seg);
    for (const node of r.addedNodes) if (node.querySelectorAll) node.querySelectorAll(".seg").forEach(x => touched.add(x));
  }
  if (touched.size) requestAnimationFrame(() => touched.forEach(placeThumb));
}).observe(document.body, {subtree: true, childList: true, attributes: true, attributeFilter: ["aria-pressed"]});

// ---------- the light from the top ----------

// "up" or "down" for what the page shows; anything else puts the light out. The colours are the theme's own.
function mood(direction){
  if (direction === "up" || direction === "down") document.documentElement.dataset.mood = direction;
  else delete document.documentElement.dataset.mood;
}

// Scroll a section into view: smoothly, unless the viewer asked for less motion.
function reveal(el){
  el?.scrollIntoView({behavior: reducedMotion.matches ? "auto" : "smooth", block: "start"});
}

return {command, setTheme, theme, themes: THEMES, chartsFlat, setChartsFlat, openPalette, reveal, mood};
})();

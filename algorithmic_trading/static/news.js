// newswire(el, options): the news as stories. Copies of one headline from several feeds show once, under the
// outlet that had it first, with the Quantitator's reads of it alongside. Shared by the dashboard and the
// Quantitator page; quantify.js loads first.
//
//   options.read      true: only stories a ledger read, filtered by how it read them; otherwise every story collected
//   options.mode()    the ledger whose reads are shown (the live one when it returns nothing)
//   options.manual    true: wait for reload() instead of loading at once (the Quantitator knows its ledger later)
//   options.onTicker  called with a symbol when its chip is clicked
//   options.onStatus  called with a line describing what is shown
// Returns {reload(), set(filters)}; filters are any of {q, ticker, topic, scope, direction, before}.

function newswire(el, options = {}){
  const LIMIT = 20;
  const filters = {q: "", ticker: "", topic: "", scope: "market", direction: "", before: ""};
  let stories = [], next = null, asked = 0, loading = false;
  const open = new Set();

  el.innerHTML = `
    <div class="wire-bar">
      <input type="search" placeholder="Search headlines" aria-label="Search headlines" data-search>
      <input class="upper" placeholder="Ticker" maxlength="10" size="7" aria-label="Only stories about a ticker"
             title="Finds the symbol, and for the companies Quantify knows by name, the name">
      <label class="hint">Up to <input type="date" aria-label="Show stories up to this day"></label>
      ${options.read
        ? `<div class="seg" role="group" aria-label="Read as">${["", "positive", "negative", "neutral"].map(d =>
            `<button type="button" data-direction="${d}" aria-pressed="${!d}">${d ? d[0].toUpperCase() + d.slice(1) : "Every read"}</button>`).join("")}</div>`
        : `<div class="seg" role="group" aria-label="Sources">
            <button type="button" data-scope="market" aria-pressed="true" title="Wire services, the financial press and market sites">Market sources</button>
            <button type="button" data-scope="all" aria-pressed="false" title="Every feed, local papers and blogs included">Everything</button></div>`}
    </div>
    <div class="wire-topics"></div>
    <p class="wire-legend">${options.read ? "Stories this ledger read. " : ""}<span class="chip chip-up">▲</span> <span class="chip chip-down">▼</span>
      <span class="chip">•</span> chips are the Quantitator's own reads of a stock: good, bad or neutral, with strength 1–5.
      Topics are its model's estimates.</p>
    <div class="wire-list" role="feed" aria-label="News stories"></div>
    <div class="wire-more"></div>`;
  const [search, tickerInput, dayInput] = el.querySelectorAll(".wire-bar input");
  const list = el.querySelector(".wire-list"), more = el.querySelector(".wire-more"), topics = el.querySelector(".wire-topics");

  // ---------- drawing ----------

  const sameDay = (a, b) => a.toDateString() === b.toDateString();
  function stamp(iso){
    if (!iso) return `—<small>no time</small>`;
    const t = new Date(iso);
    const main = sameDay(t, new Date()) ? t.toLocaleTimeString(undefined, {hour: "numeric", minute: "2-digit"})
      : t.toLocaleDateString(undefined, {month: "short", day: "numeric"});
    return `<span title="${escapeHTML(when(iso))}">${main}</span><small>${age(secondsSince(iso))}</small>`;
  }
  const glyph = d => d === "positive" ? "▲" : d === "negative" ? "▼" : "•";
  const tone = d => d === "positive" ? "chip-up" : d === "negative" ? "chip-down" : "";
  function chip(r){
    const title = `The Quantitator read this as ${r.direction} for ${r.ticker}, strength ${r.strength} of 5` +
      `${r.direction === "neutral" ? "" : r.lasting ? ", a lasting effect" : ", a passing effect"}${r.acted ? ", and acted on it" : ""}`;
    return `<button type="button" class="chip ${tone(r.direction)}" data-ticker="${escapeHTML(r.ticker)}" title="${escapeHTML(title)}">` +
      `${glyph(r.direction)} ${escapeHTML(r.ticker)} <span class="num">${r.strength ?? ""}</span></button>`;
  }
  function detail(s, id){
    const reads = s.reads.length ? `<div class="story-read">${s.reads.map(r => `
        ${chip(r)}
        <span>${escapeHTML(r.direction)}${r.direction === "neutral" ? "" : r.lasting ? ", lasting" : ", passing"}</span>
        <span>${r.acted ? "acted on" : "not acted on"}</span>
        <span>${r.outcome == null ? '<span class="faint">next day vs SPY not scored yet</span>'
          : `next day vs SPY <span class="num ${cls(r.outcome)}">${pct(r.outcome * 100)}</span>`}</span>
        <span class="faint">${r.judged ? `read ${escapeHTML(when(r.judged))}` : ""}</span>`).join("")}</div>`
      : `<span class="faint">The Quantitator didn't read this story.</span>`;
    return `<div class="story-detail" id="${id}">
      ${s.summary ? `<p class="story-summary">${escapeHTML(s.summary)}</p>` : ""}
      <div class="story-copies">${s.outlets.map(o => `
        <span class="num">${o.published_at ? escapeHTML(when(o.published_at)) : "—"}</span>
        <span>${linkOut(o.url, o.name)}</span><span class="faint">${o.tier === "other" ? "other feed" : o.tier === "wire" ? "wire / press" : "market site"}</span>`).join("")}</div>
      ${reads}
      <span class="faint">${s.topic ? `Topic estimate: ${escapeHTML(s.topic)} · ` : ""}first seen ${s.retrieved_at ? escapeHTML(when(s.retrieved_at)) : "—"}${s.copies > 1 ? ` · ${s.copies} copies, kept apart in the data` : ""}</span>
    </div>`;
  }
  let rows = 0;
  function row(s, fresh){
    const lead = s.outlets[0] || {name: "—", tier: "other"}, others = s.outlets.slice(1), id = `story-${++rows}`;
    return `<article class="story${fresh ? " fresh" : ""}" data-key="${escapeHTML(s.key)}">
      <div class="story-time">${stamp(s.published_at)}</div>
      <button type="button" class="story-title" aria-expanded="${open.has(s.key)}" aria-controls="${id}">${escapeHTML(s.title)}</button>
      <div class="story-meta">
        <span class="story-outlet" data-tier="${lead.tier}">${escapeHTML(lead.name)}</span>
        ${others.length ? `<span title="${escapeHTML(others.map(o => o.name).join(", "))}">+${others.length} more</span>` : ""}
        ${s.topic ? `<span class="faint">${escapeHTML(s.topic)}</span>` : ""}
      </div>
      <div class="story-reads">${s.reads.map(chip).join("")}</div>
      ${open.has(s.key) ? detail(s, id) : ""}
    </article>`;
  }
  function draw(){
    list.innerHTML = stories.length ? stories.map(s => row(s)).join("")
      : `<div class="wire-empty">${options.read ? "Nothing read matches. The Quantitator reads every few minutes while the app runs." : "No story matches."}</div>`;
    more.innerHTML = next ? `<button type="button" class="btn btn-sm">Older stories</button>` : "";
  }
  const titleOf = key => list.querySelector(`[data-key="${CSS.escape(key)}"] .story-title`);
  function toggle(key){
    const s = stories.find(x => x.key === key), node = list.querySelector(`[data-key="${CSS.escape(key)}"]`);
    if (!s || !node) return;
    if (open.has(key)) open.delete(key); else open.add(key);
    node.outerHTML = row(s);
    titleOf(key)?.focus();
  }

  // ---------- loading ----------

  function url(before){
    const params = new URLSearchParams({limit: LIMIT});
    for (const [name, value] of Object.entries(filters)) if (value) params.set(name, value);
    if (options.read) params.set("read", "1");
    const mode = options.mode && options.mode();
    if (mode) params.set("mode", mode);
    if (before) params.set("before", before);
    return "/news/stories?" + params;
  }
  async function reload(){
    const ticket = ++asked;
    list.setAttribute("aria-busy", "true");
    try {
      const data = await api(url());
      if (ticket !== asked) return;
      stories = data.stories;
      next = data.next_before;
      draw();
      status();
    } catch(e){
      if (ticket === asked) list.innerHTML = `<div class="wire-empty">${escapeHTML(e.message)}</div>`;
    } finally {
      if (ticket === asked) list.setAttribute("aria-busy", "false");
    }
  }
  // The keyboard lands on the first story the button brought.
  async function older(focus){
    if (loading || !next) return;
    const ticket = asked, button = more.querySelector("button");
    loading = true;
    if (button) button.disabled = true;
    try {
      const data = await api(url(next));
      if (ticket !== asked) return;
      const known = new Set(stories.map(s => s.key)), added = data.stories.filter(s => !known.has(s.key));
      stories = stories.concat(added);
      next = data.next_before;
      list.insertAdjacentHTML("beforeend", added.map(s => row(s)).join(""));
      more.innerHTML = next ? `<button type="button" class="btn btn-sm">Older stories</button>` : "";
      if (focus && added.length) titleOf(added[0].key)?.focus();
      status();
    } catch(e){
      more.innerHTML = `<span class="alert">${escapeHTML(e.message)}</span>`;
    } finally {
      loading = false;
    }
  }
  // New stories slide in at the top, for someone looking at the newest ones while the wire is on screen.
  async function poll(){
    if (document.hidden || !el.offsetParent || filters.before) return;
    const ticket = asked;
    try {
      const data = await api(url());
      if (ticket !== asked || !data.stories.length) return;
      const known = new Set(stories.map(s => s.key)), newest = stories[0]?.published_at || "";
      const fresh = data.stories.filter(s => !known.has(s.key) && (s.published_at || "") > newest);
      if (!fresh.length) return;
      stories = fresh.concat(stories);
      list.insertAdjacentHTML("afterbegin", fresh.map(s => row(s, true)).join(""));
      list.querySelector(".wire-empty")?.remove();
      status();
    } catch (_) { /* the next poll tries again */ }
  }
  function status(){
    if (!options.onStatus) return;
    const scope = options.read ? "read by the Quantitator" : filters.scope === "market" ? "market sources" : "every feed";
    options.onStatus(`${stories.length.toLocaleString()} stories · ${scope}`);
  }

  async function loadTopics(){
    if (options.read) return;
    try {
      const data = await api("/news/sources");
      topics.innerHTML = [""].concat(data.topics).map(t =>
        `<button type="button" class="chip" data-topic="${escapeHTML(t)}" aria-pressed="${t === filters.topic}">${escapeHTML(t || "Any topic")}</button>`).join("");
    } catch (_) { /* topics are only a filter */ }
  }

  // ---------- events ----------

  let typing = null;
  search.addEventListener("input", () => { clearTimeout(typing); typing = setTimeout(() => { filters.q = search.value.trim(); reload(); }, 300); });
  tickerInput.addEventListener("change", () => { filters.ticker = tickerInput.value.trim().toUpperCase(); reload(); });
  tickerInput.addEventListener("keydown", e => { if (e.key === "Enter") tickerInput.dispatchEvent(new Event("change")); });
  dayInput.addEventListener("change", () => {
    // stories up to the end of the chosen day, in the viewer's own time
    const [y, m, d] = dayInput.value.split("-").map(Number);
    filters.before = dayInput.value ? new Date(y, m - 1, d, 23, 59, 59, 999).toISOString() : "";
    reload();
  });
  el.querySelector(".wire-bar .seg").addEventListener("click", e => {
    const b = e.target.closest("button");
    if (!b) return;
    for (const x of b.parentNode.children) x.setAttribute("aria-pressed", String(x === b));
    if ("scope" in b.dataset) filters.scope = b.dataset.scope; else filters.direction = b.dataset.direction;
    reload();
  });
  topics.addEventListener("click", e => {
    const b = e.target.closest("[data-topic]");
    if (!b) return;
    filters.topic = b.dataset.topic;
    for (const x of topics.children) x.setAttribute("aria-pressed", String(x === b));
    reload();
  });
  // A vertical wheel over the topic strip moves along it, while there is further to go.
  topics.addEventListener("wheel", e => {
    if (Math.abs(e.deltaY) <= Math.abs(e.deltaX)) return;
    const to = Math.min(Math.max(topics.scrollLeft + e.deltaY, 0), topics.scrollWidth - topics.clientWidth);
    if (to !== topics.scrollLeft) { e.preventDefault(); topics.scrollLeft = to; }
  }, {passive: false});
  more.addEventListener("click", e => { if (e.target.closest("button")) older(true); });
  list.addEventListener("click", e => {
    const ticker = e.target.closest("[data-ticker]");
    if (ticker) { e.stopPropagation(); options.onTicker?.(ticker.dataset.ticker); return; }
    const title = e.target.closest(".story-title");
    if (title) { toggle(title.closest(".story").dataset.key); return; }
    if (e.target.closest("a, button, .story-detail")) return;
    const story = e.target.closest(".story");
    if (story) toggle(story.dataset.key);
  });
  list.addEventListener("keydown", e => {
    const title = e.target.closest(".story-title");
    if (!title || e.metaKey || e.ctrlKey || e.altKey) return;
    const story = title.closest(".story");
    const go = to => { if (to) { e.preventDefault(); to.querySelector(".story-title").focus(); } };
    if (e.key === "j" || e.key === "ArrowDown") go(story.nextElementSibling);
    else if (e.key === "k" || e.key === "ArrowUp") go(story.previousElementSibling);
    else if (e.key === "o") {
      const s = stories.find(x => x.key === story.dataset.key);
      if (s?.url && /^https?:/.test(s.url)) window.open(s.url, "_blank", "noopener");
    }
  });

  loadTopics();
  if (!options.manual) reload();
  setInterval(poll, 60000);

  return {
    reload,
    set(changes){
      Object.assign(filters, changes);
      if ("q" in changes) search.value = changes.q;
      if ("ticker" in changes) tickerInput.value = changes.ticker;
      return reload();
    },
  };
}

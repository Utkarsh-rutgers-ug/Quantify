// Shared by every page: the API call, number and time formats, tables and pagers.

const DAY = 864e5;
// Seconds after which a price or a briefing is called old: three missed five-minute collections.
const OLD = 900;

async function api(path, opts){
  let res;
  try {
    res = await fetch("/api" + path, Object.assign({headers:{"Content-Type":"application/json"}}, opts));
  } catch(e){
    throw new Error("Could not reach the Quantify server. Is it still running?");
  }
  let body;
  try { body = await res.json(); } catch(e){ throw new Error("The server returned an invalid response. Refresh or try again."); }
  if (!res.ok) throw new Error(body.error || ("Request failed: " + res.status));
  return body;
}

function money(n){
  if (n == null || !Number.isFinite(Number(n))) return "—";
  const v = Number(n);
  const sign = v < 0 ? "-" : "";
  return sign + "$" + Math.abs(v).toLocaleString(undefined, {minimumFractionDigits:2, maximumFractionDigits:2});
}
function pct(n){
  if (n == null || !Number.isFinite(Number(n))) return "—";
  const v = Number(n);
  return (v >= 0 ? "+" : "") + v.toFixed(2) + "%";
}
function escapeHTML(value){
  return String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function cls(n){ return Number(n) > 0 ? "up" : Number(n) < 0 ? "down" : "flat"; }
// BUY, SELL or HOLD as a chip that says it with a glyph as well as a colour.
function sideChip(side){
  const s = String(side || "—").toUpperCase();
  return s === "BUY" ? `<span class="chip chip-up side-chip">▲ BUY</span>` : s === "SELL" ? `<span class="chip chip-down side-chip">▼ SELL</span>`
    : `<span class="chip side-chip">${escapeHTML(s)}</span>`;
}

function when(iso){
  if (!iso) return "—";
  return new Date(iso).toLocaleString(undefined, {year:"numeric", month:"short", day:"numeric", hour:"numeric", minute:"2-digit"});
}
function age(seconds){
  if (seconds < 90) return Math.max(0, Math.round(seconds)) + "s";
  const minutes = Math.round(seconds / 60);
  if (minutes < 90) return minutes + "m";
  const hours = Math.floor(minutes / 60);
  return hours < 48 ? `${hours}h ${minutes % 60}m` : `${Math.floor(hours / 24)}d ${hours % 24}h`;
}
function secondsSince(iso){ return (Date.now() - new Date(iso)) / 1000; }
// Markup for "Nov 21, 2026, 6:55 PM · 6d 17h old", amber once the time is old.
function asOf(iso){
  if (!iso) return "—";
  const seconds = secondsSince(iso);
  return `<span class="${seconds > OLD ? "old" : "flat"}">${when(iso)} · ${age(seconds)} old</span>`;
}
// A link that opens in a new tab, or plain text when the address is not http(s).
function linkOut(url, text){
  return /^https?:\/\//i.test(url || "")
    ? `<a href="${escapeHTML(url)}" target="_blank" rel="noopener noreferrer">${escapeHTML(text)}</a>`
    : escapeHTML(text);
}
function options(items, value, text){
  return items.map(item => `<option value="${escapeHTML(value(item))}">${escapeHTML(text(item))}</option>`).join("");
}
// The filled-in inputs of a filter row as a query string; `names` maps a parameter to an element id.
// A date input names a whole day, from its first millisecond as `start` or to its last as `end`:
// the viewer's own day, or the UTC day on a page that shows UTC times.
function query(names, utc){
  const params = new URLSearchParams();
  for (const [name, id] of Object.entries(names)) {
    const input = document.getElementById(id), value = input.value.trim();
    if (!value) continue;
    if (input.type !== "date") { params.set(name, value); continue; }
    const [year, month, day] = value.split("-").map(Number);
    const at = [year, month - 1, day].concat(name === "end" ? [23, 59, 59, 999] : []);
    params.set(name, new Date(utc ? Date.UTC(...at) : new Date(...at)).toISOString());
  }
  return params.toString();
}

// columns: [{key, label, right, html}]. html(row) returns ready markup; without it the value is escaped.
// A click on a heading sorts the rows that are on screen, not the pages still on the server.
function drawTable(table, columns, rows, empty){
  const sort = table.sort;
  const ordered = !sort ? rows : rows.slice().sort((a, b) => {
    const x = a[sort.key], y = b[sort.key];
    return (x == null) - (y == null) || (x < y ? -1 : x > y ? 1 : 0) * (sort.down ? -1 : 1);
  });
  table.innerHTML = `<thead><tr>${columns.map(c => {
    const sorted = sort && sort.key === c.key;
    return `<th class="sortable${c.right ? " num" : ""}" data-key="${c.key}" tabindex="0"${sorted ? ` aria-sort="${sort.down ? "descending" : "ascending"}"` : ""}>` +
      `${escapeHTML(c.label)}${sorted ? `<span class="sort">${sort.down ? "↓" : "↑"}</span>` : ""}</th>`;
  }).join("")}</tr></thead><tbody>${ordered.length ? ordered.map(row => `<tr>${columns.map(c =>
    `<td${c.right ? ' class="num"' : ""}>${c.html ? c.html(row) : row[c.key] == null ? "—" : escapeHTML(row[c.key])}</td>`
  ).join("")}</tr>`).join("") : `<tr class="empty"><td colspan="${columns.length}">${escapeHTML(empty)}</td></tr>`}</tbody>`;
  table.onclick = event => {
    const th = event.target.closest("th[data-key]");
    if (!th) return;
    table.sort = {key: th.dataset.key, down: sort?.key === th.dataset.key && !sort.down};
    drawTable(table, columns, rows, empty);
    table.querySelector(`th[data-key="${CSS.escape(th.dataset.key)}"]`)?.focus();
  };
  table.onkeydown = event => {
    if ((event.key === "Enter" || event.key === " ") && event.target.matches("th[data-key]")) {
      event.preventDefault();
      event.target.click();
    }
  };
}

// Previous/Next buttons for a list the server hands out in pages.
// load(cursor) fetches and shows one page and returns {shown, total, next}; next is the cursor of the following page.
function pager(el, load){
  let trail = [], cursor = null, start = 0, shown = 0, next = null;
  el.innerHTML = '<button class="btn btn-sm" type="button">← Previous</button><span class="hint"></span><button class="btn btn-sm" type="button">Next →</button>';
  const [back, note, on] = el.children;
  async function show(){
    back.disabled = on.disabled = true;
    try {
      const page = await load(cursor);
      shown = page.shown;
      next = page.next;
      note.textContent = page.total
        ? `${(start + 1).toLocaleString()}–${(start + shown).toLocaleString()} of ${page.total.toLocaleString()}`
        : "Nothing matches";
    } catch(e){
      next = null;
      note.textContent = e.message;
    }
    back.disabled = !trail.length;
    on.disabled = next == null;
  }
  on.onclick = () => { trail.push([cursor, start]); cursor = next; start += shown; show(); };
  back.onclick = () => { [cursor, start] = trail.pop(); show(); };
  return {
    // Start again from the first page, or from `from` when given.
    first(from){ trail = []; cursor = from ?? null; start = 0; return show(); },
    again: show,
    atStart: () => !trail.length && cursor == null,
  };
}

// Replaces the stretch between a and b of a coarse [[ms, value]] series with the finer rows just
// fetched for it. The rest stays, so the chart can still be panned out past the zoomed window.
function mergeIn(coarse, fine, a, b){
  return coarse.filter(p => p[0] < a || p[0] > b).concat(fine).sort((p, q) => p[0] - q[0]);
}

// News text is inserted as text or escaped first. A model reply is escaped before its markdown is turned into tags.
(() => {
  const history = [];
  let conversationVersion = 0;
  const select = document.getElementById('briefingSelect');
  const day = document.getElementById('briefingDay');
  const status = document.getElementById('briefingStatus');
  const report = document.getElementById('briefingReport');
  const evidence = document.getElementById('briefingEvidence');
  let newestId = null;

  function line(text) {
    const p = document.createElement('p');
    p.textContent = text;
    evidence.append(p);
    return p;
  }
  function heading(text) {
    const h = document.createElement('h4');
    h.textContent = text;
    evidence.append(h);
  }

  async function showBriefing() {
    const id = select.value;
    evidence.replaceChildren();
    if (!id) {
      status.textContent = day.value ? 'No briefing was saved on that day.' : 'Waiting for the first five-minute collection.';
      report.textContent = day.value ? '' : 'Start Quantify with run.py, keep worker.py running, or use “Collect now” in the Watchlist tab.';
      return;
    }
    let row;
    try {
      row = await api(`/assistant/briefings/${id}`);
    } catch (error) {
      status.textContent = error.message;
      return;
    }
    if (select.value !== id) return;
    status.textContent = `#${row.id} · ${row.model} · ${row.status.replaceAll('_', ' ')} · collected ${when(row.started_at)}${row.stale ? ` · ${age(secondsSince(row.started_at))} old` : ''}`;
    status.className = row.stale ? 'hint old' : 'hint';
    report.textContent = row.report || 'Collecting sources and preparing the briefing…';
    const data = row.evidence;
    heading('Coverage');
    line(data.coverage || 'Not recorded.');
    for (const feed of data.feeds || []) {
      if (feed.status !== 'ok') line(`${feed.source}: collection unavailable this run.`).className = 'old';
    }
    if (data.watchlist_total > data.watchlist_limit) {
      line(`This briefing covers the first ${data.watchlist_limit} of ${data.watchlist_total} watched symbols.`);
    }
    const quotes = data.quotes || [], news = data.news || [];
    heading(`Quotes · ${quotes.filter(q => q.status === 'observed').length} of ${quotes.length} observed`);
    for (const quote of quotes) {
      line(quote.status === 'observed'
        ? `[${quote.id}] ${quote.ticker}: $${quote.price.toFixed(2)} · ${quote.change_percent.toFixed(2)}% versus previous close · market time ${when(quote.market_timestamp)} · retrieved ${when(quote.retrieved_at)}`
        : `[${quote.id}] ${quote.ticker}: quote unavailable.`);
    }
    heading(`Headlines · ${news.length}`);
    for (const item of news) {
      const p = document.createElement('p');
      p.innerHTML = linkOut(item.url, `[${item.id}] ${item.title}`);
      p.append(` · ${item.source} · published ${when(item.published_at)} · topic estimate: ${item.classification?.topic || 'unclassified'}`);
      evidence.append(p);
    }
  }

  const pages = pager(document.getElementById('briefingPager'), async before => {
    const data = await api(`/assistant/briefings?limit=50&${query({start: 'briefingDay', end: 'briefingDay'})}${before ? '&before_id=' + before : ''}`);
    document.getElementById('briefingSchedule').textContent = `${data.total} saved · ${data.model}`;
    if (!before && !day.value) newestId = data.briefings[0]?.id ?? null;
    select.replaceChildren();
    for (const row of data.briefings) {
      const option = document.createElement('option');
      option.value = row.id;
      option.textContent = `${when(row.started_at)} · #${row.id} · ${row.status.replaceAll('_', ' ')}`;
      select.append(option);
    }
    await showBriefing();
    return {shown: data.briefings.length, total: data.total, next: data.next_before_id};
  });
  select.addEventListener('change', showBriefing);
  day.addEventListener('change', () => pages.first());
  document.getElementById('briefingLatest').addEventListener('click', () => { day.value = ''; pages.first(); });
  document.addEventListener('briefing-saved', () => { day.value = ''; pages.first(); });

  // A new briefing replaces the view only for someone who is looking at the newest one.
  async function poll() {
    if (document.hidden || day.value || !pages.atStart() || select.selectedIndex > 0) return;
    try {
      const data = await api('/assistant/briefings?limit=1');
      if (data.briefings[0] && data.briefings[0].id !== newestId) pages.first();
    } catch (_) { /* the next poll tries again */ }
  }

  // The reply as markup: escaped first, then bold, italics, code, headings and bullets put back.
  function markdown(text) {
    return escapeHTML(text)
      .replace(/^\s*[-*]\s+/gm, '• ')
      .replace(/^#{1,6}\s+(.+)$/gm, '<b>$1</b>')
      .replace(/\*\*(.+?)\*\*/g, '<b>$1</b>')
      .replace(/\*([^*\s][^*\n]*?)\*/g, '<i>$1</i>')
      .replace(/`([^`\n]+)`/g, '<code>$1</code>');
  }

  const form = document.getElementById('assistantForm');
  const input = document.getElementById('assistantMessage');
  const send = document.getElementById('assistantSend');
  const conversation = document.getElementById('assistantConversation');
  function appendMessage(label, text, mine) {
    const row = document.createElement('div');
    row.className = mine ? 'msg mine' : 'msg';
    const title = document.createElement('strong');
    const body = document.createElement('span');
    title.textContent = label + '\n';
    body.textContent = text;
    row.append(title, body);
    conversation.append(row);
    conversation.scrollTop = conversation.scrollHeight;
    return body;
  }
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const message = input.value.trim();
    if (!message || send.disabled) return;
    if (!currentUserId) { appendMessage('Quantify', 'Select a trader first.'); return; }
    const username = document.getElementById('userSelect').selectedOptions[0]?.textContent.replace(/ \(#\d+\)$/, '') || 'Trader';
    appendMessage(username, message, true);
    input.value = '';
    send.disabled = true;
    const version = conversationVersion;
    // The conversation is a live region, so the message is written once; the seconds count on the button.
    const pending = appendMessage('Quantify', 'Reading the saved evidence and asking the local model. Answers usually take 20 to 40 seconds; the limit is 120.');
    const started = Date.now();
    const waiting = () => { send.textContent = `Waiting… ${Math.round((Date.now() - started) / 1000)}s`; };
    waiting();
    const timer = setInterval(waiting, 1000);
    try {
      const result = await api('/assistant/chat', {
        method: 'POST', body: JSON.stringify({message, user_id: Number(currentUserId), history: history.slice(-6)})
      });
      if (version !== conversationVersion) return;
      pending.innerHTML = markdown(result.answer);
      const note = document.createElement('div');
      note.className = 'faint';
      note.textContent = `Evidence ${when(result.evidence_as_of)} · briefing #${result.briefing_id}${result.stale ? ` · ${age(secondsSince(result.evidence_as_of))} old` : ''} · paper account read ${when(result.portfolio_as_of)} · ${result.model} · ${Math.round((Date.now() - started) / 1000)}s`;
      pending.after(note);
      history.push({role: 'user', content: message}, {role: 'assistant', content: result.answer.slice(0, 2000)});
      if (history.length > 6) history.splice(0, history.length - 6);
    } catch (error) {
      if (version !== conversationVersion) return;
      // The server says which it is: Ollama not running, the model not installed, or a timeout.
      pending.textContent = error.message;
      pending.className = 'down';
      input.value = message;
    } finally {
      clearInterval(timer);
      send.textContent = 'Send';
      send.disabled = false;
      conversation.scrollTop = conversation.scrollHeight;
    }
  });
  document.getElementById('userSelect').addEventListener('change', () => {
    conversationVersion += 1;
    history.length = 0;
    conversation.replaceChildren();
    input.value = '';
  });

  // The data explorer links to one briefing as /#briefing=123.
  const linked = location.hash.match(/^#briefing=(\d+)$/);
  pages.first(linked ? Number(linked[1]) + 1 : null);
  setInterval(poll, 60000);
})();

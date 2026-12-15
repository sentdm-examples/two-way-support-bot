import { api, ApiError, errorMessage } from './api.js';
import { $, h, replace, toast } from './dom.js';
import { channelLabel, clock, dateTime, deliveryView, eventLabel, profileNote, reasonLabel, stateLabel, stateTone, withoutId } from './format.js';
import { pill } from './parts.js';

const REFRESH_MS = 4000;
/** Events that read well inside the chat. The rest stay in the timeline. */
const INLINE_EVENTS = new Set(['handoff', 'taken', 'released', 'closed', 'reopened', 'opted_out', 'opted_in']);
const PAGE = 100;
const POLL_PAGE = 30;
const SENDERS = { customer: 'Customer', bot: 'Bot', person: 'Person', system: 'System notice' };

/** @returns {string} A key that is new for each message being written. */
function newKey() {
  return `ck-${crypto.randomUUID()}`;
}

/**
 * @typedef {{ id: string, direction: string, sender: string, author: string | null, kind: string, body: string, channel: string, status: string, reason: string | null, send_after: string | null, created_at: string }} Message
 * @typedef {{ id: number, kind: string, reason: string | null, detail: string, actor: string, at: string }} Event
 * @typedef {{ allowed: boolean, reason: string | null, message: string | null, fix: string | null, opens_at: string | null, template_offered: boolean, template_allowed: boolean, template_message: string | null }} SendCheck
 * @typedef {{ thread: any, messages: Message[], events: Event[], closed_note: string | null, send_check: SendCheck, whatsapp_window_closes_at: string | null, can_reply: boolean, reply_note: string | null, you: string, sender_profile: string | null }} Detail
 */

/** @param {Message} message */
function bubble(message) {
  const sender = message.sender;
  const who = sender === 'person' && message.author ? withoutId(message.author) : (SENDERS[/** @type {keyof typeof SENDERS} */ (sender)] ?? sender);
  const view = message.direction === 'out' ? deliveryView(message.status) : null;
  const failed = view?.tone === 'bad' || message.status === 'unconfirmed';
  return h(
    'li',
    { class: `bubble ${sender === 'system' ? 'bot' : sender}` },
    h('span', { class: 'by', text: message.kind === 'template' ? `${who}, template` : who }),
    h('span', { text: message.body }),
    h(
      'span',
      { class: 'foot' },
      h('time', { datetime: message.created_at, text: clock(message.created_at) }),
      view?.label
        ? h(
            'span',
            { class: `ticks ${view.tone}`, title: view.label },
            h('span', { 'aria-hidden': 'true', text: view.ticks }),
            h('span', { class: 'visually-hidden', text: view.label }),
          )
        : null,
      message.status === 'held' && message.send_after ? h('span', { text: `goes out ${clock(message.send_after)}` }) : null,
    ),
    failed && message.reason ? h('span', { class: 'fail-reason', text: message.reason }) : null,
  );
}

/** @param {Event} event */
function noteLine(event) {
  const text = event.detail && event.kind !== 'handoff' ? event.detail : `${eventLabel(event.kind)}${event.reason ? `: ${reasonLabel(event.reason)}` : ''}`;
  return h('li', { class: 'note-line' }, `${withoutId(text)} (${clock(event.at)})`);
}

/**
 * @param {HTMLElement} root
 * @param {{ arg: string }} params
 * @param {import('./app.js').Context} ctx
 * @returns {() => void}
 */
export function mount(root, params, ctx) {
  const id = encodeURIComponent(params.arg);
  const maxChars = ctx.session.max_message_chars;
  /** @type {Detail | null} */
  let detail = null;
  let busy = false;
  let sending = false;
  let attempted = false;
  let replyKey = newKey();
  let templateKey = newKey();
  let chatSignature = '';
  /** @type {Map<string, Message>} */
  const messages = new Map();
  /** @type {Map<number, Event>} */
  const events = new Map();
  let loaded = false;
  let hasMore = false;
  let hasMoreEvents = false;
  let loadingOlder = false;
  /** @type {string | null} */
  let oldestId = null;
  /** @type {string | null} */
  let newestId = null;

  const sortedEvents = () => [...events.values()].sort((a, b) => new Date(a.at).getTime() - new Date(b.at).getTime() || a.id - b.id);
  let headSignature = '';
  let sideSignature = '';
  let disposed = false;

  const heading = h('h1', { class: 'mt-14', text: 'Thread' });
  const chips = h('div', { class: 'chips' });
  const profileLine = h('p', { class: 'muted', hidden: true });
  const actions = h('div', { class: 'actions' });
  const chat = h('ol', { class: 'chat', role: 'log', 'aria-label': 'Messages', 'aria-live': 'polite', tabindex: '0' });
  const side = h('aside', { class: 'side', 'aria-label': 'Thread details' });
  const olderButton = /** @type {HTMLButtonElement} */ (h('button', { type: 'button', class: 'btn btn-ghost btn-sm older', text: 'Load older messages', hidden: true }));
  const banner = h('div', { class: 'banner', role: 'status', 'aria-live': 'polite' });
  const text = /** @type {HTMLTextAreaElement} */ (h('textarea', { id: 'reply-text', name: 'text', rows: '3', 'aria-describedby': 'send-banner reply-hint' }));
  const counter = h('span', { class: 'counter', 'aria-hidden': 'true' });
  const sendButton = /** @type {HTMLButtonElement} */ (h('button', { type: 'submit', class: 'btn btn-primary', text: 'Send reply' }));
  const templateButton = /** @type {HTMLButtonElement} */ (h('button', { type: 'button', class: 'btn btn-ghost', text: 'Send follow up template', hidden: true }));
  const problem = h('p', { class: 'alert-error', role: 'alert', hidden: true });
  banner.id = 'send-banner';

  const composer = h(
    'form',
    { class: 'composer', novalidate: true },
    h('label', { for: 'reply-text', text: 'Reply to the customer' }),
    banner,
    text,
    h('p', { id: 'reply-hint', class: 'muted', text: 'Press Control or Command with Enter to send.' }),
    problem,
    h('div', { class: 'composer-actions' }, counter, h('div', { class: 'actions' }, templateButton, sendButton)),
  );

  replace(
    root,
    h(
      'section',
      { class: 'band pad' },
      h('a', { class: 'back', href: '#/board/waiting', text: 'Back to threads' }),
      h('div', { class: 'thread-head' }, h('div', {}, h('p', { class: 'eyebrow', text: 'Thread' }), heading, chips, profileLine), actions),
      h('div', { class: 'layout' }, h('div', {}, h('h2', { class: 'visually-hidden', text: 'Conversation' }), olderButton, chat, composer), side),
    ),
  );

  function shownError(message, fix) {
    problem.textContent = fix ? `${message} ${fix}` : message;
    problem.hidden = false;
  }

  /** @param {string} path @param {unknown} [body] */
  async function act(path, body) {
    busy = true;
    drawActions();
    try {
      return await api(`/api/threads/${id}/${path}`, { method: 'POST', body });
    } finally {
      busy = false;
    }
  }

  /** @param {string} path @param {string} done */
  async function change(path, done, body) {
    try {
      apply(await act(path, body), true);
      toast(done);
      drawAll();
    } catch (error) {
      toast(errorMessage(error));
      await refresh();
    }
  }

  function drawActions() {
    if (!detail) return;
    const { state, assigned_to: holder } = detail.thread;
    const mine = detail.can_reply;
    const buttons = [];
    if (state === 'bot' || state === 'waiting') {
      buttons.push(h('button', { type: 'button', class: 'btn btn-primary', disabled: busy, onclick: () => change('take', 'You took the thread.'), text: 'Take' }));
    }
    if (state === 'waiting' || mine) {
      buttons.push(h('button', { type: 'button', class: 'btn btn-ghost', disabled: busy, onclick: () => change('release', 'Handed back to the bot.'), text: 'Hand back to bot' }));
    }
    if (state !== 'closed' && (state !== 'with_person' || mine)) {
      buttons.push(h('button', { type: 'button', class: 'btn btn-danger', disabled: busy, onclick: openClose, text: 'Close with note' }));
    }
    replace(actions, buttons);
  }

  function drawHead() {
    if (!detail) return;
    const row = detail.thread;
    const signature = JSON.stringify([row.name, row.phone, row.state, row.assigned_to, row.channel, row.opted_out, row.handoff_reason, row.misses, detail.sender_profile]);
    if (signature === headSignature) return;
    headSignature = signature;
    heading.textContent = row.name || row.phone;
    profileLine.textContent = detail.sender_profile ? profileNote(detail.sender_profile) : '';
    profileLine.hidden = !detail.sender_profile;
    document.title = `${row.name || row.phone}, support console`;
    replace(
      chips,
      pill(stateLabel(row.state), stateTone(row.state)),
      pill(channelLabel(row.channel), 'plain'),
      row.name ? pill(row.phone, 'plain') : null,
      row.assigned_to ? pill(`Held by ${row.assigned_to}`, 'good') : null,
      row.handoff_reason ? pill(reasonLabel(row.handoff_reason), 'plain') : null,
      row.opted_out ? pill('Opted out', 'bad') : null,
    );
    drawActions();
  }

  function drawChat() {
    if (!detail) return;
    const inline = sortedEvents().filter((event) => INLINE_EVENTS.has(event.kind));
    const entries = [
      ...[...messages.values()].map((message) => ({ at: message.created_at, id: message.id, node: () => bubble(message), key: `${message.id}:${message.status}:${message.reason}` })),
      ...inline.map((event) => ({ at: event.at, id: String(event.id), node: () => noteLine(event), key: `e${event.id}` })),
    ].sort((a, b) => new Date(a.at).getTime() - new Date(b.at).getTime() || (a.id < b.id ? -1 : 1));
    const signature = entries.map((entry) => entry.key).join('|');
    if (signature === chatSignature) return;
    const stick = chatSignature === '' || chat.scrollHeight - chat.scrollTop - chat.clientHeight < 48;
    chatSignature = signature;
    replace(chat, entries.length ? entries.map((entry) => entry.node()) : h('li', { class: 'note-line', text: 'No messages yet.' }));
    if (stick) chat.scrollTop = chat.scrollHeight;
  }

  function drawSide() {
    if (!detail) return;
    const signature = JSON.stringify([detail.thread, [...events.keys()], hasMoreEvents, detail.closed_note, detail.whatsapp_window_closes_at]);
    if (signature === sideSignature) return;
    sideSignature = signature;
    const row = detail.thread;
    const closes = detail.whatsapp_window_closes_at;
    const windowOpen = closes && new Date(closes).getTime() > Date.now();
    const fact = (/** @type {string} */ label, /** @type {string} */ value) => [h('dt', { text: label }), h('dd', { text: value })];
    replace(
      side,
      h(
        'dl',
        { class: 'facts' },
        fact('Channel', channelLabel(row.channel)),
        fact('Held by', row.assigned_to ?? 'Nobody'),
        row.handoff_reason ? fact('Why it moved', reasonLabel(row.handoff_reason)) : null,
        fact('Bot misses in a row', String(row.misses)),
        closes ? fact('WhatsApp window', windowOpen ? `Open until ${dateTime(closes)}` : `Closed since ${dateTime(closes)}`) : null,
        detail.closed_note ? fact('Closing note', detail.closed_note) : null,
      ),
      h('h2', { text: 'Timeline' }),
      hasMoreEvents ? h('p', { class: 'muted', text: 'Older events are not shown. Load older messages to see them.' }) : null,
      h(
        'ol',
        { class: 'timeline', 'aria-label': 'Timeline of state changes' },
        sortedEvents().map((event) =>
          h(
            'li',
            {},
            h('div', { class: 'head' }, h('span', { class: 'name', text: eventLabel(event.kind) }), h('time', { datetime: event.at, text: dateTime(event.at) })),
            event.reason ? h('span', { class: 'detail', text: `Reason: ${reasonLabel(event.reason)}` }) : null,
            event.detail ? h('span', { class: 'detail', text: `${event.detail} (${event.actor})` }) : null,
          ),
        ),
      ),
    );
  }

  function drawComposer() {
    if (!detail) return;
    const check = detail.send_check;
    const mine = detail.can_reply;
    const closed = check.reason === 'window_closed';
    const optedOut = check.reason === 'opted_out';
    const blocked = !mine || closed || optedOut;
    /** @type {{ tone: string, lines: string[] }} */
    let view;
    if (!mine) {
      view = { tone: '', lines: [detail.reply_note ?? 'You cannot reply to this thread.'] };
    } else if (optedOut) {
      view = { tone: 'bad', lines: [check.message ?? 'The customer opted out.', check.fix ?? ''] };
    } else if (closed) {
      const when = detail.whatsapp_window_closes_at ? ` It closed ${dateTime(detail.whatsapp_window_closes_at)}.` : '';
      view = {
        tone: 'warn',
        lines: [`${check.message ?? 'The WhatsApp window is closed.'}${when}`, check.fix ?? '', check.template_allowed ? '' : (check.template_message ?? '')],
      };
    } else if (check.reason === 'quiet_hours') {
      view = { tone: 'warn', lines: [check.message ?? 'Quiet hours are on.', 'You can write the reply now.'] };
    } else {
      view = { tone: 'good', lines: ['The reply goes out as soon as you send it.'] };
    }
    banner.className = `banner ${view.tone}`;
    replace(banner, view.lines.filter(Boolean).map((line, index) => h('span', { class: index > 0 ? 'fix' : '', text: line })));
    text.disabled = blocked || sending;
    sendButton.textContent = check.reason === 'quiet_hours' ? 'Queue the reply' : 'Send reply';
    const used = text.value.trim().length;
    sendButton.disabled = blocked || sending || used === 0;
    counter.textContent = `${used} of ${maxChars}`;
    counter.classList.toggle('over', used > maxChars);
    const offer = mine && (closed || check.template_offered);
    templateButton.hidden = !offer;
    templateButton.disabled = sending || !check.template_allowed;
  }

  function drawAll() {
    drawHead();
    drawChat();
    drawSide();
    drawComposer();
  }

  /**
   * Folds a page of the thread into what is loaded. `replace` forgets what was loaded before.
   * @param {any} page
   * @param {boolean} [fresh]
   */
  function apply(page, fresh = false) {
    detail = page;
    if (fresh) {
      messages.clear();
      events.clear();
    }
    for (const message of page.messages) messages.set(message.id, message);
    for (const event of page.events) events.set(event.id, event);
    if (fresh || !loaded) {
      hasMore = page.has_more_messages;
      hasMoreEvents = page.has_more_events;
      oldestId = page.oldest_message_id;
    }
    newestId = page.newest_message_id ?? newestId;
    loaded = true;
    olderButton.hidden = !hasMore;
  }

  /** The first view and every action load the newest page. A poll asks only for the newest few and merges them. */
  async function refresh() {
    if (disposed || busy || sending || loadingOlder) return;
    try {
      if (!loaded) {
        apply(await api(`/api/threads/${id}?limit=${PAGE}`), true);
      } else {
        const poll = await api(`/api/threads/${id}?limit=${POLL_PAGE}`);
        const overlaps = !newestId || poll.messages.some((/** @type {Message} */ m) => m.id === newestId) || !poll.has_more_messages;
        // More new messages than one poll page holds would leave a gap, so start again from the newest page.
        apply(overlaps ? poll : await api(`/api/threads/${id}?limit=${PAGE}`), !overlaps);
      }
      drawAll();
    } catch (error) {
      if (!loaded) {
        replace(root, h('section', { class: 'band pad' }, h('a', { class: 'back', href: '#/board/waiting', text: 'Back to threads' }), h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) })));
      }
    }
  }

  async function loadOlder() {
    if (!oldestId || loadingOlder) return;
    loadingOlder = true;
    olderButton.disabled = true;
    try {
      const page = await api(`/api/threads/${id}?before=${encodeURIComponent(oldestId)}&limit=${PAGE}`);
      const fromBottom = chat.scrollHeight - chat.scrollTop;
      for (const message of page.messages) messages.set(message.id, message);
      for (const event of page.events) events.set(event.id, event);
      hasMore = page.has_more_messages;
      hasMoreEvents = page.has_more_events;
      oldestId = page.oldest_message_id ?? oldestId;
      olderButton.hidden = !hasMore;
      chatSignature = '';
      sideSignature = '';
      drawChat();
      drawSide();
      // Keep the message the person was reading where it was.
      chat.scrollTop = chat.scrollHeight - fromBottom;
    } catch (error) {
      toast(errorMessage(error));
    } finally {
      loadingOlder = false;
      olderButton.disabled = false;
    }
  }

  /** @param {() => Promise<any>} send @param {string} done */
  async function submit(send, done) {
    sending = true;
    problem.hidden = true;
    drawComposer();
    try {
      const outcome = await send();
      text.value = '';
      attempted = false;
      replyKey = newKey();
      templateKey = newKey();
      toast(outcome.status === 'held' ? outcome.message : done);
      sending = false;
      await refresh();
      text.focus();
    } catch (error) {
      attempted = true;
      sending = false;
      if (error instanceof ApiError) {
        shownError(error.message, error.body.fix ?? '');
        if (error.code === 'unconfirmed') shownError(error.message, 'Press send again to retry. Sent drops a duplicate.');
      } else {
        shownError(errorMessage(error), '');
      }
      await refresh();
    }
    sending = false;
    drawComposer();
  }

  olderButton.addEventListener('click', loadOlder);
  composer.addEventListener('submit', (event) => {
    event.preventDefault();
    const body = text.value.trim();
    if (!body || sendButton.disabled) return;
    submit(() => api(`/api/threads/${id}/reply`, { method: 'POST', body: { text: body, client_key: replyKey } }), 'Reply sent.');
  });
  templateButton.addEventListener('click', () => {
    submit(() => api(`/api/threads/${id}/follow-up`, { method: 'POST', body: { client_key: templateKey } }), 'Follow up template sent.');
  });
  text.addEventListener('input', () => {
    // After a failed try, an edited text is a new request. An unchanged text keeps its key, so Sent drops a duplicate.
    if (attempted) {
      replyKey = newKey();
      attempted = false;
    }
    drawComposer();
  });
  text.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      composer.requestSubmit();
    }
  });

  // Closing with a note
  const dialog = /** @type {HTMLDialogElement} */ ($('#close-dialog'));
  const closeForm = /** @type {HTMLFormElement} */ ($('#close-form'));
  const note = /** @type {HTMLTextAreaElement} */ ($('#close-note'));
  function openClose() {
    note.value = '';
    dialog.showModal();
    note.focus();
  }
  $('#close-cancel').onclick = () => dialog.close();
  closeForm.onsubmit = async (event) => {
    event.preventDefault();
    dialog.close();
    await change('close', 'Thread closed.', { note: note.value });
  };

  refresh().then(() => ctx.focusHeading());
  const timer = window.setInterval(() => {
    if (document.visibilityState === 'visible' && !dialog.open) refresh();
  }, REFRESH_MS);
  return () => {
    disposed = true;
    window.clearInterval(timer);
    closeForm.onsubmit = null;
    if (dialog.open) dialog.close();
  };
}

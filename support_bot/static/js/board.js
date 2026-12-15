import { api, errorMessage } from './api.js';
import { h, replace, toast } from './dom.js';
import { ago, channelLabel, duration, reasonLabel } from './format.js';
import { emptyState, pill } from './parts.js';

const REFRESH_MS = 4000;

const TABS = [
  { id: 'waiting', label: 'Waiting', empty: ['Nobody is waiting.', 'Customers who ask for a person appear here, oldest first.'] },
  { id: 'with_person', label: 'With a person', empty: ['No thread is with a person.', 'Take a waiting thread to start.'] },
  { id: 'bot', label: 'Bot', empty: ['The bot has no open threads.', 'A customer who texts the line starts one.'] },
  { id: 'closed', label: 'Closed', empty: ['No closed threads yet.', 'Closed threads reopen when the customer writes again.'] },
];

/**
 * @typedef {{ id: string, state: string, name: string | null, phone: string, channel: string, assigned_to: string | null, handoff_reason: string | null, opted_out: boolean, last_message_at: string, last_direction: string | null, preview: string, waiting_seconds: number | null }} Row
 */

/** @param {Row} row */
function title(row) {
  return row.name || row.phone;
}

/** @param {Row} row */
function renderRow(row) {
  const initial = (row.name || '#').trim().charAt(0).toUpperCase();
  const prefix = row.last_direction === 'out' ? 'Reply: ' : '';
  return h(
    'li',
    { class: `row ${row.state}` },
    h(
      'a',
      { href: `#/thread/${row.id}` },
      h('span', { class: 'avatar', 'aria-hidden': 'true', text: initial }),
      h(
        'div',
        { class: 'who' },
        h('strong', { text: title(row) }),
        row.name ? h('span', { class: 'muted mono', text: ` ${row.phone}` }) : null,
        h('p', { class: 'preview', text: `${prefix}${row.preview}` }),
      ),
      h(
        'div',
        { class: 'meta' },
        pill(channelLabel(row.channel), 'plain'),
        row.state === 'waiting' && row.waiting_seconds !== null ? pill(`Waiting ${duration(row.waiting_seconds)}`, 'warn') : null,
        row.state === 'waiting' && row.handoff_reason ? pill(reasonLabel(row.handoff_reason), 'plain') : null,
        row.state === 'with_person' && row.assigned_to ? pill(row.assigned_to, 'good') : null,
        row.opted_out ? pill('Opted out', 'bad') : null,
        h('time', { datetime: row.last_message_at, text: ago(row.last_message_at) }),
      ),
    ),
  );
}

/**
 * @param {HTMLElement} root
 * @param {{ arg: string }} params
 * @param {import('./app.js').Context} ctx
 * @returns {() => void}
 */
export function mount(root, params, ctx) {
  let tab = TABS.some((entry) => entry.id === params.arg) ? params.arg : 'waiting';
  let signature = '';

  const stats = h('div', { class: 'stats' });
  const heldNote = h('p', { class: 'note muted mt-10', hidden: true });
  const tabs = h('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Thread state' });
  const list = h('div', { id: 'thread-panel', role: 'tabpanel', 'aria-live': 'polite', class: 'mt-14' });

  replace(
    root,
    h(
      'section',
      { class: 'band pad' },
      h('p', { class: 'eyebrow', text: 'Support line' }),
      h('h1', { class: 'mt-14', text: 'Threads' }),
      h('p', { class: 'lede mt-14', text: 'Texts the bot answered, and the ones that need a person. The oldest waiting thread is first.' }),
    ),
    h('section', { class: 'band pad', 'aria-label': 'Overview' }, stats, heldNote),
    h('section', { class: 'band pad' }, h('div', { class: 'section-title' }, h('h2', { text: 'Conversations' }), tabs), list),
  );

  /** @param {Record<string, number>} counts */
  function drawTabs(counts) {
    const hadFocus = tabs.contains(document.activeElement);
    replace(
      tabs,
      TABS.map((entry) => {
        const on = entry.id === tab;
        return h(
          'button',
          {
            type: 'button',
            role: 'tab',
            id: `tab-${entry.id}`,
            'aria-selected': String(on),
            'aria-controls': 'thread-panel',
            tabindex: on ? '0' : '-1',
            onclick: () => select(entry.id),
            onkeydown: (/** @type {KeyboardEvent} */ event) => {
              const at = TABS.findIndex((item) => item.id === entry.id);
              const keys = { ArrowRight: (at + 1) % TABS.length, ArrowLeft: (at + TABS.length - 1) % TABS.length, Home: 0, End: TABS.length - 1 };
              if (!(event.key in keys)) return;
              event.preventDefault();
              select(TABS[keys[/** @type {keyof typeof keys} */ (event.key)]].id, true);
            },
          },
          entry.label,
          h('span', { class: 'count', text: String(counts[entry.id] ?? 0) }),
        );
      }),
    );
    list.setAttribute('aria-labelledby', `tab-${tab}`);
    if (hadFocus) /** @type {HTMLElement} */ (tabs.querySelector('[aria-selected="true"]')).focus();
  }

  /** @param {string} id @param {boolean} [focus] */
  function select(id, focus = false) {
    tab = id;
    signature = '';
    window.history.replaceState(null, '', `#/board/${id}`);
    refresh().then(() => {
      if (focus) /** @type {HTMLElement} */ (tabs.querySelector('[aria-selected="true"]'))?.focus();
    });
  }

  /** @param {any} summary */
  function drawStats(summary) {
    const waiting = summary.counts.waiting;
    const longest = summary.waiting_longest ? `Longest wait ${duration(summary.waiting_longest.seconds)}` : 'Nobody is waiting';
    replace(
      stats,
      h('div', { class: `stat warn${waiting ? ' hot' : ''}` }, h('span', { text: String(waiting) }), h('small', { text: 'Waiting for a person' }), h('small', { class: 'muted', text: longest })),
      h('div', { class: 'stat' }, h('span', { text: String(summary.counts.with_person) }), h('small', { text: 'With a person' })),
      h('div', { class: 'stat' }, h('span', { text: String(summary.bot_replies_today) }), h('small', { text: 'Bot replies today' })),
      h('div', { class: `stat warn${summary.failed_sends ? ' hot' : ''}` }, h('span', { text: String(summary.failed_sends) }), h('small', { text: 'Failed sends, 24 hours' })),
    );
    heldNote.hidden = summary.held_texts === 0;
    if (summary.held_texts) {
      replace(
        heldNote,
        `${summary.held_texts} text${summary.held_texts === 1 ? ' is' : 's are'} held until quiet hours end. `,
        h('button', { type: 'button', class: 'btn btn-ghost btn-sm', onclick: sendHeld, text: 'Send held texts that are due' }),
      );
    }
  }

  async function sendHeld() {
    try {
      const result = await api('/api/flush', { method: 'POST' });
      toast(`Sent ${result.sent}, still held ${result.held_again}, dropped ${result.cancelled}.`);
      signature = '';
      await refresh();
    } catch (error) {
      toast(errorMessage(error));
    }
  }

  async function refresh() {
    try {
      const [summary, listing] = await Promise.all([api('/api/summary'), api(`/api/threads?state=${tab}`)]);
      const next = JSON.stringify([summary, listing, tab]);
      if (next === signature) return;
      signature = next;
      drawStats(summary);
      drawTabs(listing.counts);
      const entry = TABS.find((item) => item.id === tab) ?? TABS[0];
      const focused = list.contains(document.activeElement) ? document.activeElement?.getAttribute('href') : null;
      replace(
        list,
        listing.threads.length === 0 ? emptyState(entry.empty[0], entry.empty[1]) : h('ul', { class: 'list' }, listing.threads.map(renderRow)),
      );
      if (focused) {
        const again = [...list.querySelectorAll('a')].find((link) => link.getAttribute('href') === focused);
        if (again) again.focus();
      }
    } catch (error) {
      if (signature === '') replace(list, h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) }));
    }
  }

  refresh().then(() => ctx.focusHeading());
  const timer = window.setInterval(() => {
    if (document.visibilityState === 'visible') refresh();
  }, REFRESH_MS);
  return () => window.clearInterval(timer);
}

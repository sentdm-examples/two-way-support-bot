import { api, errorMessage } from './api.js';
import { h, replace, toast } from './dom.js';
import { checkTone } from './format.js';
import { pill } from './parts.js';

const OVERALL = {
  ok: ['Everything is ready.', 'good', 'OK'],
  warn: ['The line works, with warnings.', 'warn', 'Warning'],
  fail: ['The line is not ready yet.', 'bad', 'Failed'],
};

const CHECK_LABELS = { ok: 'OK', warn: 'Warning', fail: 'Failed', skipped: 'Skipped' };

/**
 * @typedef {{ id: string, label: string, status: string, detail: string, fix: string | null }} Check
 * @typedef {{ status: string, checks: Check[], checked_at: string }} Readiness
 */

/**
 * @param {HTMLElement} container
 * @param {Readiness} data
 */
function renderReady(container, data) {
  const [summary, tone, word] = OVERALL[/** @type {keyof typeof OVERALL} */ (data.status)] ?? [data.status, '', data.status];
  replace(
    container,
    h('div', { class: 'ready-head' }, h('p', {}, pill(word, tone), summary)),
    h(
      'ul',
      { class: 'ready-list' },
      data.checks.map((check) =>
        h(
          'li',
          {},
          pill(CHECK_LABELS[/** @type {keyof typeof CHECK_LABELS} */ (check.status)] ?? check.status, checkTone(check.status)),
          h('div', {}, h('strong', { text: check.label }), h('p', { class: 'muted', text: check.detail })),
          check.fix ? h('p', { class: 'fix', text: `Fix: ${check.fix}` }) : null,
        ),
      ),
    ),
  );
}

/**
 * @param {HTMLElement} root
 * @param {{ arg: string }} _params
 * @param {import('./app.js').Context} ctx
 * @returns {() => void}
 */
export function mount(root, _params, ctx) {
  const body = h('div', { class: 'card pad', 'aria-live': 'polite' }, h('p', { class: 'muted', text: 'Checking the setup.' }));
  const recheck = /** @type {HTMLButtonElement} */ (h('button', { type: 'button', class: 'btn btn-ghost btn-sm', text: 'Check again' }));

  replace(
    root,
    h(
      'section',
      { class: 'band pad' },
      h('p', { class: 'eyebrow', text: 'Setup' }),
      h('h1', { class: 'mt-14', text: 'Readiness' }),
      h('p', { class: 'lede mt-14', text: 'What the line needs to answer and send texts, and what to change when something is missing.' }),
    ),
    h('section', { class: 'band pad' }, h('div', { class: 'section-title' }, h('h2', { text: 'Checks' }), recheck), body),
  );

  /** @param {boolean} refresh */
  async function load(refresh) {
    try {
      /** @type {Readiness} */
      const data = await api(`/api/readiness${refresh ? '?refresh=true' : ''}`);
      renderReady(body, data);
    } catch (error) {
      replace(body, h('p', { class: 'alert-error', role: 'alert', text: `Readiness could not be loaded. ${errorMessage(error)}` }));
    }
  }

  recheck.addEventListener('click', async () => {
    recheck.disabled = true;
    await load(true);
    recheck.disabled = false;
    toast('Readiness checked again.');
  });

  load(false).then(() => ctx.focusHeading());
  return () => {};
}

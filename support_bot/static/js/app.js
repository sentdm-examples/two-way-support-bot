import { api, errorMessage } from './api.js';
import * as board from './board.js';
import { $, h, replace, toast } from './dom.js';
import { configure } from './format.js';
import * as orders from './orders.js';
import * as readiness from './readiness.js';
import * as thread from './thread.js';

/**
 * @typedef {{ required: boolean, signed_in: boolean, staff: string | null, default_staff: string, business_name: string, timezone: string, sandbox: boolean, max_message_chars: number, handoff_after_misses: number }} Session
 * @typedef {{ session: Session, focusHeading: () => void }} Context
 * @typedef {{ mount: (root: HTMLElement, params: { arg: string }, ctx: Context) => () => void }} View
 */

const root = $('#view');

/** @type {Record<string, { view: View, nav: string }>} */
const ROUTES = {
  board: { view: board, nav: 'nav-board' },
  thread: { view: thread, nav: 'nav-board' },
  readiness: { view: readiness, nav: 'nav-readiness' },
  orders: { view: orders, nav: 'nav-orders' },
};

/** @type {() => void} */
let dispose = () => {};
/** @type {Session} */
let session;

function focusHeading() {
  const heading = root.querySelector('h1');
  if (heading) {
    heading.setAttribute('tabindex', '-1');
    /** @type {HTMLElement} */ (heading).focus({ preventScroll: true });
  }
}

function render() {
  dispose();
  dispose = () => {};
  const [name = 'board', arg = ''] = window.location.hash.replace(/^#\/?/, '').split('/');
  const route = ROUTES[name] ?? ROUTES.board;
  for (const link of document.querySelectorAll('.tabnav a')) {
    if (link.id === route.nav) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  replace(root);
  dispose = route.view.mount(root, { arg }, { session, focusHeading });
}

async function start() {
  session = await api('/api/session');
  configure({ timezone: session.timezone, handoffAfterMisses: session.handoff_after_misses });
  if (session.required && !session.signed_in) {
    window.location.replace('/login');
    return;
  }
  $('#business').textContent = session.business_name;
  document.title = `${session.business_name} support console`;
  const mode = $('#mode');
  mode.textContent = session.sandbox ? 'Sandbox' : 'Live';
  mode.className = `mode ${session.sandbox ? 'sandbox' : 'live'}`;
  mode.title = session.sandbox ? 'Sandbox mode. Nothing is delivered to a phone.' : 'Live mode. Texts reach real phones.';
  $('#staff').textContent = session.staff ? `Signed in as ${session.staff}` : '';

  if (session.required) {
    const signOut = $('#signout');
    signOut.hidden = false;
    signOut.addEventListener('click', async () => {
      try {
        await api('/api/logout', { method: 'POST' });
        window.location.assign('/login');
      } catch (error) {
        toast(errorMessage(error));
      }
    });
  }

  window.addEventListener('hashchange', render);
  render();
}

start().catch((error) => {
  replace(root, h('section', { class: 'band pad' }, h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) })));
});

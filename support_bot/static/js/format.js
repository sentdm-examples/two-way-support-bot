/**
 * Takes the short id off a staff holder such as `Dana #ab12`. The timeline keeps it, the chat and the chips do not.
 * @param {string} text
 * @returns {string}
 */
export function withoutId(text) {
  return text.replace(/ #[0-9a-f]{4}\b/g, '');
}

/** Words for the codes the API returns, so the console never shows a raw code to staff. */

const STATES = {
  bot: ['Bot', 'info'],
  waiting: ['Waiting for a person', 'warn'],
  with_person: ['With a person', 'good'],
  closed: ['Closed', ''],
};

/** @param {string} state */
export function stateLabel(state) {
  return (STATES[/** @type {keyof typeof STATES} */ (state)] ?? [state])[0];
}

/** @param {string} state */
export function stateTone(state) {
  return (STATES[/** @type {keyof typeof STATES} */ (state)] ?? ['', ''])[1];
}

const CHANNELS = { sms: 'SMS', whatsapp: 'WhatsApp', rcs: 'RCS', unknown: 'Unknown channel' };

/** @param {string} channel */
export function channelLabel(channel) {
  return CHANNELS[/** @type {keyof typeof CHANNELS} */ (channel)] ?? channel;
}

/**
 * The note under a thread's heading when Sent routed the conversation to one of the organization's sender profiles.
 * @param {string} shortId The first characters of the profile id.
 */
export function profileNote(shortId) {
  return `Replies go out as sender profile ${shortId}.`;
}

/**
 * What the console needs from the session to word things the way the business runs: the time zone every time is
 * shown in, and how many misses move a thread to a person.
 */
const settings = { timezone: /** @type {string | undefined} */ (undefined), handoffAfterMisses: 2 };

/** @param {{ timezone?: string, handoffAfterMisses?: number }} values */
export function configure(values) {
  if (values.timezone) settings.timezone = values.timezone;
  if (values.handoffAfterMisses) settings.handoffAfterMisses = values.handoffAfterMisses;
}

/** Plain words for every reason code the server can send, from a handoff, a refused send or a failed delivery. */
const REASONS = {
  // why a thread moved to a person
  customer_asked: 'The customer asked for a person',
  needs_person: 'The topic needs a person',
  cancel_request: 'A request to cancel an order',
  refund_over_limit: 'A refund above the limit',
  refund_amount_unclear: 'A refund with an amount the bot could not read',
  // why a text was refused or held
  opted_out: 'The customer opted out',
  window_closed: 'The WhatsApp window is closed',
  quiet_hours: 'Held until quiet hours end',
  rate_limited: 'Sending limit reached',
  rate_limit: 'Sending limit reached',
  daily_limit: 'Daily sending limit reached',
  global_limit: 'The line reached its sending limit for now',
  country_blocked: 'That country is not allowed on this line',
  key_conflict: 'The same compose was sent with different text',
  inbound_limit: 'The customer wrote too many texts in an hour',
  too_long: 'Message too long',
  empty: 'Empty message',
  thread_not_found: 'The thread does not exist',
  not_with_person: 'Thread not taken',
  not_assigned: 'Held by someone else',
  not_bot_state: 'A person has the thread',
  unconfirmed: 'Sent did not confirm',
  template_missing: 'Template not approved',
  auth: 'Sent rejected the API key',
  rejected: 'Sent rejected the message',
  unavailable: 'Sent could not be reached',
  unknown: 'The text could not be sent',
  internal: 'An internal error stopped the text',
  // how a delivery ended
  failed: 'The text could not be delivered',
  blocked: 'The text was blocked',
  filtered: 'The text was filtered',
  undelivered: 'The text was not delivered',
  expired: 'The text expired before delivery',
};

/** @param {string | null | undefined} reason */
export function reasonLabel(reason) {
  if (!reason) return '';
  if (reason === 'misses') {
    const count = settings.handoffAfterMisses;
    return `The bot could not help ${count === 1 ? 'once' : `${count} times in a row`}`;
  }
  return REASONS[/** @type {keyof typeof REASONS} */ (reason)] ?? reason.replaceAll('_', ' ');
}

/** Plain words for every kind of entry in a thread's timeline. */
const EVENTS = {
  opened: 'Thread opened',
  handoff: 'Moved to a person',
  taken: 'Taken',
  released: 'Handed back to the bot',
  closed: 'Closed',
  reopened: 'Reopened by the customer',
  opted_out: 'Opted out',
  opted_in: 'Opted back in',
  held: 'Text held',
  held_cancelled: 'Held text dropped',
  retry_cancelled: 'Retry dropped',
  send_refused: 'Send refused',
  send_failed: 'Send failed',
  send_unconfirmed: 'Send not confirmed',
  delivery_failed: 'Delivery failed',
  inbound_dropped: 'Customer text dropped',
  country_blocked: 'Customer text blocked by country',
};

/** @param {string} kind */
export function eventLabel(kind) {
  return EVENTS[/** @type {keyof typeof EVENTS} */ (kind)] ?? kind.replaceAll('_', ' ');
}

/** How an outgoing message looks in the chat for each status Sent or this app can give it. */
const DELIVERY = {
  pending: { ticks: '\u2026', label: 'Queued', tone: '' },
  queued: { ticks: '\u2026', label: 'Queued', tone: '' },
  accepted: { ticks: '\u2026', label: 'Queued', tone: '' },
  held: { ticks: '\u23F8', label: 'Held for quiet hours', tone: 'warn' },
  unconfirmed: { ticks: '?', label: 'Not confirmed by Sent', tone: 'warn' },
  sent: { ticks: '\u2713', label: 'Sent', tone: 'good' },
  routed: { ticks: '\u2713', label: 'Sent', tone: 'good' },
  delivered: { ticks: '\u2713\u2713', label: 'Delivered', tone: 'good' },
  read: { ticks: '\u2713\u2713', label: 'Read', tone: 'read' },
  cancelled: { ticks: '\u2715', label: 'Cancelled', tone: 'warn' },
  failed: { ticks: '\u2715', label: 'Failed', tone: 'bad' },
  blocked: { ticks: '\u2715', label: 'Blocked', tone: 'bad' },
  filtered: { ticks: '\u2715', label: 'Filtered', tone: 'bad' },
  undelivered: { ticks: '\u2715', label: 'Undelivered', tone: 'bad' },
  expired: { ticks: '\u2715', label: 'Expired', tone: 'bad' },
  received: { ticks: '', label: '', tone: '' },
};

/**
 * How a message looks in the chat: ticks, a word for screen readers and a tone.
 * @param {string} status
 * @returns {{ ticks: string, label: string, tone: string }}
 */
export function deliveryView(status) {
  const known = DELIVERY[/** @type {keyof typeof DELIVERY} */ (status)];
  if (known) return known;
  return { ticks: '\u2715', label: status ? status.charAt(0).toUpperCase() + status.slice(1) : 'Failed', tone: 'bad' };
}

/**
 * A time of day in the business time zone, with the zone's short name.
 * @param {string} iso
 * @returns {string}
 */
export function clock(iso) {
  return new Intl.DateTimeFormat('en-US', {
    hour: 'numeric',
    minute: '2-digit',
    timeZone: settings.timezone,
    timeZoneName: 'short',
  }).format(new Date(iso));
}

/**
 * A date and time in the business time zone, with the zone's short name.
 * @param {string} iso
 * @returns {string}
 */
export function dateTime(iso) {
  return new Intl.DateTimeFormat('en-US', {
    weekday: 'short',
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
    timeZone: settings.timezone,
    timeZoneName: 'short',
  }).format(new Date(iso));
}

/**
 * A length of time in the largest sensible unit.
 * @param {number} seconds
 * @returns {string}
 */
export function duration(seconds) {
  if (seconds < 60) return 'under a minute';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours} h ${minutes % 60} min`;
  return `${Math.floor(hours / 24)} days`;
}

/**
 * @param {string} iso
 * @param {number} [now]
 * @returns {string}
 */
export function ago(iso, now = Date.now()) {
  const seconds = Math.max(0, Math.floor((now - new Date(iso).getTime()) / 1000));
  return seconds < 60 ? 'just now' : `${duration(seconds)} ago`;
}

/**
 * @param {number} cents
 * @returns {string}
 */
export function money(cents) {
  return new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD' }).format(cents / 100);
}

/**
 * @param {string} status
 * @returns {'good' | 'warn' | 'bad' | ''}
 */
export function checkTone(status) {
  if (status === 'ok') return 'good';
  if (status === 'warn') return 'warn';
  if (status === 'fail') return 'bad';
  return '';
}

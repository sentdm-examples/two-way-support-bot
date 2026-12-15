import { h } from './dom.js';

/**
 * @param {string} text
 * @param {string} [tone]
 * @param {string} [title]
 */
export function pill(text, tone = '', title) {
  return h('span', { class: `pill ${tone || 'plain'}`, title, text });
}

/**
 * One term and value pair for a details list.
 * @param {string} label
 * @param {string} value
 * @param {string} [className]
 */
export function fact(label, value, className) {
  return h('div', {}, h('dt', { text: label }), h('dd', { text: value, class: className }));
}

/**
 * @param {string} title
 * @param {string} sentence
 */
export function emptyState(title, sentence) {
  return h('div', { class: 'empty' }, h('strong', { text: title }), h('p', { text: sentence }));
}

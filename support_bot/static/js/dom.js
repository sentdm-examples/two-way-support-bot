/** @typedef {Node | string | null | undefined | false | ChildList} Child */
/** @typedef {Child[]} ChildList */

/**
 * Builds an element. Text always goes through text nodes and is never parsed as markup.
 * @param {string} tag
 * @param {Record<string, unknown>} [props]
 * @param {...Child} children
 * @returns {HTMLElement}
 */
export function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'class') node.className = String(value);
    else if (key === 'text') node.textContent = String(value);
    else if (key.startsWith('on') && typeof value === 'function') node.addEventListener(key.slice(2), /** @type {EventListener} */ (value));
    else if (key.startsWith('--')) node.style.setProperty(key, String(value));
    else node.setAttribute(key, value === true ? '' : String(value));
  }
  append(node, children);
  return node;
}

/**
 * @param {Node} parent
 * @param {ChildList} children
 */
function append(parent, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) append(parent, child);
    else parent.append(child);
  }
}

/**
 * @param {Node} parent
 * @param {...Child} children
 */
export function replace(parent, ...children) {
  parent.textContent = '';
  append(parent, children);
}

/**
 * @template {HTMLElement} T
 * @param {string} selector
 * @param {ParentNode} [root]
 * @returns {T}
 */
export function $(selector, root = document) {
  const node = root.querySelector(selector);
  if (!node) throw new Error(`Missing element ${selector}`);
  return /** @type {T} */ (node);
}

/** @type {number | undefined} */
let toastTimer;

/**
 * Shows a short message in the status region.
 * @param {string} message
 */
export function toast(message) {
  const node = $('#toast');
  node.textContent = message;
  if (!node.matches(':popover-open')) node.showPopover();
  clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => node.hidePopover(), 5000);
}

/**
 * Closes a modal dialog on a backdrop click.
 * @param {HTMLDialogElement} dialog
 */
export function closeOnBackdrop(dialog) {
  dialog.addEventListener('click', (event) => {
    if (event.target === dialog) dialog.close();
  });
}

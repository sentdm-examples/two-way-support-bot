import { api, errorMessage } from './api.js';
import { $ } from './dom.js';

const form = $('#login-form');
const field = /** @type {HTMLInputElement} */ ($('#password'));
const nameField = /** @type {HTMLInputElement} */ ($('#name'));
const reveal = $('#reveal');
const submit = /** @type {HTMLButtonElement} */ ($('#submit'));
const alert = $('#error');

/** @param {string} message */
function fail(message) {
  alert.textContent = message;
  alert.hidden = false;
  field.classList.remove('shake');
  void field.offsetWidth;
  field.classList.add('shake');
  field.focus();
  field.select();
}

reveal.addEventListener('click', () => {
  const show = field.type === 'password';
  field.type = show ? 'text' : 'password';
  reveal.textContent = show ? 'Hide' : 'Show';
  reveal.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
});

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  alert.hidden = true;
  if (!field.value) {
    fail('Enter the password.');
    return;
  }
  submit.disabled = true;
  try {
    await api('/api/login', { method: 'POST', body: { password: field.value, name: nameField.value } });
    window.location.assign('/');
  } catch (error) {
    fail(errorMessage(error));
    submit.disabled = false;
  }
});

async function start() {
  try {
    const session = await api('/api/session');
    if (!session.required || session.signed_in) {
      window.location.replace('/');
      return;
    }
    $('#business').textContent = session.business_name;
    document.title = `${session.business_name} support sign in`;
    nameField.value = session.default_staff;
  } catch {
    // The form still works. The business name stays as written in the page.
  }
}

field.focus();
start();

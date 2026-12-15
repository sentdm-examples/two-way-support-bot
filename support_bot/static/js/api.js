export class ApiError extends Error {
  /**
   * @param {string} message
   * @param {number} status
   * @param {string} [code]
   * @param {Record<string, any>} [body]
   */
  constructor(message, status, code, body = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.body = body;
  }
}

const OPEN_PATHS = new Set(['/api/login', '/api/session']);

/**
 * Calls the JSON API. A 401 on a console route sends the browser to the sign in page.
 * @param {string} path
 * @param {{ method?: string, body?: unknown }} [options]
 * @returns {Promise<any>}
 */
export async function api(path, { method = 'GET', body } = {}) {
  /** @type {Response} */
  let response;
  try {
    response = await fetch(path, {
      method,
      credentials: 'same-origin',
      headers: body === undefined ? undefined : { 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError('The server could not be reached. Check your connection and try again.', 0);
  }

  /** @type {any} */
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }

  if (response.status === 401 && !OPEN_PATHS.has(path.split('?')[0])) {
    window.location.assign('/login');
    return new Promise(() => {});
  }
  if (!response.ok) {
    throw new ApiError(data?.error ?? `The request failed with status ${response.status}.`, response.status, data?.code, data ?? {});
  }
  return data;
}

/**
 * @param {unknown} error
 * @returns {string}
 */
export function errorMessage(error) {
  return error instanceof Error ? error.message : 'Something went wrong. Try again.';
}

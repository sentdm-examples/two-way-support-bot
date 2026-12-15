# Security design

## Threat model

The line has a public phone number and a public webhook address, so these parties matter.

| Party | What they can try | Where it is handled |
| --- | --- | --- |
| Anyone who texts the number | Make the bot say something it should not, read someone else's order, run up sending cost, flood a thread | The knowledge file and fixed messages, the order binding, the limits below |
| Anyone who finds the webhook address | Forge or replay an event to send texts or change opt outs | Signature, replay window and event claim |
| Anyone who finds the console address | Guess the password, ride a stolen cookie, post from another site | Login lockout, session rules, origin check, headers |
| A person with the console password | Read every thread, write as any name | Not prevented, see [Known limits](#known-limits) |
| A person who reads logs or the database | Collect numbers and texts | Masking, what is logged, what is stored |

The app assumes that the platform ends TLS in front of it. Sent and the carrier see every text in clear, and no rule here changes that.

## The webhook

`POST /webhooks/sent` in `support_bot/webhooks.py` and `support_bot/verify.py`.

- Without `WEBHOOK_SECRET` every delivery is refused with a 503 and a fixed message that names no setting. The log line names the variable.
- Sent signs a delivery with HMAC SHA256 over `id.timestamp.body`, keyed with the base64 decoded part of the `whsec_` secret. The check compares in constant time against every `v1,` candidate in the header. A secret that is not valid base64 rejects everything.
- Two header sets are read and never mixed. `webhook-id`, `webhook-timestamp` and `webhook-signature` are the current set. The older `x-webhook-*` set is accepted too. Missing headers answer 400.
- The timestamp must be 1 to 12 digits and within 300 seconds of now in either direction. Anything else answers 400 or 401.
- A body larger than 64 KB answers 413, whether the size is declared or streamed. A body that is not a JSON object answers 400.
- The event id is claimed by inserting it into `webhook_events`, whose key is unique. A second delivery of the same id answers 200 `duplicate` and does nothing. In the older set the event id header is not signed, so the claim key is a hash of the signed id, the timestamp and the signature, and changing that header changes nothing.
- A failure while handling releases the claim and answers 500, so Sent retries. Failures are counted per event id in the database, and the third failure keeps the claim and answers 200 `dropped`, so one bad event cannot be retried forever.
- A status for a message that is not recorded yet answers 503 `retry_later` once, and only when the event is at most 15 seconds old, because the send may still be on its way to the database. Sent's retry of the same event, and any older or untimed event, answers 200 `unknown_message`. This also covers the status events Sent posts for its own replies to STOP, START and HELP, which are for messages this app never created. Each dropped event leaves one debug log line with the event name only.
- An inbound text is stored once by its Sent message id, which is unique in the database. A repeated delivery cannot send a second reply. A claim on the stored text lasts 60 seconds and is given back on failure.
- The customer's number is the `inbound_number` of the signed body, normalized to E.164. The text is cut at 1600 characters and the channel is mapped to `sms`, `whatsapp`, `rcs` or `unknown`.
- An inheritable webhook also receives the events of the organization's other sender profiles, including customers who never wrote to this app's number. The app stores what it receives: the number, the text and the profile id of each inbound text. Register `--inheritable` only for an organization whose profiles all belong to this support line, and use a dedicated Sent account for production. The profile id is shown in the console only as its first 8 characters.

## Order lookup

The bot shows an order only when the order's stored phone equals the number of the contact that sent the text. The number comes from the signed webhook, not from the text. An unknown order number and another customer's order number give the same `order_not_found` message and both count as a miss, so a reply never confirms that an order exists. A refund or a cancel request that names someone else's order gets the same message. A cancel request for the sender's own order moves the thread to a person, and the bot cancels nothing. The reply holds only the order number, the status text, the items and the delivery date. Nothing writes orders from customer input. Orders enter only through `python -m support_bot.cli orders import`, which an operator runs.

## Outbound sends

Every text goes through `OutboundService`, and the checks run in one transaction that locks the thread row (a write lock on SQLite).

- A bot reply needs the thread to be in `bot`. A staff send needs `with_person` and the sender to be the holder. Both are refused with a reason otherwise.
- Bot and system texts to a number outside `ALLOWED_COUNTRY_CODES` are refused.
- A text is refused when it is empty or longer than `MAX_MESSAGE_CHARS`, when the contact opted out, when the WhatsApp window is closed, or when a limit is full. Quiet hours hold the text instead. The one exception is the reply to HELP.
- A bot reply has the key `reply:<inbound message id>`, so the same inbound text yields one reply. A staff send has the key `staff:<thread>:<client key>`. The same client key with other text answers 409 `key_conflict` and sends nothing.
- When Sent does not confirm a send (a timeout, a 5xx), the text is stored as `unconfirmed` and may be retried under the same key, so Sent drops a duplicate. Before any retry or release of a held text the checks run again, and a text the rules no longer allow is cancelled with a timeline event. A definite refusal retires the key, so a later retry is a new request. The periodic retry stops after an hour.
- The SDK does not retry on its own, so only this code decides when a request repeats.

## Console login and sessions

- The password is checked with scrypt (N=16384, r=8, p=1). Both sides are derived with a salt that is new for each process and compared in constant time. A password over 1024 characters is refused without hashing.
- A login attempt is counted against the client address before the password is compared, so parallel guesses all count. Five attempts per address in 5 minutes are allowed, and a right password clears the count. An IPv6 address counts as its /64. After 50 failures from anywhere in 5 minutes, every login is refused for a minute. The counters are rows in the database, so they hold across instances and restarts.
- At most 4 password checks run at once in a process. The next one answers 429 `busy`, because each check uses memory and time.
- The session cookie is `<expiry>.<session id>.<staff id>.<name>.<signature>`. The signature is an HMAC SHA256 under a key derived from `SESSION_SECRET` only, never from the password. With no secret, on a loopback host, the key is random and sessions end with the process. A session lasts 12 hours, and each login makes a new random 24 character session id.
- Signing out writes the session id to `revoked_sessions` until the cookie would have expired, so it holds on every instance.
- The cookie is `HttpOnly`, `SameSite=Strict` and `Path=/`. It is `Secure` and named with the `__Host-` prefix over https and on any host that is not a loopback name.
- A POST, PUT, PATCH or DELETE must carry an `Origin` equal to the address in use in scheme, host and port. Without `Origin`, the request passes unless `Sec-Fetch-Site` says another site. The webhook, the cron route and `/healthz` are exempt, because they carry their own proof or hold nothing.
- `TRUST_PROXY` makes the app believe `X-Forwarded-For`, `-Proto` and `-Host`, taking the entry the nearest proxy added. Without it those headers are ignored.
- With no `ADMIN_PASSWORD`, the console answers only on `localhost`, `127.0.0.1` and `::1`, and refuses other hosts with a 403. A non loopback `HOST` needs a password of 10 characters and a session secret of 16, or the app does not start.
- `/api/cron/flush` needs `Authorization: Bearer <CRON_SECRET>`, compared in constant time. Without `CRON_SECRET` it answers 404.

## Staff identity

The sign in form asks for a name. The server issues a random id for each browser, keeps it in a signed cookie for a year, and stores a thread's holder as `Name #ab12` with the first four characters of that id. Two people who type the same name are two holders. The send limiter counts by id, so a new name does not give a new budget. Only the holder can hand back or close a held thread.

## Headers and the console page

Every answer carries `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`, plus `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, a `Permissions-Policy` that turns off camera, microphone and location, and `Cross-Origin-Opener-Policy: same-origin`. Hosts that are not loopback also get `Strict-Transport-Security`. Everything under `/api/` is `Cache-Control: no-store`. The console has no inline script or style and no `innerHTML`: customer text reaches the page only through `textContent`. The interactive API docs are switched off.

## Masking

Phone numbers in API answers are shown as the first two characters and the last four, for example `+1***0132`. Message bodies, previews, notes, event details and failure reasons also have every run of 7 or more digits that looks like a number masked, in common spellings. The same masking applies to the reason text of a failed send before it is stored. The check is a pattern, so a number spelled out in words or split by letters is not found.

## What is stored and what is not

| Stored | Not stored |
| --- | --- |
| Contacts: the full number in E.164, the name Sent sends, the opt flag, the channel, the time of the last text | The API key, the webhook secret, the console password and the session secret. They live in the environment |
| Messages: the full text of customer, bot and staff messages, status, Sent message id, price, idempotency key | The raw webhook body and its headers |
| The timeline: reasons, details and the holder's display name | Request bodies. The app writes no request log of its own, see the note below |
| Webhook event ids and event names, and the Sent message id | Password hashes. The hash exists in memory only |
| Rate counters. Login counters hold the client address, or the /64 of an IPv6 address | Session contents. Only the id of a signed out session is kept |
| Orders you import: order number, the customer's number and name, status, items, date and total | |

The app logs event names, exception type names and warnings. It never logs a request body, a message text or a number, and a test covers that for the webhook. uvicorn's own access log is on by default and prints the method, the path and the client address of each request to the process output. For a console route the path holds a thread id, and behind a proxy the address is the proxy's.

`RETENTION_DAYS` removes the timeline events of closed threads. Webhook claims go after a day, counters after two and signed out sessions when they expire. Messages and contacts are kept until someone removes them from the database.

## Secrets

Settings keep secrets out of `repr`, and validation errors do not echo input values. `python -m support_bot.cli webhook register` writes `WEBHOOK_SECRET` to `.env` with mode 600 and does not print it. `doctor` prints no secret. `.env` is ignored by git and by the Docker build context. The demo uses a fixed password and a fixed webhook secret that are printed on screen and are worth nothing elsewhere, and it binds `127.0.0.1` only.

## Automated checks

CI runs `ruff`, `mypy` in strict mode, the prose check, the tests on SQLite and Postgres, and `pip-audit`. CodeQL scans the code, and a dependency review runs on pull requests.

## Known limits

- Postgres can echo a `DETAIL` line for a unique violation, such as `Key (phone)=(...) already exists`. The app catches the unique violations it expects. An unexpected database error that reaches uvicorn is logged with its message, and on Postgres that message can hold the value that clashed, which may be a number. SQLite names the column and not the value. This is how the driver words the error and no test here triggers it. Set the log level and any error tracker with that in mind.
- The scrypt concurrency cap is per process. Several instances allow several times as many checks at once, and each has its own salt.
- The staff identity is a display name behind one shared password. Anyone with the password can type any name, so the name is a label and not proof of who acted. A person who clears cookies gets a new id and cannot release or close the threads their old id holds, and no other staff member can take a held thread over.
- Fifty failed logins from any addresses lock every sign in for a minute, so someone can keep staff out of the console by guessing on purpose.
- Counters use fixed windows, so a burst of up to twice a limit fits across a boundary.
- The sender number is trusted as Sent reports it. A sender who spoofs a customer's number on SMS can read the status of that customer's orders.
- Texts are stored in clear in the database, and staff read them whole apart from the number masking. There is no field encryption.
- There is no lockfile. Dependencies use ranges, except the Sent SDK, which is pinned.
- Console actions are recorded under a display name in the timeline. There is no separate audit log.

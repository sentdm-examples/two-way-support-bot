# Going live

## Setup order

Run the steps in this order. Each one needs the one before it.

1. **A Sent account and an API key.** Finish account setup in the Sent dashboard, then create a key under API keys.
2. **A number that receives texts.** Add an SMS long code or toll free number, or connect WhatsApp, under Channels. An alphanumeric sender ID cannot receive. `python -m support_bot.cli number list` shows what the account has.
3. **Settings.** Run `cp .env.example .env` and set `SENT_DM_API_KEY`. Set `ADMIN_PASSWORD` and `SESSION_SECRET` too if the app will bind anything but a loopback address. `ALLOWED_COUNTRY_CODES` is `+1` by default, so if customers write from other countries set it, for example `+1,+44`. The bot does not reply to a number outside the list.
4. **The template.** Run `python -m support_bot.cli templates`. It reads every file in `templates/`, creates `support_follow_up` if the account has none by that name, submits it for review and prints its status. `--check` only validates it in Sent's sandbox mode and creates nothing. Texts that use a template that is still `PENDING` are blocked, so wait for `APPROVED`.
5. **Orders.** Copy `orders.example.json`, fill in your orders and run `python -m support_bot.cli orders import orders.json`. Required columns are `number`, `phone`, `status` and `items`. `eta`, `customer_name` and `total` are optional. The import is all or nothing, a re-import updates existing order numbers, and a customer sees an order only when texting from its `phone`. `orders list` shows what is loaded. Keep real order files out of git: `orders.json` and `orders.csv` are in `.gitignore`. Run the import against the same database the app uses, so set `DATABASE_URL` or `DATABASE_PATH` the same way. Details are in [features](features.md#orders).
6. **The webhook.** Run `python -m support_bot.cli webhook register https://your-address.example.com`. The address must be https, except a loopback address. The command registers `/webhooks/sent` for message events and saves the signing secret to `.env` as `WEBHOOK_SECRET`. Sent shows that secret only when it creates the webhook, so keep the file. A second run finds the webhook and prints `Already registered`. Restart the app to load the secret. `python -m support_bot.cli webhook test` asks Sent to deliver a test event.
   If the account has several sender profiles that share a WhatsApp number, or the profiles own the number, add `--inheritable` to the command. Without it Sent does not deliver the replies that it routes to a profile.
7. **Doctor.** Run `python -m support_bot.cli doctor`. It checks the key, the account, the template, the webhook and its secret, the number, the database and the settings, and sends nothing. Each failure comes with a fix.
8. **Run.** `python -m support_bot` serves on port 8080. Sign in, open Readiness and check that every item is OK or a warning you accept.
9. **A real text.** Text the number from a phone you own. The thread appears under Threads. Ask for a person, take the thread and reply.

## Templates and WhatsApp

`templates/follow_up.json` defines `support_follow_up`: category `UTILITY`, language `en_US`, one text with two variables, `customer_name` and `business_name`. The app fills the first name the customer's profile gave, or `there`, and `BUSINESS_NAME`. The text reads "Hi Maria, this is Harbor Coffee Roasters. We are following up on your message. Reply here and a person will answer." Change the file and `FOLLOW_UP_TEMPLATE` together if you rename it.

- WhatsApp allows free text only within 24 hours of the customer's last message. The app measures that from the customer's last inbound text and refuses a staff reply after it, with the reason, before it asks Sent.
- Outside the window only an approved template can go. The console shows a Send follow up template button then. The customer's reply opens a new window.
- SMS has no window. Quiet hours and opt outs apply on SMS.
- Sent accepts a send first and decides afterward, so a refusal can arrive later as a status of `failed`, `blocked` or `filtered` with a reason code. The app stores it, writes a `delivery_failed` event and shows the reason on the message.
- The channel of a contact is the channel of its newest text, and a send is pinned to it. A contact who writes on SMS and on WhatsApp is one thread.

## Running on your computer

`python -m support_bot` binds `127.0.0.1`. Sent cannot reach it, so there are two ways to try it. Run `python scripts/demo.py`, which needs no account. Or start the app with a `WEBHOOK_SECRET` of your own choosing in the form `whsec_` plus base64, and post a signed text to it:

```bash
python -m support_bot.cli simulate --from +14155550142 --text "what are your hours"
python -m support_bot.cli simulate --from +14155550142 --channel whatsapp --text "talk to a person"
```

`simulate` signs the event with `WEBHOOK_SECRET` and posts it to `APP_URL`, which is `http://127.0.0.1:8080` by default. With a real API key the bot's reply is sent to that number through Sent, so use `SENT_SANDBOX=true` or a number you own.

## Deploying

### Docker

```bash
docker build -t two-way-support-bot .
docker run --env-file .env -e HOST=0.0.0.0 -p 8080:8080 -v support-data:/app/data two-way-support-bot
```

The image sets `HOST=0.0.0.0` and the database path `/app/data/support.db`. Keep `HOST=127.0.0.1` out of the env file, because it would bind the container to loopback. A non loopback host needs `ADMIN_PASSWORD` and `SESSION_SECRET`. The volume holds the SQLite file, and the entrypoint fixes its ownership and runs the app as an unprivileged user. The health check requests `/healthz`. Run one instance with SQLite. Set `DATABASE_URL` to Postgres to run more.

### Render

`render.yaml` describes a Docker web service with a 1 GB disk at `/app/data`, the health check on `/healthz`, `HOST=0.0.0.0` and `TRUST_PROXY=1`. Render asks for `SENT_DM_API_KEY`, `WEBHOOK_SECRET`, `ADMIN_PASSWORD` and `SESSION_SECRET`, which the blueprint marks `sync: false`. The blueprint names the `starter` plan, and a disk ties the service to one instance.

1. Deploy with the button. Enter any text for `WEBHOOK_SECRET` for now.
2. Note the service address, then set `PUBLIC_BASE_URL` to it.
3. On your computer, with the API key in `.env`, run `templates` and `webhook register https://YOUR-SERVICE.onrender.com`.
4. Copy `WEBHOOK_SECRET` from `.env` into the service settings. Render restarts the service.
5. Sign in and check Readiness.

## Vercel

The app runs as one function. It is webhook driven, so it needs no WebSocket and no process that stays up.

1. Create a Postgres database. The deploy button adds a Neon database through the Vercel integration, which sets `POSTGRES_URL`. The app reads `DATABASE_URL` first and `POSTGRES_URL` next. The app creates its tables on first connect, and it refuses SQLite on Vercel.
2. Set `SENT_DM_API_KEY`, `ADMIN_PASSWORD` (10 characters or more), `SESSION_SECRET` (16 or more random characters) and a placeholder `WEBHOOK_SECRET`. Add `BUSINESS_NAME`, `BUSINESS_TIMEZONE` and the rest as needed.
3. Deploy. Use the production domain and not the link of a single deployment, because a deployment link can sit behind Vercel's sign in protection, which Sent cannot pass.
4. On your computer, with the API key in `.env`, run `python -m support_bot.cli templates` and `python -m support_bot.cli webhook register https://YOUR-DOMAIN`.
5. Copy the `WEBHOOK_SECRET` that the command saved to `.env` into the Vercel project and redeploy.
6. Sign in, open Readiness and check it.

The entry (`app.py`, `support_bot/vercel.py`) sets `TRUST_PROXY=1` and `PUBLIC_BASE_URL` from `VERCEL_PROJECT_PRODUCTION_URL` unless you set them. `vercel.json` sets `maxDuration` to `max` and includes the console, the knowledge file and the templates in the function.

After each webhook or console request, the app sends any held texts that are due. When there is no traffic, the daily cron in `vercel.json` calls `GET /api/cron/flush` during the 13:00 UTC hour (`0 13 * * *`). Set `CRON_SECRET` in the Vercel project so Vercel can send it as a bearer token. Hobby supports one run per day and rejects more frequent schedules at deploy time. On Pro, change the schedule to `*/5 * * * *` to check every five minutes.

## Troubleshooting

- The webhook answers 503 `The service is not configured`: `WEBHOOK_SECRET` is not set where the app runs. The log names it.
- The webhook answers 401 `invalid_signature`: the secret does not match the registered webhook, it was not loaded because the app was not restarted, or it was copied in part. Sent shows the secret once, so a lost one means deleting the webhook in the dashboard and registering it again.
- The webhook answers 401 `timestamp_out_of_range`: the clock of the host is more than 5 minutes off.
- The webhook answers 400 `missing_headers`: the request did not come from Sent, or a proxy removed the `webhook-*` headers.
- Texts arrive, there is no reply, and the timeline says country blocked: the sender's calling code is not in `ALLOWED_COUNTRY_CODES`, which is `+1` by default. Set it, for example `+1,+44`, and restart.
- Texts arrive but nothing is sent back: check `SENT_DM_API_KEY`, that `SENT_SANDBOX` is not `true`, that the number is in `ALLOWED_COUNTRY_CODES`, that quiet hours are not holding the reply, and that the contact is not opted out. The thread timeline names the reason.
- A reply shows `failed` or `blocked`: read the reason on the message. An opt out and a closed WhatsApp window are the usual ones.
- A staff reply is refused with `window_closed`: send the follow up template, or wait for the customer.
- A WhatsApp reply arrives nowhere, or the bot's reply fails with `WHATSAPP_TEMPLATE_REQUIRED` even though the customer just replied: the conversation belongs to a Sender Profile. Register the webhook with `--inheritable` (`python -m support_bot.cli webhook register https://your-address.example.com --inheritable`), so the profile's events reach the app. The app then sends every reply as that profile. `doctor` warns when the account has several profiles and the webhook is not inheritable. See [Sender profiles](features.md#sender-profiles).
- `doctor` says the template is `PENDING` or `missing`: run `templates`, then wait for the review.
- The app stops at start with a list of problems: each line names a variable or a line of the knowledge file. Fix it and start again.
- The container does not answer: `HOST` is `127.0.0.1` in the env file.
- The console answers 403 `loopback_only`: there is no `ADMIN_PASSWORD`, so only localhost may open it.
- Sign in answers 429: five failed tries from one address, or 50 across all addresses. Wait a few minutes.
- A thread stays with someone who left: only its holder can hand it back or close it, see [security](security.md#known-limits). Ask that person, or edit the row in the database.
- Held texts do not go out on Vercel: see the cron note above.
- A Vercel deploy fails with ``The top-level properties `functions`, `framework` cannot be used with `services` ``: this happened when `vercel.json` had a `framework` property next to `render.yaml`. Removing `framework` fixed it. The `vercel.json` in this repository does not have it.

## What has been verified

Add a line here for each real run, with its date.

Dated 2026-12-15, the test suite:

- The suite passed: 1103 tests on SQLite. It runs the app against the stand in for Sent in `scripts/mock_sent.py`, which speaks the REST calls and signed webhooks this app uses. It does not prove how Sent itself behaves.

Dated 2026-12-14, a real SMS run on the maintainer's Sent account:

- Setup: a US 10DLC SMS number, a handset outside the US, the app on a laptop behind an ngrok tunnel registered as the webhook, and SQLite.
- Inbound texts reached the app and were signed and accepted.
- The bot's replies were sent and showed `delivered` through the status webhooks.
- An order lookup answered for the number that owned the order and refused another number.
- A refund over the limit handed the thread off to a person.
- A staff member took a thread in the console, replied, and the reply was delivered to the handset. The thread was then closed.
- HELP got the bot's help text.
- STOP and START were recorded as an opt out and an opt in. The app sent nothing for them, and Sent itself replied to START with its own re-subscribed message.
- The first run showed the country block, because the handset's country was not in `ALLOWED_COUNTRY_CODES`, until the variable was set.

Dated 2026-12-14, a Vercel deployment:

- The app was deployed to Vercel from this repository, with a Python 3.12 build and Neon Postgres.
- The console readiness page showed every check as OK: API key, webhook secret, webhook registered at the Vercel address, template, SMS number, Postgres, knowledge file, admin password and session secret, and public address.
- A test event from Sent to the webhook was delivered and answered 200, and sign in worked.
- The template `support_follow_up` was pending review during the first run and approved later the same day.

Dated 2026-12-15, a real WhatsApp run through the Vercel deployment (Neon Postgres) on the same account:

- The approved template `support_follow_up` was sent to the handset and delivered. The handset's replies reached the app.
- The bot answered `what are your hours` and an order lookup for the owning number, and a refund over the limit handed the thread off to a person. A staff member replied from the console. Every outbound text showed `delivered`.
- Found on this run: the account has several Sender Profiles that share one WhatsApp number, and Sent routed the customer's reply to another profile. The webhook had to be inheritable, and replies had to go out as that profile. The first bot reply failed with `WHATSAPP_TEMPLATE_REQUIRED` before the app stored the profile and sent as it. After the change the replies were delivered. See [Sender profiles](features.md#sender-profiles).

Dated 2026-12-15, Docker:

- The image built from this repository and ran healthy with a volume. It accepted a signed inbound text, and the thread survived a restart. Which user the process runs as was not checked.

Dated 2026-12-15, Render:

- The maintainer deployed the Render button and reported that it works. The author did not observe that deployment.

Not verified in a real run:

- Quiet hours on a real line. They were off in every real run.
- Sent's STOP and START contact events in a real run. The app matches the exact `contact.opt_out` and `contact.opt_in` names and reads `payload.opt_out`.
- An SMS through the Vercel deployment. The SMS run was on a laptop behind a tunnel.
- The Postgres upgrade of an existing database to the new column. Only a compile test covers it.

## Known gaps

- Inbound text and delivery status events matched the code in the real SMS and WhatsApp runs. The fields of other events, such as opt events, follow Sent's event reference and the stand in and have not been compared with live deliveries.
- Texts with media and no words are ignored. Only text is handled.
- Orders come from a file you import. The app does not read a live order system, see [features](features.md#adapting-it).
- Only the exact `contact.opt_out` and `contact.opt_in` events change opt out state, and a boolean `payload.opt_out` wins over the event name. A name that the pattern misses is ignored, and the opt out words in the customer's text still work.
- Sent sends its own compliance replies, for example to START. The app does not create them, so they are not in the thread, and their status events are dropped as `unknown_message`.
- One knowledge file serves one language.
- Staff share one password. There are no staff accounts and no way to take over a held thread.
- On Vercel Hobby, the scheduled flush runs once a day. A held text that becomes due after that run waits for the next webhook, console request, or daily flush.
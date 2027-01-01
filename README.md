<p align="center">
  <img src="docs/banner.svg" alt="Two way support bot: a keyword bot answers texts and hands the thread to a person" width="100%">
</p>

# Two way support bot

A two way SMS and WhatsApp support bot with human handoff, in Python and FastAPI, built on the [Sent](https://sent.dm) API. A keyword bot answers from one file: opening hours, shipping, returns, subscriptions, grind sizes and order status by order number. When the customer asks for a person, the topic needs one, a refund is above a limit, the customer asks to cancel an order or the bot misses twice in a row, the thread goes to a waiting list, the bot goes quiet on it and a staff member takes over in a web console. There is no language model, so every reply is a line you can read. The sample shop is fictional (Harbor Coffee Roasters) and you can run the whole thing offline with `python scripts/demo.py`, no account and no key.

**Use it as a starting point if you need:**

- a text support line for a small shop, where a person answers what the bot cannot
- a webhook receiver that checks the signature and the replay window, claims each event id once and sends one reply per inbound message
- the WhatsApp 24 hour window, STOP and quiet hours handled in code, with the refusal reason shown to the staff member

**It is not:** a full helpdesk (no tickets, no per-person accounts, one shared console password), a model-driven bot (the replies come from one file) or a Node project (for Express see [webhook-receivers](https://github.com/sentdm-examples/webhook-receivers)).

<p>
  <a href="https://github.com/sentdm-examples/two-way-support-bot/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/sentdm-examples/two-way-support-bot/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python 3.12 or later" src="https://img.shields.io/badge/python-%E2%89%A53.12-3776ab?logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white">
  <img alt="Sent SDK 0.58.0" src="https://img.shields.io/badge/sentdm-0.58.0-266df0.svg">
  <img alt="License MIT" src="https://img.shields.io/badge/license-MIT-green.svg">
</p>

Key Sent integration files:

- [`support_bot/webhooks.py`](support_bot/webhooks.py) receives `POST /webhooks/sent`, verifies it, claims the event id once and routes the event.
- [`support_bot/verify.py`](support_bot/verify.py) checks the webhook signature and the replay window, and signs events for the stand in and the tests.
- [`support_bot/sentclient.py`](support_bot/sentclient.py) is the only file that imports the Sent SDK. It sends text and template messages and reads templates, webhooks and channels.
- [`support_bot/bot.py`](support_bot/bot.py) reads one text and returns a decision: reply, miss, handoff, opt out, opt in or help.
- [`support_bot/windows.py`](support_bot/windows.py) holds the channel rules as pure functions: the WhatsApp 24 hour window, quiet hours and opt outs.
- [`support_bot/outbound.py`](support_bot/outbound.py) sends every text after the rules and limits, with idempotency keys, and applies delivery statuses.
- [`support_bot/threads.py`](support_bot/threads.py) holds the thread state machine, the timeline and the once only recording of inbound texts.
- [`support_bot/cli.py`](support_bot/cli.py) holds the setup commands: templates, webhook, number, `doctor` and `simulate`.

**Contents:** [The problem](#the-problem) · [How a conversation goes](#how-a-conversation-goes) · [Rules enforced in code](#rules-enforced-in-code) · [Quick start](#quick-start) · [Deploy](#deploy) · [Screenshots](#screenshots) · [Configuration](#configuration) · [Project layout](#project-layout) · [API](#api) · [Testing](#testing) · [Limitations](#limitations) · [FAQ](#faq)

## The problem

A support line that answers texts needs fixed answers, a way to reach a person and the channel rules that carriers and WhatsApp impose.

| Problem | What this repo does |
| --- | --- |
| A bot that invents answers is a liability | Every bot reply is a line of `knowledge/harbor.yaml` or a fixed message. Nothing is generated |
| Customers ask for a person, or the bot cannot help | A request, a needs-a-person topic, a refund above `REFUND_HANDOFF_CENTS` or `HANDOFF_AFTER_MISSES` misses moves the thread to `waiting` and the bot stops |
| WhatsApp refuses free text 24 hours after the customer's last message | The send is refused in code with a reason, and the console offers the approved follow up template. See [the 24 hour window](docs/whatsapp-24-hour-window.md) |
| STOP and quiet hours | An opt out word blocks every send to that contact. SMS texts are held during `QUIET_HOURS` and sent when they end |
| Webhooks repeat and arrive late | Signature, a 5 minute replay window and an event id claim. One reply per inbound message id. A status never moves a message backwards |
| An order lookup can show someone else's order | An order shows only to the number the text came from. An unknown order and another person's order get the same answer |

## How a conversation goes

![Sequence of a conversation](docs/flow.svg)

1. The customer texts the number. Sent posts a signed `message.received` to `/webhooks/sent`. The app checks the signature and the timestamp, claims the event id and stores the text once.
2. The bot lowercases the text and checks it in a fixed order: STOP, START and HELP words, a request for a person, needs-a-person topics, refunds, then the scored intents.
3. The bot sends one reply for that inbound message id, under an idempotency key. An SMS reply during quiet hours is held until they end.
4. A rule hands the thread off: the customer asks for a person, the topic needs one, a refund is above the limit, the customer asks to cancel their own order (the bot cancels nothing), or the bot misses twice in a row. The thread becomes `waiting`, the customer gets the handoff notice and the bot stops for that thread.
5. A staff member signs in, opens the Waiting tab (oldest first) and takes the thread. It becomes `with_person` and is held by that member.
6. The staff member replies in free text. Before the send, the code checks the opt out, the WhatsApp window, quiet hours and the sending limit. A refusal names its reason, and a closed window offers the follow up template.
7. Sent posts delivery statuses. A message moves forward only: queued, sent, delivered, read, or failed. The timeline records every move and who made it.
8. The staff member hands the thread back to the bot or closes it with a note. A closed thread reopens to the bot when the customer writes again.

## Rules enforced in code

- The bot sends only text from the knowledge file and the fixed messages in it. The knowledge file is validated at startup, so a bad placeholder or a repeated keyword stops the app before it serves.
- A staff reply never goes out to a contact who opted out. Free text on WhatsApp needs an open 24 hour window, and SMS free text waits out quiet hours.
- A webhook needs a valid signature inside a 5 minute window. Its event id is claimed once, and a repeated inbound message id sends no second reply.
- Every send carries an idempotency key. A retry after an unclear failure reuses the key, and the checks run again before it goes out.
- Limits apply per contact and across the line: bot replies per hour and per day, staff sends per minute, inbound texts per contact per hour and message length.
- Phone numbers are masked in every response, the console needs a login, passwords are hashed with scrypt, and repeated failed logins lock out in the database.

[docs/features.md](docs/features.md) has the states, the matching rules and the limits. [docs/security.md](docs/security.md) has the reasoning and the known limits.

## Quick start

Needs Python 3.12 or newer.

```bash
git clone https://github.com/sentdm-examples/two-way-support-bot.git
cd two-way-support-bot
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python scripts/demo.py
```

The demo starts the real app against a stand in for Sent, seeds six fictional threads and prints a localhost address and a password. Nothing leaves the computer and no key is needed. Open the address, sign in and take a waiting thread.

For a real account, run these in order and add `SENT_DM_API_KEY` to `.env` after the first command:

```bash
cp .env.example .env
python -m support_bot.cli templates                      # creates and submits support_follow_up
python -m support_bot.cli orders import orders.json      # your orders, see orders.example.json
python -m support_bot.cli webhook register https://your-address.example.com   # saves WEBHOOK_SECRET
python -m support_bot.cli doctor                         # checks the account, sends nothing
python -m support_bot                                    # port 8080
```

The account needs a number that can receive texts. If it has several sender profiles that share a WhatsApp number, register the webhook with `--inheritable`, see [Troubleshooting](docs/going-live.md#troubleshooting). `ALLOWED_COUNTRY_CODES` is `+1` by default, so set it for customers in other countries. [docs/going-live.md](docs/going-live.md) has every step, including WhatsApp and the template review.

## Deploy

<p align="center">
  <a href="https://render.com/deploy?repo=https://github.com/sentdm-examples/two-way-support-bot"><img src="https://render.com/images/deploy-to-render-button.svg" alt="Deploy to Render"></a>
  <a href="https://vercel.com/new/clone?repository-url=https%3A%2F%2Fgithub.com%2Fsentdm-examples%2Ftwo-way-support-bot&env=SENT_DM_API_KEY%2CWEBHOOK_SECRET%2CADMIN_PASSWORD%2CSESSION_SECRET&envDescription=The%20Sent%20API%20key%2C%20the%20webhook%20signing%20secret%2C%20an%20admin%20password%20of%20at%20least%2010%20characters%20and%20a%20session%20secret%20of%20at%20least%2016&envLink=https%3A%2F%2Fgithub.com%2Fsentdm-examples%2Ftwo-way-support-bot%2Fblob%2Fmain%2Fdocs%2Fgoing-live.md%23vercel&project-name=two-way-support-bot&repository-name=two-way-support-bot&stores=%5B%7B%22type%22%3A%22integration%22%2C%22integrationSlug%22%3A%22neon%22%2C%22productSlug%22%3A%22neon%22%7D%5D"><img src="https://vercel.com/button" alt="Deploy with Vercel"></a>
</p>

| | Always on | Serverless |
| --- | --- | --- |
| Where | Docker, Render, local | Vercel |
| Entry | `python -m support_bot` | `app.py`, built on the first request |
| Database | SQLite on one instance, or Postgres | Postgres, because the disk does not last |
| Held texts | A timer flushes them every 30 seconds | A flush step after each request, and `/api/cron/flush` when `CRON_SECRET` is set |

```bash
docker build -t two-way-support-bot .
docker run --env-file .env -e HOST=0.0.0.0 -p 8080:8080 -v support-data:/app/data two-way-support-bot
```

The webhook signing secret exists only after the webhook is registered, and registering needs the public address. On Vercel, deploy first, register the webhook against the new address, then set `WEBHOOK_SECRET` and redeploy. The steps for Docker, Render and Vercel are in [docs/going-live.md](docs/going-live.md#deploying).

## Screenshots

These come from `python scripts/demo.py`. The shop, the customers, the numbers and the Sent side are simulated.

<p align="center">
  <img src="docs/demo.gif" alt="A walk through the console of the demo: the waiting board, a thread held by a person and a WhatsApp thread with a closed window" width="800">
</p>

<table>
  <tr>
    <td width="33%"><img src="docs/screenshots/board-waiting.png" alt="The Threads board with one waiting thread, counts and the oldest wait"></td>
    <td width="33%"><img src="docs/screenshots/thread-with-person.png" alt="A thread held by a staff member, with the timeline of why it moved"></td>
    <td width="33%"><img src="docs/screenshots/thread-window-closed.png" alt="A WhatsApp thread whose 24 hour window is closed, with the follow up template button"></td>
  </tr>
  <tr>
    <td>Waiting threads, oldest first.</td>
    <td>A person holds the thread. The timeline says why it moved.</td>
    <td>The window is closed, so free text is refused and the template is offered.</td>
  </tr>
</table>

## Configuration

Every setting is an environment variable. [.env.example](.env.example) lists all of them with defaults, and [docs/features.md](docs/features.md#configuration-reference) explains each one. These are the ones a first run needs.

| Variable | Meaning |
| --- | --- |
| `SENT_DM_API_KEY` | The Sent API key. Without it threads are stored and nothing is sent. |
| `SENT_ACCOUNT_ID` | Optional. The organization's own Sent account id, used to tell it from a sender profile. Empty reads it from Sent. |
| `WEBHOOK_SECRET` | The signing secret of the registered webhook. Without it every inbound webhook is refused. |
| `ADMIN_PASSWORD` | Locks the console. At least 10 characters unless `HOST` is a loopback address. |
| `SESSION_SECRET` | Signs console sessions. At least 16 characters, required unless `HOST` is a loopback address. |
| `BUSINESS_NAME` | The shop name in replies and in the console. `Harbor Coffee Roasters` by default. |
| `BUSINESS_TIMEZONE` | The fallback zone for quiet hours and the zone for the daily bot reply count. `America/New_York` by default. |
| `QUIET_HOURS` | `21:00-08:00` by default, or `off`. SMS texts wait until it ends. |
| `ALLOWED_COUNTRY_CODES` | Calling codes the bot replies to. `+1` by default, so set it for other countries, for example `+1,+44`. |
| `FOLLOW_UP_TEMPLATE` | The approved template that reopens a closed WhatsApp window. `support_follow_up` by default. |
| `DATABASE_URL` | A Postgres address. Empty uses SQLite at `DATABASE_PATH`. Required on Vercel. |
| `PUBLIC_BASE_URL` | The https address that reaches this app, so readiness can compare it with the webhook. |
| `TRUST_PROXY` | The number of proxies in front of the app. `1` on Render and Vercel, empty on a laptop. |

## Project layout

```text
two-way-support-bot/
├── .github/               CI, CodeQL and dependency review
├── docs/                  Features, security, going live, FAQ, layout, images
├── knowledge/
│   └── harbor.yaml        Every answer, keyword and handoff topic of the bot
├── scripts/
│   ├── demo.py            The offline demo with six seeded threads
│   ├── mock_sent.py       The stand in for Sent: REST and signed webhooks
│   └── lint_prose.py      The prose check that CI runs
├── support_bot/
│   ├── static/            The console: plain HTML, CSS and ES modules
│   ├── bot.py             Keyword matching, refunds and order lookups
│   ├── cli.py             templates, orders, webhook, number, doctor, simulate
│   ├── handoff.py         What happens to one inbound text
│   ├── orderimport.py     Loads orders from a JSON or CSV file, all or nothing
│   ├── outbound.py        The send pipeline, limits and statuses
│   ├── sentclient.py      The only importer of the Sent SDK
│   ├── threads.py         States, timeline and inbound recording
│   ├── verify.py          Webhook signature and replay window
│   ├── webhooks.py        The webhook route
│   └── windows.py         WhatsApp window, quiet hours, opt outs
├── templates/
│   └── follow_up.json     The support_follow_up template definition
├── tests/                 The test suite and the HTTP stand in it uses
├── app.py                 Entry that Vercel loads
├── orders.example.json    The shape of an orders file
├── Dockerfile             Image for Docker and Render
├── render.yaml            Render blueprint
└── vercel.json            Function settings for Vercel
```

The full tree and the full route table are in [docs/project-layout.md](docs/project-layout.md).

## API

| Route | Purpose |
| --- | --- |
| `POST /webhooks/sent` | Signed Sent events: inbound texts, delivery statuses and opt changes. |
| `GET /healthz` | Liveness and a database ping. |
| `GET /`, `GET /login` | The console and its sign in page. |
| `POST /api/login`, `POST /api/logout` | Start and end a console session. |
| `GET /api/summary` | Counts by state, longest wait, bot replies today, failed and held texts. |
| `GET /api/threads`, `GET /api/threads/{id}` | The board by state, and one thread with messages and timeline. |
| `POST /api/threads/{id}/take`, `/release`, `/close` | Take a thread, hand it back to the bot, close it with a note. |
| `POST /api/threads/{id}/reply` | A staff reply in free text, after the channel rules. |
| `POST /api/threads/{id}/follow-up` | Send the follow up template. |
| `GET /api/readiness`, `GET /api/orders` | Setup checks, and the orders with masked numbers. |
| `POST /api/flush`, `GET /api/cron/flush` | Send held texts now, by a session or by a bearer `CRON_SECRET`. |

Routes under `/api` need a console session, except login, logout, `/api/session` and the cron route. The webhook route needs a valid signature. The rest is in [docs/project-layout.md](docs/project-layout.md#api-routes).

## Testing

```bash
pytest -q
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/support_test pytest -q
```

`pytest -q` reports 1140 passed on SQLite and needs no Sent key. With `TEST_DATABASE_URL` set to a throwaway Postgres database the same suite runs there, and CI runs both. The Sent side is a local stand in (`scripts/mock_sent.py`), so the suite shows that this code follows the documented contract and does not show how Sent itself behaves. `ruff`, `mypy`, the prose check and `pip-audit` run in CI too, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Limitations

- Orders come from a file you import. The app does not read a live order system.
- The bot matches whole words and phrases from one file. It does not parse spelling mistakes or other languages.
- Staff share one password and pick a display name, so the name is a label and not a proven identity.
- On Vercel there is no timer. A held text goes out at the next request, or when a cron job calls `/api/cron/flush`.
- Messages are never deleted. `RETENTION_DAYS` removes only the timeline events of closed threads.

## FAQ

**Why a keyword bot and not a model?**

A model can answer with something the shop never said, and each reply costs money. A keyword file gives the same answer to the same text, costs nothing per message and can be read in full. The cost is that it misses anything it has no word for, which is what the handoff is for.

**How does handoff work, and when does the bot stop?**

A request for a person, a needs-a-person topic, a refund above the limit, or `HANDOFF_AFTER_MISSES` misses in a row moves the thread to `waiting`. From then the bot sends nothing to that thread, whatever the customer writes, until a person hands it back or closes it. STOP, START and HELP still work in every state.

**Why can staff not send free text on WhatsApp after 24 hours?**

WhatsApp allows free text only within 24 hours of the customer's last message. The app measures that window from the customer's last inbound text and refuses the send itself, with the reason, before Sent has to. The approved follow up template can go outside the window, and the customer's reply opens it again. See [the 24 hour window](docs/whatsapp-24-hour-window.md).

**What happens on STOP?**

STOP, CANCEL, UNSUBSCRIBE, QUIT and END are Sent default opt-out keywords. The app also marks the contact opted out locally for STOPALL, REVOKE, OPTOUT and forms such as `STOP ALL` and `OPT OUT`. The app does not update the contact flag in Sent for these local forms. The app sends nothing back, the console shows the thread as opted out, and normal replies are refused until an exact START, UNSTOP or SUBSCRIBE, or a Sent opt-in event. YES does not clear an opt-out. HELP still gets the help text.

**Why does the order lookup need the same phone number?**

An order number is not a secret. The bot shows an order only when its phone number equals the number the text came from, and it gives the same answer for an unknown order and for someone else's.

**What does Vercel need?**

Postgres, because the disk does not last between requests, and `TRUST_PROXY` set to 1, which the entry does by default. The webhook secret needs a deployed address first, see [docs/going-live.md](docs/going-live.md#vercel). Without a cron job, held texts wait for the next request.

**How do I let customers text my shop and have a person take over when the bot cannot answer?**

The keyword bot answers first. If the customer asks for a person, the topic needs one, a refund is above `REFUND_HANDOFF_CENTS`, or the bot misses `HANDOFF_AFTER_MISSES` times in a row, the thread moves to `waiting` and the bot stops. A staff member takes it in the console and replies in free text. See [How a conversation goes](#how-a-conversation-goes).

**How do I verify a Sent webhook signature and ignore duplicate events in FastAPI?**

`support_bot/verify.py` checks the signature headers and a 5 minute replay window, and `support_bot/webhooks.py` claims the event id once, so a repeated delivery does nothing. A repeated inbound message id sends no second reply. The Sent side of the contract is in the [Sent webhook docs](https://docs.sent.dm/start/webhooks).

**Why does WhatsApp reject my free text reply after a day?**

Free text is allowed only within 24 hours of the customer's last message. This app refuses the send itself with the reason and offers an approved template. See [the 24 hour window](docs/whatsapp-24-hour-window.md).

**Is there a Node or Express version?**

Not of the support bot. For Express, FastAPI and Gin webhook receivers on the Sent API see [sentdm-examples/webhook-receivers](https://github.com/sentdm-examples/webhook-receivers).

**Can I use it without an account?**

Yes for a look: `python scripts/demo.py` runs the app against a local stand in for Sent with six fictional threads. For real texts you need a Sent account, a number that can receive texts and a registered webhook.

**Is it a helpdesk?**

No. There are no tickets and no per-person accounts, and the staff share one password. See [Limitations](#limitations).

More: [all FAQ answers](docs/faq.md), [project layout](docs/project-layout.md), [features](docs/features.md), [security](docs/security.md), [going live](docs/going-live.md), [contributing](CONTRIBUTING.md).

## License

MIT, see [LICENSE](LICENSE). Copyright Sent.

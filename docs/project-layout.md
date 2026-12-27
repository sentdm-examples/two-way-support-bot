# Project layout

```text
two-way-support-bot/
├── .github/
│   ├── codeql/
│   │   └── codeql-config.yml        Leaves tests out of the CodeQL scan
│   ├── workflows/
│   │   ├── ci.yml                   Lint, types, prose check, tests on SQLite and Postgres, pip-audit
│   │   ├── codeql.yml               CodeQL scan on push, on pull requests and weekly
│   │   └── dependency-review.yml    Fails a pull request that adds a package with a high severity advisory
│   └── dependabot.yml               Weekly updates for pip and GitHub Actions
├── docs/
│   ├── screenshots/                 Console images made from the demo
│   │   ├── board-waiting.png        Console image from the demo
│   │   ├── board-with-person.png    Console image from the demo
│   │   ├── orders.png               Console image from the demo
│   │   ├── readiness.png            Console image from the demo
│   │   ├── sign-in.png              Console image from the demo
│   │   ├── thread-waiting.png       Console image from the demo
│   │   ├── thread-window-closed.png Console image from the demo
│   │   └── thread-with-person.png   Console image from the demo
│   ├── banner.svg                   Header image of the README
│   ├── demo.gif                     A walk through the demo console
│   ├── faq.md                       The longer FAQ
│   ├── features.md                  States, matching rules, limits, every setting
│   ├── flow.svg                     Sequence of one conversation
│   ├── going-live.md                Setup order, deploy steps, troubleshooting
│   ├── project-layout.md            This file
│   ├── security.md                  Threat model, rules and known limits
│   └── social-preview.svg           The repository card image
├── knowledge/
│   └── harbor.yaml                  Answers, keywords and handoff topics of the bot
├── scripts/
│   ├── __init__.py                  Lets the tests import the scripts
│   ├── demo.py                      Runs the app and the stand in with six seeded threads
│   ├── lint_prose.py                The prose check that CI runs
│   ├── mock_sent.py                 The stand in for Sent: REST calls and signed webhooks
│   └── seed_demo.py                 Makes the six demo threads through the real paths
├── support_bot/
│   ├── static/                      The console
│   │   ├── css/app.css              Styles
│   │   ├── fonts/                   Inter, with its license
│   │   ├── js/                      ES modules: board, thread, readiness, orders, login, helpers
│   │   ├── index.html               The console page
│   │   └── login.html               The sign in page
│   ├── __init__.py                  The package
│   ├── __main__.py                  `python -m support_bot`
│   ├── api.py                       Console routes
│   ├── auth.py                      scrypt login, sessions, lockout, origin check, staff ids
│   ├── bot.py                       Keyword decisions, refund amounts, order lookups
│   ├── cli.py                       templates, orders, webhook, number, doctor, simulate
│   ├── config.py                    Settings read from the environment
│   ├── db.py                        Engine, schema creation, event claims
│   ├── errors.py                    API errors and the wording of every refusal
│   ├── flusher.py                   Sends held texts from a timer or after a request
│   ├── handoff.py                   What happens to one inbound text
│   ├── knowledge.py                 Loads and validates the knowledge file
│   ├── main.py                      The FastAPI app and the server entry
│   ├── messenger_types.py           The messenger interface and its error type
│   ├── middleware.py                Security headers, body size cap, origin check
│   ├── models.py                    Tables
│   ├── orderimport.py               Loads orders from a JSON or CSV file, all or nothing
│   ├── outbound.py                  The send pipeline, limits, retries, statuses
│   ├── phone.py                     E.164 and masking
│   ├── ratelimit.py                 Counters and limiters kept in the database
│   ├── readiness.py                 The setup checks
│   ├── retention.py                 Removes rows that have no further use
│   ├── schemas.py                   Request bodies and masked responses
│   ├── sentclient.py                The only importer of the Sent SDK
│   ├── state.py                     The services of one running app
│   ├── threads.py                   States, timeline, inbound recording, views
│   ├── vercel.py                    The lazy app for Vercel
│   ├── verify.py                    Webhook signature, replay window, event builders
│   ├── webhooks.py                  `POST /webhooks/sent`
│   └── windows.py                   WhatsApp window, quiet hours, opt outs
├── templates/
│   └── follow_up.json               The support_follow_up template definition
├── tests/                           The test suite and its shared fixtures
│   ├── __init__.py                  Marks the folder as a package
│   ├── apphelp.py                   Builds an app and a signed client for the tests
│   ├── conftest.py                  Fixtures, SQLite or Postgres by TEST_DATABASE_URL
│   ├── standin.py                   A small HTTP server that plays a remote API
│   ├── test_api.py                  Console routes
│   ├── test_auth.py                 Login, sessions, lockout, origin check
│   ├── test_bot.py                  Matching, refunds, order lookups, opt out words
│   ├── test_cli.py                  The setup commands
│   ├── test_config.py               Settings and their errors
│   ├── test_console_labels.py       Wording of the console labels
│   ├── test_demo.py                 The demo and its seeded threads
│   ├── test_e2e.py                  Whole conversations through the webhook
│   ├── test_handoff.py              Inbound processing and handoff rules
│   ├── test_mock_sent.py            The stand in for Sent
│   ├── test_models_db.py            Tables, counters and event claims
│   ├── test_orders_import.py        The orders import command
│   ├── test_outbound.py             Sends, limits, retries and statuses
│   ├── test_phone.py                E.164 and masking
│   ├── test_readiness.py            The setup checks
│   ├── test_refund_orders.py        Refunds that name more than one order
│   ├── test_retention.py            Removal of old rows
│   ├── test_security.py             Headers, size cap, masking, logs
│   ├── test_sentclient.py           The Sent SDK wrapper and its error mapping
│   ├── test_static.py               The console files
│   ├── test_threads.py              States, timeline and inbound recording
│   ├── test_vercel.py               The Vercel entry
│   ├── test_verify.py               Webhook signatures
│   ├── test_webhooks.py             The webhook route
│   └── test_windows.py              WhatsApp window, quiet hours, opt outs
├── .dockerignore                    Keeps secrets and tests out of the image
├── .env.example                     Every setting with its default
├── .gitignore                       Ignored files, including real order files
├── .vercelignore                    Files Vercel does not upload
├── app.py                           Entry that Vercel and `uvicorn app:app` load
├── CONTRIBUTING.md                  Setup and checks for changes
├── docker-entrypoint.sh             Fixes volume ownership, runs as an unprivileged user
├── Dockerfile                       Image for Docker and Render
├── LICENSE                          MIT
├── orders.example.json              The shape of an orders file for `orders import`
├── pyproject.toml                   Dependencies and tool settings
├── README.md                        The overview
├── render.yaml                      Render blueprint
├── SECURITY.md                      How to report a problem
└── vercel.json                      Function settings for Vercel
```

## API routes

| Route | Purpose |
| --- | --- |
| `POST /webhooks/sent` | Signed Sent events. `message.received` stores a text and runs the bot. Other `message.*` events update a delivery status. Opt in and opt out events change the opt flag. Anything else is ignored. |
| `GET /healthz` | `{"ok": true}` after a database ping, or 503. |
| `GET /`, `GET /login` | The console and its sign in page. |
| `GET /static/...` | The console's files. |
| `GET /api/session` | Whether a password is needed, whether the browser is signed in, the business name and the limits the page needs. |
| `POST /api/login`, `POST /api/logout` | Start a session with a password and a display name, or end it. A failed login answers 401 or 429 with `Retry-After`. |
| `GET /api/summary` | Counts by state, the longest wait, bot replies today, failed sends in 24 hours and held texts. |
| `GET /api/threads` | The board. `state` is `bot`, `waiting`, `with_person`, `closed` or `all`, with `limit` up to 200 and `offset`. The Waiting list is oldest first. |
| `GET /api/threads/{id}` | One thread: the newest messages (100 by default, 500 at most) and events, the send check, the WhatsApp window and whether the signed in member may reply. `before` pages back. |
| `POST /api/threads/{id}/take` | Take a thread from `bot` or `waiting`. 409 when it is not in a state that allows it. |
| `POST /api/threads/{id}/release` | Hand the thread back to the bot. |
| `POST /api/threads/{id}/close` | Close the thread with an optional note. |
| `POST /api/threads/{id}/reply` | A staff reply: `text` and an optional `client_key`. Answers `sent`, `held` or `duplicate`, or a refusal with its reason and fix. |
| `POST /api/threads/{id}/follow-up` | Send the follow up template, with an optional `client_key`. |
| `POST /api/flush` | Send held texts that are due and retry unconfirmed ones. |
| `GET /api/cron/flush` | The same, for a caller with `Authorization: Bearer <CRON_SECRET>`. 404 when `CRON_SECRET` is empty. |
| `GET /api/readiness` | The setup checks. Cached for 30 seconds, and `refresh=true` runs them again. |
| `GET /api/orders` | The orders in the table, with masked numbers. |

Every route under `/api` needs a console session, except `/api/session`, `/api/login`, `/api/logout` and `/api/cron/flush`. Writes also need a matching `Origin`. The webhook needs a valid signature. No route sends a text to an arbitrary number: a send always names a thread.

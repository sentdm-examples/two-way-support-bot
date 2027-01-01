# Features

## Thread states

Each customer has one thread. It is in one of four states, and `support_bot/threads.py` refuses every move that is not in the table below.

| State | Meaning | Who answers the customer |
| --- | --- | --- |
| `bot` | The bot holds the thread. A new customer starts here | The bot |
| `waiting` | A rule handed the thread off and nobody has taken it | Nobody. The bot is quiet |
| `with_person` | A staff member took it and holds it | That staff member |
| `closed` | A staff member closed it with an optional note | Nobody until the customer writes again |

| Move | Made by | When |
| --- | --- | --- |
| `bot` to `waiting` | The bot, or the customer | A handoff rule fired, see below |
| `bot` or `waiting` to `with_person` | Staff | The Take button. Two people cannot both take it, the second gets a 409 |
| `waiting` or `with_person` to `bot` | Staff | Hand back to bot. A thread a person holds is released only by that person |
| `bot`, `waiting` or `with_person` to `closed` | Staff | Close with a note of up to 500 characters. A held thread is closed only by its holder |
| `closed` to `bot` | The customer | Any text after the thread was closed. Misses are reset |

A move is one conditional database update, so two racing requests cannot both win. Handing back or reopening resets the miss count and clears the handoff reason.

## Handoff triggers

| Reason code | Console label | Trigger |
| --- | --- | --- |
| `customer_asked` | The customer asked for a person | A word or phrase of `person_request` in the knowledge file, such as `agent`, `human` or `talk to a person` |
| `needs_person` | The topic needs a person | A word or phrase of a `needs_person` topic: complaint, damaged item, allergy, billing dispute |
| `cancel_request` | A request to cancel an order | A cancel phrase or keyword, or the word `cancel` with an order number, naming an order the sender owns, such as `cancel my order` or `cancel HC-1001`. The bot cancels nothing. Without an order number it asks for one, and for another customer's order it gives the same neutral reply as for an unknown order |
| `refund_over_limit` | A refund above the limit | A refund request whose amount or largest named order is above `REFUND_HANDOFF_CENTS` (5000, so $50). Every named order is checked. |
| `refund_amount_unclear` | refund amount unclear | A refund request with a number that cannot be read as an amount, such as `5x` |
| `misses` | The bot could not help twice in a row | `HANDOFF_AFTER_MISSES` unhelpful replies in a row. The console shows the configured number |

The handoff notice from the knowledge file goes to the customer once. After that the bot sends nothing to the thread, whatever the customer writes, until the thread is handed back or closed and reopened. STOP, START and HELP are handled in every state. A person who takes a thread that is still in `bot` skips the notice.

## How the bot matches

One text goes through these steps in `support_bot/bot.py`. The first step that applies decides.

1. The whole text is a compliance word: STOP, START, HELP and their kin. See [Opt out words](#opt-out-words).
2. The contact has opted out: the bot stays silent.
3. The text is normalized: accents dropped, lowercase, apostrophes removed, every other symbol turned into a space. So `didn't` becomes `didnt` and `Where's my order?` becomes `wheres my order`.
4. A `person_request` term matches: handoff `customer_asked`.
5. A `needs_person` topic matches: handoff `needs_person`, with the topic label and the matched term on the timeline.
6. A `cancel_request` term matches, or the text holds the word `cancel` and an order number: the cancel rules below.
7. A `refund` term matches: the refund rules below.
8. Every intent is scored: a keyword is one whole word and scores 1, a phrase is consecutive whole words and scores 2, and the scores of one intent add up. The intent with the most points answers. A tie goes to the intent listed first, and a text with no points is a miss.

The order status intent gets 2 extra points when the text holds an order number. An order number is the prefix from the file (`HC`), then a space or a dash or nothing, then 3 to 6 digits, in any case. `hc 1001`, `HC-1001` and `hc1001` all mean `HC-1001`.

Order status without a number asks for one. With a number, the order is shown only when its phone equals the number the text came from. Anything else gets the `order_not_found` message, which is the same for an unknown order and for another customer's order, and it counts as a miss.

Cancel requests: the bot never cancels anything. Without an order number it asks for one and the thread stays with the bot. With the number of the sender's own order the thread becomes `waiting` with the reason `cancel_request`, and the customer gets the `cancel_notice` message, which names the order, in place of the generic handoff notice. For an unknown order or someone else's order the reply is the neutral `order_not_found` text and counts as a miss. The bare word `cancel` stays an opt out word, so a text that is only `cancel` opts the customer out.

Refunds: the order number is removed from the text, and every amount left is read at face value in any currency (`$80`, `$5k`, `500 euros`, `five hundred`). When the text names an order that belongs to the sender, its total counts as an amount too. The largest amount above the limit is a handoff. A number that cannot be read is a handoff. Otherwise the reply is the answer of the intent named by `refund.answer_intent`. A refund for an order that is not the sender's gets `order_not_found`.

A miss sends the fallback message and counts toward `HANDOFF_AFTER_MISSES`. The miss that reaches the limit sends the handoff notice instead. A text that gets an answer resets the count.

## The knowledge file

`knowledge/harbor.yaml` holds every word the bot can say. It is checked in full at startup, and the app does not start while a problem is left. The problems it reports include a keyword of more than one word, a term that appears twice anywhere in the file, a compliance word used as a keyword, an unknown placeholder, a reply longer than `MAX_MESSAGE_CHARS`, an unknown refund answer and anything but exactly one `order_status` intent.

| Key | Holds |
| --- | --- |
| `order_prefix` | Two to four letters that start an order number |
| `messages` | `help`, `fallback`, `handoff_notice`, `order_ask_number`, `order_not_found`, `cancel_ask_number`, `cancel_notice`, `order_found`, `order_eta` |
| `order_statuses` | The customer facing words for each order status |
| `person_request` | Keywords and phrases that ask for a person |
| `cancel_request` | Keywords and phrases that ask to cancel an order |
| `refund` | Keywords and phrases of a refund request, and `answer_intent` for amounts under the limit |
| `needs_person` | Topics with an `id`, a `label` and their own keywords and phrases |
| `intents` | Topics with keywords, phrases and an `answer`. One has `action: order_status` and no answer |

`{business_name}` and `{support_hours}` work in every text. The order messages add `{number}`, `{status}`, `{items}` and `{eta}`, and `cancel_notice` adds `{number}`.

```yaml
intents:
  - id: shipping
    keywords: [shipping, ship, delivery, deliver, postage, freight]
    phrases:
      - how long does it take
      - shipping cost
      - free shipping
    answer: >-
      Orders ship within 2 business days. Standard shipping is $5, and orders over $40 ship free.
      Delivery takes 3 to 5 business days.
```

Plural forms are listed on purpose, because a keyword matches one whole word.

## Orders

The bot reads the `orders` table. `python scripts/demo.py` fills it with fictional rows. For a real line, load your own with `python -m support_bot.cli orders import FILE`, where `FILE` is a `.json` list of objects or a `.csv` file with a header line. `orders.example.json` shows the shape.

| Column | Rule |
| --- | --- |
| `number` | Required. The prefix from the knowledge file and 3 to 6 digits, such as `HC-1001` |
| `phone` | Required. The owning number, as E.164 or a common spelling that normalizes to it. Only a text from this number sees the order |
| `status` | Required. One of the keys of `order_statuses` in the knowledge file |
| `items` | Required. A list of names, or names separated by `;`, up to 300 characters joined |
| `eta` | Optional. An ISO date such as `2026-12-18` |
| `customer_name` | Optional, up to 80 characters. `Customer` when empty |
| `total` | Optional. Dollars, such as `54.00`. The refund limit uses it |

The import is all or nothing. Every row is checked first, and one bad row prints its row number and the reason and writes nothing. A repeated order number inside the file is an error. Importing a number that already exists updates that order, so a re-import refreshes statuses. Files of up to 5 MB and 10000 rows are read. `python -m support_bot.cli orders list` prints the orders with masked numbers. The import writes to the database named by `DATABASE_URL` or `DATABASE_PATH`, so run it with the same settings as the app. `orders.json` and `orders.csv` are in `.gitignore`. Keep real order files out of git.

## Channels and windows

The channel comes from the newest inbound text of the contact. A send is pinned to that channel.

| Channel | Free text | Template | Quiet hours |
| --- | --- | --- | --- |
| `whatsapp` | Only inside 24 hours of the customer's last text. At exactly 24 hours it is closed | Any time | Do not apply |
| `sms` (also `mms`) | Any time | Any time | Apply |
| `rcs` | Any time | Any time | Apply |
| `unknown` (any other word) | Needs the open window as well | Any time | Apply |

An opt out refuses all of them. A closed window refuses free text with `window_closed` and the console offers the follow up template. An unknown channel gets both rule sets, because a contact that may be on WhatsApp must not get free text outside the window.

The follow up template (`FOLLOW_UP_TEMPLATE`, `templates/follow_up.json`) is utility text with the customer's first name and `BUSINESS_NAME`. It needs approval before a send works.

## Sender profiles

One Sent organization can own several sender profiles that share a WhatsApp number. Sent gives a reply to one of them, and the 24 hour window opens on the profile that received it, not on the organization.

- Every inbound `message.received` event carries `payload.account_id`. The app stores it on the thread, as `sent_account_id`, and updates it on each newer inbound text. An older text that arrives late does not change it. An existing database gets the column added at start.
- Every send for a thread (the bot reply, a staff reply, a held text that is released, a retry and the follow up template) is sent as that profile, with the `x-profile-id` header of the Sent API.
- The rule: the header is sent when the thread has an account id and it differs from the organization's own account id. A thread whose account id equals the organization's, such as an SMS thread, sends exactly as before, with no header. The organization's id is `SENT_ACCOUNT_ID` when set, else the id Sent reports for the API key, read once and kept. When neither is known no header is sent. When Sent cannot be read at the moment a profile thread needs the id, the send fails as `unavailable` before anything is sent, and the retry works once Sent answers.
- The organization's webhook receives a profile's events only when the webhook is inheritable. Register it with `python -m support_bot.cli webhook register https://your-address.example.com --inheritable`. The flag is for accounts where several sender profiles share a WhatsApp number, or where profiles own the number. Run on a webhook that is already registered, it turns the setting on and keeps the signing secret.
- `doctor` and the readiness page warn, and do not fail, when the registered webhook is not inheritable and the account has more than one sender profile.
- The console shows `Replies go out as sender profile` and the first 8 characters of the id under the thread heading, only when the thread's account differs from the organization's.

## Quiet hours

`QUIET_HOURS` is `HH:MM-HH:MM` on the recipient's clock, `21:00-08:00` by default, or `off`. A start after the end crosses midnight. The limits are wall clock times, so a change of daylight saving time keeps them.

The app uses the offline numbering tables in [phonenumbers](https://github.com/daviddrysdale/python-phonenumbers) to look up the zone from the phone prefix. A New York area code uses New York time and a Los Angeles area code uses Los Angeles time. UK numbers identified as British use London time. An invalid, unknown or ambiguous number, including a North American toll-free number, falls back to `BUSINESS_TIMEZONE`. The prefix cannot tell where someone lives now or whether they are traveling. Sent still applies its own limits.

Free text and templates on SMS, RCS and unknown channels are held during quiet hours, and that includes bot replies and the handoff notice. A held text is stored with its release time, and the console says when. The flush job sends it when quiet hours end, after running the checks again. It is dropped, with a `held_cancelled` event, when the contact opted out, when a bot text is held and a person took the thread, or when the person who wrote it no longer holds the thread. The reply to HELP is never held. A timer flushes every 30 seconds on a server. On Vercel a small flush step runs after each request, and `/api/cron/flush` runs a full pass.

## Opt out words

[Sent's default keywords](https://docs.sent.dm/reference/two-way-messaging.md) match the whole trimmed text, ignoring case. The bot also accepts conservative local opt-out and help forms, ignoring punctuation and full width letters. `STOP.` counts locally and `please stop` or `do not stop` do not. A text of more than 4 words never counts.

| Words | Effect |
| --- | --- |
| `stop`, `cancel`, `unsubscribe`, `quit`, `end` | Sent default opt-out keywords. The contact is marked opted out and an `opted_out` event is written. The app sends no reply. Every later send to the contact is refused |
| `stopall`, `revoke`, `optout`, `stop all`, `opt out`, `stop` followed by `all`, `please` or `now`, and forms like `STOP.` | Local opt-outs only, with the same local effect. The app does not change the contact's opt-out flag in Sent for these forms |
| `start`, `unstop`, `subscribe` | Sent default opt-in keywords. Only exact trimmed matches clear the local flag and write an `opted_in` event. The app sends no reply |
| `yes` | Ordinary text. It does not clear an opt-out and receives no reply when the contact is opted out |
| `help`, `info` | The help message goes out, also to an opted out contact, in any thread state and during quiet hours |

Sent can report an opt out too. Only the exact `contact.opt_out` and `contact.opt_in` events change the flag. A boolean `payload.opt_out` wins over the event name, and a disagreement is logged as a warning. A send that Sent refuses with an opt out code sets it as well. While a contact is opted out, the bot stays silent and the console shows an Opted out label.

## Limits and caps

| Limit | Default | Setting |
| --- | --- | --- |
| Bot replies per contact per hour | 20 | `BOT_REPLIES_PER_CONTACT_PER_HOUR` |
| Bot replies per contact per day | 60 | `BOT_REPLIES_PER_CONTACT_PER_DAY` |
| Bot replies on the whole line per hour | 300 | `MAX_BOT_REPLIES_PER_HOUR` |
| Bot replies on the whole line per day | 2000 | `MAX_BOT_REPLIES_PER_DAY` |
| Staff sends per staff member per minute | 20 | `STAFF_SENDS_PER_MINUTE` |
| Inbound texts kept per contact per hour | 200 | `MAX_INBOUND_PER_CONTACT_PER_HOUR` |
| Characters in an outbound text | 1000 | `MAX_MESSAGE_CHARS` |
| Countries the bot replies to | `+1` | `ALLOWED_COUNTRY_CODES` |
| Webhook body | 64 KB | fixed in `support_bot/middleware.py` |
| Characters kept of an inbound text | 1600 | fixed in `support_bot/webhooks.py` |
| Note when closing a thread | 500 | fixed in `support_bot/threads.py` |
| Console login failures per address | 5 per 5 minutes | fixed in `support_bot/auth.py` |

All counters live in the database, so every instance shares them. They use fixed windows, so a burst of up to twice a limit is possible across a boundary. A reply that hits a limit is refused with a reason and a `send_refused` event. Inbound texts past the hourly cap are not stored, and the timeline records that once an hour. A number outside `ALLOWED_COUNTRY_CODES` gets no bot reply, and the timeline records `country_blocked` once a day. The default is `+1`, so a line that serves other countries must set it, for example `+1,+44`. Staff can still write to it.

## Retention

The app removes rows with no further use: webhook claims after a day, rate counters after two days and signed out sessions after they expire. With `RETENTION_DAYS` above 0 it also removes the timeline events of threads closed longer ago than that. Messages are never removed. The job runs at most once an hour across all instances, from the flush step.

## Console pages

| Page | Shows |
| --- | --- |
| Sign in | A name and the password. The name is a display label, see [security](security.md#known-limits) |
| Threads | Counts for waiting, with a person, bot replies today and failed sends in 24 hours. Tabs for Waiting (oldest first), With a person, Bot and Closed. A note and a button when texts are held |
| Thread | The chat with delivery ticks, the channel, who holds it, why it moved, the miss count, the WhatsApp window and the timeline. Take, Hand back to bot and Close with note. A composer that explains a refusal before you press send and offers the template. It refreshes every 4 seconds and loads older messages on request |
| Readiness | Each setup check with its fix: key, webhook secret, webhook, template, number, database, knowledge file, console password, public address, quiet hours and sandbox mode |
| Orders | The orders in the table, with masked numbers |

## Timeline events

| Kind | Written when |
| --- | --- |
| `opened` | The customer's first text created the thread |
| `handoff` | A rule moved the thread to `waiting`, with the reason and the matched term |
| `taken`, `released`, `closed`, `reopened` | A person took, handed back or closed the thread, or the customer reopened it |
| `opted_out`, `opted_in` | The opt flag changed, with the source: customer, sent or system |
| `held`, `held_cancelled` | A text waits for quiet hours to end, or was dropped before it went out |
| `send_refused`, `send_failed`, `send_unconfirmed`, `retry_cancelled` | A rule or a limit refused a send, Sent refused it, Sent did not confirm it, or a retry was stopped because the rules no longer allow it |
| `delivery_failed` | A status of failed, blocked, filtered, undelivered or expired arrived |
| `inbound_dropped`, `country_blocked` | The hourly inbound cap or the country list stopped the bot |

A message is `pending`, `held`, `unconfirmed`, `queued`, `sent`, `delivered`, `read`, `failed`, `blocked`, `filtered`, `undelivered`, `expired` or `cancelled`. A status from Sent never moves a message backwards.

## Configuration reference

Settings are read from the environment, and from `.env` in the working directory. The environment wins. A wrong value stops the app and names the variable.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SENT_DM_API_KEY` | empty | The Sent API key. Without it nothing is sent |
| `WEBHOOK_SECRET` | empty | The `whsec_` signing secret. `SENT_DM_WEBHOOK_SECRET` also works. Without it every webhook is refused |
| `SENT_SANDBOX` | `false` | `true` makes Sent validate sends without delivering them |
| `SENT_BASE_URL` | empty | Another Sent API address. Empty uses the default |
| `SENT_ACCOUNT_ID` | empty | The organization's own Sent account id. Empty reads it from Sent the first time a thread on a sender profile needs it. See [Sender profiles](#sender-profiles) |
| `BUSINESS_NAME` | `Harbor Coffee Roasters` | Used in replies, the template and the console |
| `BUSINESS_TIMEZONE` | `America/New_York` | The fallback for quiet hours when the number has no clear zone. The daily bot reply count and the console clock also use it |
| `QUIET_HOURS` | `21:00-08:00` | `HH:MM-HH:MM` or `off` |
| `SUPPORT_HOURS` | `Monday to Friday, 9am to 5pm Eastern` | Fills `{support_hours}` in replies |
| `KNOWLEDGE_FILE` | `knowledge/harbor.yaml` | The answers file |
| `FOLLOW_UP_TEMPLATE` | `support_follow_up` | The template that reopens a closed WhatsApp window |
| `DATABASE_URL` | empty | `postgres://` or `postgresql://`. Wins over `POSTGRES_URL` |
| `POSTGRES_URL` | empty | The same, as Vercel's database integration sets it |
| `DATABASE_PATH` | `data/support.db` | The SQLite file when no Postgres address is set |
| `HOST` | empty | The address to bind. Empty binds `127.0.0.1`, and counts as not loopback for the password rules |
| `PORT` | `8080` | The port for `python -m support_bot` |
| `ADMIN_PASSWORD` | empty | The console password. At least 10 characters unless `HOST` is `127.0.0.1`, `::1` or `localhost` |
| `SESSION_SECRET` | empty | At least 16 characters. Required unless `HOST` is loopback. Without one, sessions end when the app restarts |
| `TRUST_PROXY` | empty | `true`, `false` or 1 to 10 proxy hops. Set only behind a proxy that overwrites the forwarding headers |
| `STAFF_NAME` | empty | The default name on the sign in page, up to 60 characters. `Staff` when empty |
| `PUBLIC_BASE_URL` | empty | The public address, for the readiness check |
| `CRON_SECRET` | empty | Enables `/api/cron/flush` for a caller with this bearer token |
| `REFUND_HANDOFF_CENTS` | `5000` | Refund requests above this go to a person |
| `HANDOFF_AFTER_MISSES` | `2` | 1 to 10 |
| `MAX_MESSAGE_CHARS` | `1000` | 20 to 1600 |
| `BOT_REPLIES_PER_CONTACT_PER_HOUR` | `20` | 1 to 1000 |
| `BOT_REPLIES_PER_CONTACT_PER_DAY` | `60` | 1 to 10000 |
| `MAX_BOT_REPLIES_PER_HOUR` | `300` | 1 to 1000000, for the whole line |
| `MAX_BOT_REPLIES_PER_DAY` | `2000` | 1 to 10000000, for the whole line |
| `STAFF_SENDS_PER_MINUTE` | `20` | 1 to 1000 |
| `MAX_INBOUND_PER_CONTACT_PER_HOUR` | `200` | 1 to 100000 |
| `ALLOWED_COUNTRY_CODES` | `+1` | Comma separated calling codes the bot may reply to, for example `+1,+44`. The default serves North America only, so a deployment for other countries must set it |
| `RETENTION_DAYS` | `0` | 0 keeps every event. 1 to 3650 removes events of closed threads |

Four more variables sit outside the settings. `TEMPLATES_DIR` moves the folder that `python -m support_bot.cli templates` reads, `APP_URL` is where `simulate` posts, `VERCEL` and `VERCEL_PROJECT_PRODUCTION_URL` are set by Vercel, and `TEST_DATABASE_URL` points the tests at Postgres.

## Adapting it

To change the shop, edit `knowledge/harbor.yaml`, `BUSINESS_NAME` and `SUPPORT_HOURS`, and run `python -m support_bot.cli doctor`. To use real orders, import them from a file, see [Orders](#orders), or replace `OrderBook.find` in `support_bot/bot.py` with a lookup that reads your own system. To add a language, add a second file and point `KNOWLEDGE_FILE` at it, because one file holds one set of words.

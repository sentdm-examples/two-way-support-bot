# FAQ

The README answers six common questions. These are the others.

## The bot

**How do I change what the bot says?**

Edit `knowledge/harbor.yaml` and restart the app. The file is checked in full at startup, and the app stops with a list of problems when a term appears twice, a placeholder is unknown or a reply is too long. `python -m support_bot.cli doctor` and the Readiness page report the same check. [features.md](features.md#the-knowledge-file) has the format.

**Why did the bot miss a text that looks easy?**

A keyword matches one whole word and a phrase matches consecutive whole words, so `shipped` does not match `shipping`. List the forms you want, plural forms included. Apostrophes are removed from the text and from the terms, so `didn't` and `didnt` are the same word. A text with no matching term is a miss and gets the fallback message.

**What counts as a miss, and what resets the count?**

A miss is a text that scores no points, or an order question where no order belongs to the sender. After `HANDOFF_AFTER_MISSES` misses in a row (2 by default) the thread goes to a person. Any answered text resets the count, and so does handing the thread back or a customer reopening a closed one.

**Can the bot answer in another language?**

One knowledge file holds one set of words. Write a second file and point `KNOWLEDGE_FILE` at it. The opt out words are fixed in the code, in English, see [features.md](features.md#opt-out-words).

**Does the bot answer at night?**

On SMS, RCS and unknown channels the reply is held during quiet hours, like any other free text, and goes out when they end. WhatsApp has no quiet hours. The reply to HELP is never held.

## Handoff and staff

**What happens when the customer writes while a person holds the thread?**

The text is stored and shows in the thread, which the console refreshes every 4 seconds. The bot sends nothing. STOP, START and HELP still work.

**What happens when the customer writes after the thread was closed?**

The thread reopens to the bot with a `reopened` event, and the miss count starts again.

**Can two people take the same thread?**

No. A take is one conditional update, so the second person gets a 409 and the console refreshes. Only the holder can hand a held thread back or close it, and nobody else can take it over, so ask the holder to release it.

**Why does the console not have an account for each person?**

It is an example with one shared password. The name typed at sign in is a label, and the server gives each browser an id so that two people with the same name are different holders. [security.md](security.md#known-limits) says what that does and does not prove.

## Sending and Sent

**Why does the app need a webhook, and does it poll?**

It does not poll. Inbound texts and delivery statuses reach it only as signed webhook events, so a missing or wrong `WEBHOOK_SECRET` means no text is handled. `python -m support_bot.cli doctor` checks the registration and the secret.

**What if Sent does not confirm a send?**

After a timeout or a server error the message is stored as `unconfirmed`. The flush job retries it under the same idempotency key, so Sent drops a duplicate, after checking the rules again. A message that rules no longer allow, such as one for a contact who has since opted out, is cancelled and a `retry_cancelled` event says so. The job stops retrying a message after an hour.

**What does the follow up template say, and when does it go?**

It says "Hi Maria, this is Harbor Coffee Roasters. We are following up on your message. Reply here and a person will answer." with the customer's first name and `BUSINESS_NAME`. Staff send it with a button, on a thread they hold, mostly when the WhatsApp window is closed, see [the 24 hour window](whatsapp-24-hour-window.md). It must be approved before a send works.

## Running it

**Can I run more than one instance?**

With Postgres, yes. The limits, the lockout, the event claims and the sign out list all live in the database. With SQLite, run one instance. Each instance runs its own timer, and held texts are claimed in the database so two instances do not send one twice.

**How do held texts go out on Vercel?**

Held texts are checked after each webhook and console request. On Vercel, a daily cron also checks during the 13:00 UTC hour, even when there is no traffic. Set `CRON_SECRET` to enable the scheduled flush. On Pro, you can check every five minutes with `*/5 * * * *`. See the [Vercel setup guide](going-live.md#vercel).
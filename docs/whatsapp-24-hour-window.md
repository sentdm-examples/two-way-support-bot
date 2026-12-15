# WhatsApp 24 hour window

WhatsApp allows free text only while the customer's last message is less than 24 hours old. After that, the only message that can reach them on WhatsApp is an approved template, and a template does not reopen the window. Only the customer's reply does. This app measures the window itself and refuses a free text send with a reason, before Sent has to.

## The rule in this repo

`support_bot/windows.py` holds it as a pure function:

```python
WHATSAPP_WINDOW = timedelta(hours=24)


def whatsapp_window_open(last_inbound_at, now):
    """True while less than 24 hours have passed since the contact's last message. At exactly 24 hours it is closed."""
    if last_inbound_at is None:
        return False
    return _aware(now) - _aware(last_inbound_at) < WHATSAPP_WINDOW
```

`can_send_free_text` checks in this order: an opt out, the WhatsApp window, then quiet hours. The window applies to `whatsapp` and to `unknown` channels, because a contact that may be on WhatsApp is treated as if it is. `sms` and `rcs` skip the window. A closed window returns the reason `window_closed` with `template_offered=True`.

## What the staff member sees

The send is refused with the reason "Free text is not allowed now: the conversation window is closed", and the console shows a button for the follow up template. A template send ignores the window but still stops for an opt out and for SMS quiet hours (`can_send_template`).

## The follow up template

`templates/follow_up.json` defines `support_follow_up`, category `UTILITY`:

> Hi {{customer_name}}, this is {{business_name}}. We are following up on your message. Reply here and a person will answer.

Create and submit it with `python -m support_bot.cli templates`. It must be approved before a send works, and a text that uses a template still in `PENDING` is blocked (see [going live](going-live.md)). When the customer replies, their message opens a new window and free text works again.

## Two rules, two clocks

Sent's documentation describes two separate rules in [Two-Way Conversations](https://docs.sent.dm/start/guides/two-way-conversations#conversation-windows) (read on 2026-12-16):

| | Sent's conversation rule | WhatsApp's customer service window (Meta's rule) |
| --- | --- | --- |
| Applies to | SMS, RCS, and sends with `channel` omitted | Sends pinned to `channel: "whatsapp"` |
| Free text allowed when | The contact has ever replied, on any channel | The contact messaged you on WhatsApp in the last 24 hours |
| If they never replied | An approved template sent in the last 7 days, on any channel | Not applicable: only an inbound message opens it |

According to the same page, a send pinned to WhatsApp while the window is shut fails with `WHATSAPP_TEMPLATE_REQUIRED`, and a send with `channel` omitted falls back to RCS or SMS. `support_bot/sentclient.py` maps both `WHATSAPP_TEMPLATE_REQUIRED` and `CONVERSATION_TEMPLATE_REQUIRED` to the one reason `window_closed`, so the staff member sees the same refusal and the same template offer for either rule.

The app itself measures only the 24 hour window. It does not count Sent's 7 day rule for SMS and RCS.

## Where the clock starts

The window is measured from the customer's last inbound message, not from when a person took the thread. A thread that waits in `waiting` uses up the customer's 24 hours, which is why the Waiting tab lists the oldest thread first.

## Limits

- The app learns of an inbound text only through the signed `message.received` webhook and does not poll (see the [FAQ](faq.md)). The window is counted from the last inbound text it stored, so with no registered webhook or a wrong `WEBHOOK_SECRET` no text is stored and no window is known. `python -m support_bot.cli doctor` checks the registration and the secret.
- The window is Meta's rule, and this page does not restate Meta's own wording or pricing. Sent's page above is the source used here.

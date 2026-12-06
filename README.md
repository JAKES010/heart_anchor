# HeartAnchor ⚓

A highly secure mutual-aid platform built with Python and Django. It connects
people in need with donors and volunteers through a secure, heartwarming web
interface.

## Stack

- Django 5.1+ (custom user model, RBAC)
- `python-dotenv` for environment configuration
- Argon2id password hashing (`argon2-cffi`)
- SQLite in development, PostgreSQL in production
- `uv` for dependency management

## Layout

```
manage.py                  # adds src/ to sys.path, points at heart_anchor.settings
templates/
  base.html                # shell: Tailwind palette, nav, messages, footer
  home.html                # landing / project vision
  donor.html               # donor dashboard + payment form
  donor_checkout.html      # provider handoff / status
  recipient.html           # request board
  volunteer.html           # task centre + Leaflet map
  partials/field.html      # one labelled control, with a11y wiring
  registration/            # login, password reset
src/
  heart_anchor/            # settings, urls, wsgi, asgi, landing view, test runner
  accounts/                # User + Role (RBAC), permissions mixins, auth urls
  aid/                     # RequestForHelp, Donation, VolunteerTask
    views.py forms.py urls.py geo.py payments.py
  notifications/           # Twilio dispatch: services, signals, matching, tasks
```

Django apps live as siblings of the settings package under `src/`, which is why
`manage.py`, `wsgi.py` and `asgi.py` each put `src/` on `sys.path`.

## Pages

| URL | Role | Template |
| --- | --- | --- |
| `/` | public | `home.html` |
| `/donor/` | donor | `donor.html` |
| `/requests/` | recipient | `recipient.html` |
| `/volunteer/` | volunteer | `volunteer.html` |

Each role-gated page uses the `accounts.permissions` mixins. Being the right
role is only half the check — every view that takes an id also scopes its
lookup to the signed-in user, so another user's row is a 404 rather than an
IDOR.

**Styling.** Tailwind via the Play CDN, with the palette declared in an inline
`tailwind.config` in `base.html`: warm cream `#FDFBF7`, a soft terracotta
scale, and emerald buttons. Buttons use `emerald-700` rather than `emerald-600`
— white on 600 is about 3.4:1 and fails WCAG AA for body text. The CDN compiles
in the browser on every load, so it is the first thing to replace with a
compiled stylesheet in production.

**Map.** `volunteer.html` plots nearby requests with Leaflet over OpenStreetMap
tiles, loaded from unpkg with subresource integrity. Coordinates are rounded to
about a kilometre by `aid.geo.fuzz_coordinate` *before* they enter template
context, so a raw `Decimal` coordinate never reaches a template. Popups are
built with `textContent`, never `innerHTML` — a request title is user input.

## Setup

```bash
uv sync
cp .env.example .env
```

Generate a real secret key and put it in `.env`:

```bash
python -c "from django.core.management.utils import get_random_secret_key as k; print(k())"
```

Then create the schema and an administrator:

```bash
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver
```

Accounts are created in the admin, where each one is given a single role.
There is no public sign-up.

## Tests

```bash
uv run python manage.py test
```

Discovery is pointed at `src/` by `heart_anchor.test_runner`, because Django's
default runner starts at the repository root — where there are no tests — and
would otherwise report a green run of zero tests. Passing a label still works:
`manage.py test aid`.

## Models

### `accounts.User` (extends `AbstractUser`)

| Field | Purpose |
| --- | --- |
| `role` | `DONOR` / `RECIPIENT` / `VOLUNTEER` / `ADMIN` — the RBAC axis |
| `email` | Unique; the account-recovery channel |
| `phone_number` | Optional, format-validated |
| `is_verified` | Gate for sensitive actions (posting requests, payouts) |
| `organization_name` | For donors acting for an organisation |

Read roles through the `is_donor` / `is_recipient` / `is_volunteer` /
`is_admin_role` properties rather than comparing strings. `User.save()` forces
`is_staff` on for ADMIN accounts so the admin site stays reachable.

Enforce roles in views with `accounts.permissions`:

```python
from accounts.permissions import VolunteerRequiredMixin

class TaskListView(VolunteerRequiredMixin, ListView):
    model = VolunteerTask
    allowed_roles = (Role.VOLUNTEER,)
```

### `aid.RequestForHelp`

`status` (`OPEN`, `IN_PROGRESS`, `FULFILLED`, `CANCELLED`, `EXPIRED`),
`urgency` (`LOW` … `CRITICAL`), and location (`address_line`, `city`, `region`,
`postal_code`, `country`, plus nullable `latitude`/`longitude`). Latitude and
longitude are range-checked by database constraints. `requester` is
`on_delete=PROTECT` so deleting an account cannot silently erase someone's
requests.

> **Privacy:** coordinates are precise. Round or fuzz them before rendering, and
> show only `city` in list views — a precise pin plus a name is a home address.

### `aid.Donation`

`amount`, `currency`, `status`, `provider`, and the payment references:
`payment_token` (provider-issued instrument token), `provider_reference` (the
provider's charge id, unique so a replayed webhook cannot double-apply), and
`idempotency_key` (ours, so a retried request cannot create two charges).

No card number, CVV or bank credential is ever stored — only tokens that are
inert without the provider secret, which keeps this database out of PCI scope.
`status` is authoritative only via webhook; never mark a donation successful
from a browser redirect alone.

The flow the donor page implements:

```
DonationIntentForm (a plain Form, never a ModelForm - no column can carry a PAN)
  └─ DonationCreateView      creates a PENDING row, keyed on the idempotency_key
       └─ DonationCheckoutView  handoff; the provider's SDK returns an opaque token
            └─ donation stays PENDING until a signed webhook says otherwise
```

Nothing reachable from a browser session writes `SUCCEEDED`. The
`idempotency_key` round-trips through a hidden input, which makes a
refresh-and-resubmit or a double-click resolve to one row instead of two
pending charges — CSRF does not cover that, since two deliberate submits each
carry a valid token. Because the key is client-supplied, `DonationCreateView`
also checks that it belongs to the submitting donor; otherwise a guessed UUID
would hand over someone else's donation. That check is tested.

## Payments

Stripe Checkout, hosted — the card fields are rendered on Stripe's own domain
and never touch this origin, so no card number, expiry or CVV exists anywhere in
this database. `src/aid/payments.py` is the only module that talks to Stripe.

```
DonationIntentForm            PENDING row
  └─ StripeCheckoutSessionView   POST → Checkout Session → redirect to Stripe
       └─ customer pays on stripe.com
            └─ stripe_webhook    POST /webhooks/stripe/   only path to SUCCEEDED
```

**One rule everything else serves.** `Donation.status` becomes `SUCCEEDED` on
exactly one path: a webhook whose HMAC verifies against
`PAYMENT_WEBHOOK_SECRET`. Not the browser redirect, not `?session_id=` on the
success URL, not our own views. A test asserts a donor cannot settle their own
donation by visiting the success URL.

**The webhook** (`aid.views.stripe_webhook`) is `@csrf_exempt` and
`@require_POST`. That is correct and is safe *only* because of the signature
check: Stripe carries no CSRF token, so a CSRF check here would reject every
legitimate delivery while doing nothing about a forged one. The HMAC is the
authentication. Three details are load-bearing:

- It reads `request.body`, never `request.POST`. Reading POST re-serialises the
  form data and the bytes no longer match the signature — by far the most
  common cause of "signature did not verify".
- A missing `PAYMENT_WEBHOOK_SECRET` is a 503, not a pass. Fail closed; an unset
  secret must never mean "nothing to check".
- It refuses to settle when `amount_total` or `currency` disagrees with our own
  row. The payload's numbers are never allowed to define ours, only to agree
  with them.

**Replay and concurrency.** Settlement is one conditional
`UPDATE ... WHERE status='PENDING'` inside `transaction.atomic()`. The database
evaluates the `WHERE`, so two deliveries racing cannot both match it, and a
rowcount of 0 means someone else already settled the row — a no-op, not an
error. That is why there is no `select_for_update()`: the update is its own
lock, and row locks are ignored by SQLite anyway.

**Field mapping.** `payment_token` holds the Checkout Session id (`cs_...`) and
`provider_reference` holds the PaymentIntent id (`pi_...`). The latter is
`unique`, which is what stops a replayed webhook double-applying a charge.

**Amounts** go to Stripe as integers in the currency's minor unit.
`to_minor_units` refuses zero- and three-decimal currencies rather than scaling
them, because multiplying a zero-decimal currency like JPY by 100 charges a
hundred times the intended gift.

### Local testing

```bash
stripe listen --forward-to localhost:8000/webhooks/stripe/
```

That prints a `whsec_...` — put it in `PAYMENT_WEBHOOK_SECRET`. Note it differs
from the dashboard endpoint's secret; verification fails if you mix them up.

### Not implemented

Refunds and disputes (`charge.refunded` → `REFUNDED`), and a `WebhookEvent`
ledger table keyed on `evt_...`. The conditional update covers replay for the
settlement transition itself, which is the case that matters here; a ledger
would additionally dedupe events that do not change a donation's status.

### `aid.VolunteerTask`

Links a `RequestForHelp` to an optional `volunteer`, with `status`,
`scheduled_for`, `completed_at`, `hours_logged` and `notes`. Database
constraints require a completion timestamp once a task is `COMPLETED`.

## Alerts

When an urgent `RequestForHelp` is created, nearby opted-in volunteers are
messaged over WhatsApp or SMS. The flow:

```
RequestForHelp.objects.create(...)
  └─ post_save signal            src/notifications/signals.py
       ├─ find_nearby_volunteers()   matching.py   (DB query, inline)
       ├─ NotificationDelivery rows  models.py     (idempotency + audit)
       └─ transaction.on_commit → send_alert.delay(...)
                                    └─ TwilioNotifier  services.py  (network)
```

**`notifications.services.TwilioNotifier`** wraps the official `twilio.rest`
SDK. It reads `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and `TWILIO_NUMBER`
from settings and validates them on first send rather than at import, so the
project boots without messaging credentials. Two methods:

```python
notifier = TwilioNotifier.from_settings()
notifier.send_urgent_sms("+15550100006", "Help needed in Springfield.")
notifier.send_whatsapp_alert("+15550100006", "*CRITICAL* request near you")

# Pass a stub to keep the network out of tests:
TwilioNotifier(client=FakeClient())
```

The auth token is never logged, returned, or placed in an exception message,
and phone numbers are redacted (`+1555****06`) in logs and errors — a shared
log aggregator should not become a contact list.

**`notifications.matching`** finds recipients. With coordinates it prefilters
on a bounding box (index-friendly) and then checks true great-circle distance
with haversine. Without coordinates it degrades to city, then country, then
nobody — it never falls back to "everyone". Only active, verified, opted-in
volunteers with a phone number are ever eligible.

**`notifications.signals`** is where the subtlety lives:

- Fires only when `created=True`. `post_save` runs on every save, and alerting
  on each one would message volunteers repeatedly about the same request.
- Fires only for `ALERT_ON_URGENCIES` (default `HIGH,CRITICAL`) and only while
  `status == OPEN`.
- Enqueues via `transaction.on_commit`, so a rollback cannot send SMS about a
  request that was never saved.
- Does the DB query inline but the network I/O in Celery, so the HTTP response
  is not held open for one Twilio round-trip per volunteer.

**`notifications.models.NotificationDelivery`** is the ledger: one row per
(request, volunteer, channel), unique-constrained. It makes dispatch
idempotent (a redelivered task never double-sends), gives an audit trail, and
leaves failed sends visible for follow-up.

### Running the worker

```bash
uv run celery -A heart_anchor worker -l info
```

With `CELERY_TASK_ALWAYS_EAGER=True` (the local default) tasks run inline and
no worker is needed. That must be `False` in production, or alerts block the
request.

### Before sending real messages

- **Consent.** `User.alerts_opt_in` currently defaults to `True`, which
  preserves the "alert everyone nearby" behaviour. Unsolicited SMS is
  regulated (TCPA in the US, GDPR/PECR in the EU) and the liability sits with
  the operator — flip the default to `False` and require an explicit opt-in
  before contacting real people. Every message already carries `Reply STOP`.
- **Content.** SMS is plaintext and carrier-retained, so alert bodies carry
  only an urgency, a city and a call to action — never the street address or
  the request description. WhatsApp gets the description but still not the
  address, which a volunteer does not need until they accept the task.
- **Twilio WhatsApp sandbox.** Recipients must first message the sandbox
  number to opt in; production requires an approved WhatsApp sender.
- **Queued but never enqueued.** If the broker is down when `on_commit` fires,
  the delivery stays `QUEUED` and is logged. A periodic sweep re-enqueueing
  stale `QUEUED` rows is the follow-up that closes that gap.

## Security configuration

All of the following are environment-driven and **secure by default** — the
development conveniences in `.env.example` have to be opted into.

**Boot-time guards.** `DEBUG` defaults to `False`. With `DEBUG` off, the app
refuses to start without a `DJANGO_SECRET_KEY` or with a key still bearing the
`django-insecure-` prefix, and refuses to start without `DJANGO_ALLOWED_HOSTS`.

**Sessions.** `HTTPONLY` always; `SECURE` on unless explicitly disabled;
`SameSite=Strict`; `SESSION_EXPIRE_AT_BROWSER_CLOSE` with a sliding 8-hour
expiry via `SESSION_SAVE_EVERY_REQUEST`.

**CSRF.** `CSRF_COOKIE_SECURE` on, `SameSite=Strict`, and
`CSRF_COOKIE_HTTPONLY` on by default — safe for server-rendered forms, since
`{% csrf_token %}` puts the token in the DOM rather than relying on JavaScript
reading `document.cookie`. Turn it off only if a JS framework reads the cookie
directly.

**Transport.** `SECURE_SSL_REDIRECT`, HSTS (one year, subdomains, preload),
`SECURE_CONTENT_TYPE_NOSNIFF`, `Referrer-Policy: same-origin`,
`X-Frame-Options: DENY`, and a strict cross-origin opener policy.
`SECURE_PROXY_SSL_HEADER` is off unless `DJANGO_USE_PROXY_SSL_HEADER=True` —
enabling it without a trusted proxy in front lets a client spoof the header and
defeat the HTTPS redirect.

**Passwords.** Argon2id first, minimum length 12, with the common/numeric/
similarity validators. Reset links expire after one hour.

### Two deliberate trade-offs

- `SESSION_COOKIE_SAMESITE = "Strict"` means a logged-in user following a link
  from another site looks anonymous on that first request. If you add OAuth or
  SSO redirects, switch it to `"Lax"`.
- `CSRF_COOKIE_HTTPONLY = True` breaks JavaScript frameworks that read the CSRF
  cookie. Set `DJANGO_CSRF_COOKIE_HTTPONLY=False` if you use one.

## Production checklist

- [ ] `DJANGO_DEBUG=False`, real `DJANGO_SECRET_KEY`
- [ ] `DJANGO_ALLOWED_HOSTS` and `DJANGO_CSRF_TRUSTED_ORIGINS` set to real hosts
- [ ] `DJANGO_SECURE_SSL_REDIRECT=True`, `DJANGO_SECURE_HSTS_SECONDS=31536000`
- [ ] `DJANGO_SESSION_COOKIE_SECURE=True`, `DJANGO_CSRF_COOKIE_SECURE=True`
- [ ] PostgreSQL via `DJANGO_DB_ENGINE=postgresql` with `sslmode=require`
- [ ] `python manage.py check --deploy` reports no warnings
- [ ] Serve over HTTPS with `DJANGO_USE_PROXY_SSL_HEADER=True` behind a trusted proxy

### Fly.io Docker deployment

The root `Dockerfile` installs the locked `uv` dependencies, collects static
files, and serves Django with Gunicorn on port 8000. Configure Fly's
`internal_port` to `8000`. Set production configuration with `fly secrets set`
or the Fly dashboard; never put `DJANGO_SECRET_KEY`, database credentials, or
provider tokens in the Dockerfile. The `.dockerignore` keeps local environment
files and the SQLite database out of the image. Use PostgreSQL for persistent
production data, then run migrations against that database before serving
traffic.

"""
Forms for the donor, recipient and volunteer pages.

Three things in here are load-bearing and worth reading before editing:

* `DonationIntentForm` is a plain `Form`, never a `ModelForm`. A `ModelForm`
  built on `Donation` would generate a field for every column, and columns are
  exactly where a card number must never appear. As a plain form it can only
  carry the six fields declared below.
* `RequestForHelpForm` excludes `requester`, `status`, `fulfilled_at` and the
  coordinate fields. Each exclusion has a reason (see the docstring).
* No form in this module has a field for a PAN, expiry date, CVV or bank
  credential, and none should ever gain one. Card details go to the provider's
  own hosted fields; we receive an opaque token back.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from django import forms
from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from aid.models import PaymentProvider, RequestForHelp, RequestStatus

# ---------------------------------------------------------------------------
# Shared widget styling
# ---------------------------------------------------------------------------

# The class strings are the only place the visual language of a form control is
# defined, so every control on every page matches without per-template work.
_INPUT = (
    "block w-full rounded-lg border border-terracotta-200 bg-white px-3 py-2.5 "
    "text-stone-900 shadow-sm placeholder:text-stone-400 "
    "focus:border-emerald-700 focus:outline-none focus:ring-2 focus:ring-emerald-700/40"
)
_CHECKBOX = (
    "h-5 w-5 rounded border-terracotta-300 text-emerald-700 "
    "focus:ring-2 focus:ring-emerald-700/40"
)


class StyledFormMixin:
    """Applies the palette's control styling to every field on the form."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Iterate items(): the dict key is the field name. The Field object
        # itself has no `.name` attribute.
        for name, field in self.fields.items():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", _CHECKBOX)
            elif isinstance(widget, forms.HiddenInput):
                continue
            else:
                widget.attrs.setdefault("class", _INPUT)
            # Point screen readers at both the help text and the error slot.
            # The partials render those ids; an id that does not exist is
            # ignored by assistive tech, so referencing both is safe and saves
            # guessing here which will be present.
            widget.attrs.setdefault(
                "aria-describedby",
                f"id_{name}_helptext id_{name}_error",
            )


# ---------------------------------------------------------------------------
# Donor
# ---------------------------------------------------------------------------


class DonationIntentForm(StyledFormMixin, forms.Form):
    """
    A donor's *intent* to give. Creates a PENDING `Donation`, nothing more.

    This form cannot express a completed payment, and nothing downstream may
    treat a valid submission as one: only a signed provider webhook is allowed
    to move a donation to SUCCEEDED. A browser redirect carries no authority,
    because the browser is the thing we are protecting against.
    """

    amount = forms.DecimalField(
        label=_("Amount"),
        min_value=settings.DONATION_MIN_AMOUNT,
        max_value=settings.DONATION_MAX_AMOUNT,
        max_digits=12,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01", "inputmode": "decimal", "min": "0.50"}),
    )
    currency = forms.ChoiceField(
        label=_("Currency"),
        choices=[(code, code) for code in settings.SUPPORTED_CURRENCIES],
        initial="USD",
    )
    provider = forms.ChoiceField(
        label=_("Payment provider"),
        choices=PaymentProvider.choices,
        initial=settings.PAYMENT_PROVIDER.upper()
        if settings.PAYMENT_PROVIDER.upper() in PaymentProvider.values
        else PaymentProvider.STRIPE,
    )
    request = forms.ModelChoiceField(
        label=_("Designate to a request"),
        queryset=RequestForHelp.objects.filter(status=RequestStatus.OPEN),
        required=False,
        empty_label=_("No preference - give to the general fund"),
    )
    # Generated on GET, round-tripped through a hidden input, and used as the
    # get_or_create key. A refresh-then-resubmit or a double-click therefore
    # resolves to one Donation row rather than two pending charges. CSRF does
    # not cover this: two deliberate submits each carry a valid token.
    idempotency_key = forms.UUIDField(widget=forms.HiddenInput)
    consent = forms.BooleanField(
        label=_("I understand this is a pledge and will be confirmed by my provider."),
        required=True,
    )

    def clean_amount(self) -> Decimal:
        amount = self.cleaned_data["amount"]
        # Re-check here as well as in field validation so the error message is
        # human, rather than Django's "ensure this value is less than ...".
        if amount < settings.DONATION_MIN_AMOUNT:
            raise forms.ValidationError(
                _("The minimum gift is %(min)s.") % {"min": settings.DONATION_MIN_AMOUNT}
            )
        if amount > settings.DONATION_MAX_AMOUNT:
            raise forms.ValidationError(
                _("The maximum single gift is %(max)s.") % {"max": settings.DONATION_MAX_AMOUNT}
            )
        return amount

    def clean_request(self) -> RequestForHelp | None:
        request = self.cleaned_data.get("request")
        # The queryset already filters to OPEN, but a form page can sit open in
        # a tab while the request is cancelled underneath it.
        if request is not None and request.status != RequestStatus.OPEN:
            raise forms.ValidationError(
                _("That request is no longer open, so it cannot be designated.")
            )
        return request


class DonationTokenForm(forms.Form):
    """
    The handoff back from the provider's client SDK.

    `payment_token` is opaque to us - a reference that is inert without the
    provider's secret key, which never leaves their environment. It is stripped
    and length-checked and otherwise not interpreted.
    """

    payment_token = forms.CharField(
        max_length=255,
        widget=forms.HiddenInput,
    )

    def clean_payment_token(self) -> str:
        token = (self.cleaned_data.get("payment_token") or "").strip()
        if not token:
            raise forms.ValidationError(_("The payment provider returned no token."))
        return token


# ---------------------------------------------------------------------------
# Recipient
# ---------------------------------------------------------------------------


class RequestForHelpForm(StyledFormMixin, forms.ModelForm):
    """
    A recipient posting a request for help.

    Excluded fields, and why:

    * `requester` - set from `request.user` in `form_valid`. Accepting it from
      POST is how one recipient files requests in another's name.
    * `status` / `fulfilled_at` - `RequestForHelp.clean()` requires a
      `fulfilled_at` exactly when the status is FULFILLED, mirrored by the
      `aid_request_fulfilled_requires_timestamp` DB constraint. Letting a form
      post a status is how that invariant gets bypassed. New rows default to
      OPEN with a null timestamp, which satisfies it.
    * `latitude` / `longitude` - a browser POST must not be able to plant a
      precise pin for a vulnerable person. Coordinates are supplied by a
      geocoder or an administrator, never by this form.
    """

    class Meta:
        model = RequestForHelp
        fields = (
            "title",
            "description",
            "urgency",
            "address_line",
            "city",
            "region",
            "postal_code",
            "country",
            "people_affected",
            "needed_by",
        )
        widgets = {
            # USE_TZ is on and TIME_ZONE defaults to UTC; a datetime-local input
            # submits a naive string, so the format has to be pinned explicitly
            # or Django raises on the naive value.
            "needed_by": forms.DateTimeInput(
                attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["needed_by"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["needed_by"].required = False
        # PositiveIntegerField permits 0; a request helping nobody is not one.
        self.fields["people_affected"].min_value = 1

    def clean_needed_by(self):
        needed_by = self.cleaned_data.get("needed_by")
        if needed_by and needed_by < timezone.now() - timezone.timedelta(minutes=5):
            raise forms.ValidationError(_("That time is already in the past."))
        return needed_by

    def clean_country(self) -> str:
        # ISO 3166-1 alpha-2, matching the model's default and max_length.
        return (self.cleaned_data.get("country") or "").strip().upper()

    def clean_title(self) -> str:
        return (self.cleaned_data.get("title") or "").strip()

    def clean_description(self) -> str:
        description = (self.cleaned_data.get("description") or "").strip()
        # An unactionable one-word request wastes a volunteer's trip.
        if len(description) < 20:
            raise forms.ValidationError(
                _("Please describe what is needed in at least 20 characters.")
            )
        return description


class RequestStatusUpdateForm(forms.Form):
    """The only path that may move a request's status from the UI."""

    status = forms.ChoiceField(
        choices=[
            (RequestStatus.OPEN, _("Reopen")),
            (RequestStatus.FULFILLED, _("Mark fulfilled")),
            (RequestStatus.CANCELLED, _("Cancel")),
        ]
    )


# ---------------------------------------------------------------------------
# Volunteer
# ---------------------------------------------------------------------------


class TaskCompletionForm(StyledFormMixin, forms.Form):
    """
    Logging a finished task.

    `hours_logged` and `notes` are both optional; zero hours is valid (the
    model allows 0 and the DB check is `>= 0`). The completion timestamp is set
    by the view, never posted - `VolunteerTask.clean()` and
    `aid_task_completed_requires_timestamp` both require it to be present.
    """

    hours_logged = forms.DecimalField(
        label=_("Hours spent"),
        min_value=Decimal("0"),
        max_digits=5,
        decimal_places=2,
        required=False,
    )
    notes = forms.CharField(
        label=_("Notes"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )


# ---------------------------------------------------------------------------
# Helpers used by the views
# ---------------------------------------------------------------------------


def new_idempotency_key() -> uuid.UUID:
    return uuid.uuid4()


def parse_choice(raw: str | None, allowed: list[str]) -> str | None:
    """Return `raw` if it is one of `allowed`, else None.

    Querystring filters go through here. An unvalidated `?status=` does not
    error - it silently returns everything, which reads as a bug rather than a
    bad parameter.
    """
    if raw in allowed:
        return raw
    return None


def parse_int(raw: str | None, *, default: int, minimum: int, maximum: int) -> int:
    """Clamp a querystring integer, falling back rather than raising on junk."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return min(max(value, minimum), maximum)

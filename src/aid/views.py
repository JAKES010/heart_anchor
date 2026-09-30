"""
Views for the donor, recipient and volunteer pages.

Two rules are enforced throughout this module and should stay that way:

**Authorisation is two questions, not one.** `RoleRequiredMixin` answers "is
this a donor?"; it does not answer "is this *their* donation?". Every view that
takes a primary key or a UUID therefore scopes its own lookup to
`request.user` as well. A role check alone is an IDOR.

**Views never settle a payment.** `Donation.status` moves to SUCCEEDED only in
a webhook that verifies the provider's signature. Nothing reachable from a
browser session may write it, because the browser is the untrusted party.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, FormView, ListView

from accounts.permissions import (
    DonorRequiredMixin,
    RecipientRequiredMixin,
    VerifiedRequiredMixin,
    VolunteerRequiredMixin,
)
from aid.forms import (
    DonationIntentForm,
    DonationTokenForm,
    RequestForHelpForm,
    RequestStatusUpdateForm,
    TaskCompletionForm,
    new_idempotency_key,
    parse_choice,
    parse_int,
)
from aid.geo import map_point
from aid.models import (
    Donation,
    DonationStatus,
    PaymentProvider,
    RequestForHelp,
    RequestStatus,
    Urgency,
    VolunteerTask,
    VolunteerTaskStatus,
)
from aid.payments import (
    PaymentConfigurationError,
    PaymentError,
    PaymentSignatureError,
    StripeCheckout,
    to_minor_units,
)
from notifications.matching import find_nearby_requests

logger = logging.getLogger(__name__)


# ===========================================================================
# Donor
# ===========================================================================


class DonorDashboardView(DonorRequiredMixin, ListView):
    """The donor's own giving history, plus the form to start a new gift."""

    template_name = "donor.html"
    context_object_name = "donations"
    paginate_by = 10

    def get_queryset(self):
        # Scoped to the signed-in donor, with the request join pulled in so the
        # history list does not issue one query per row.
        return (
            Donation.objects.filter(donor=self.request.user)
            .select_related("request")
            .order_by("-created_at")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["form"] = DonationIntentForm(
            initial={
                "idempotency_key": new_idempotency_key(),
                "currency": settings.SUPPORTED_CURRENCIES[0],
                "amount": "25.00",
            }
        )
        # Totals over the donor's own rows only, and only settled ones count
        # toward "given" - a PENDING pledge is not money.
        settled = Donation.objects.filter(
            donor=self.request.user, status=DonationStatus.SUCCEEDED
        )
        context["total_given"] = settled.aggregate(total=Sum("amount"))["total"] or 0
        context["gift_count"] = settled.count()
        context["pending_count"] = Donation.objects.filter(
            donor=self.request.user, status=DonationStatus.PENDING
        ).count()
        context["supported_currencies"] = settings.SUPPORTED_CURRENCIES
        context["min_amount"] = settings.DONATION_MIN_AMOUNT
        context["max_amount"] = settings.DONATION_MAX_AMOUNT
        context["can_donate"] = self.request.user.is_verified
        return context


class DonationCreateView(DonorRequiredMixin, VerifiedRequiredMixin, FormView):
    """
    Record a donor's intent to give, then hand off to the provider.

    The row is created PENDING and stays that way. This view is deliberately
    unable to mark a donation successful - see the module docstring.
    """

    form_class = DonationIntentForm
    template_name = "donor.html"

    def form_valid(self, form):
        key = form.cleaned_data["idempotency_key"]
        donation, created = Donation.objects.get_or_create(
            idempotency_key=key,
            defaults={
                "donor": self.request.user,
                "amount": form.cleaned_data["amount"],
                "currency": form.cleaned_data["currency"],
                "provider": form.cleaned_data["provider"],
                "request": form.cleaned_data["request"],
                "status": DonationStatus.PENDING,
            },
        )

        # The key round-trips through the browser, so a donor can submit one
        # they did not generate. Without this check, knowing a UUID would be
        # enough to take over someone else's pending donation.
        if not created and donation.donor_id != self.request.user.pk:
            logger.warning(
                "Donor %s submitted an idempotency key owned by another account.",
                self.request.user.pk,
            )
            raise PermissionDenied

        if not created:
            messages.info(
                self.request,
                _("That pledge was already recorded - continuing where you left off."),
            )

        return redirect("aid:donation-checkout", key=donation.idempotency_key)


class DonationCheckoutView(DonorRequiredMixin, DetailView):
    """
    The provider handoff / status screen.

    Scoped by UUID *and* donor: another donor's key 404s rather than 403s, so
    the response does not confirm that the donation exists.
    """

    template_name = "donor_checkout.html"
    context_object_name = "donation"

    def get_object(self, queryset=None):
        return get_object_or_404(
            Donation,
            idempotency_key=self.kwargs["key"],
            donor=self.request.user,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["token_form"] = DonationTokenForm()
        # Passed to the provider's client SDK so *their* side also dedupes a
        # resubmitted intent.
        context["idempotency_key"] = self.object.idempotency_key
        context["is_pending"] = self.object.status == DonationStatus.PENDING
        # Only offer the Stripe button when Stripe is both the chosen provider
        # and actually configured, so the page cannot present an action that is
        # guaranteed to fail.
        context["stripe_ready"] = (
            self.object.provider == PaymentProvider.STRIPE
            and bool(settings.STRIPE_SECRET_KEY and settings.PAYMENT_WEBHOOK_SECRET)
        )
        return context


class DonationAttachTokenView(DonorRequiredMixin, View):
    """
    Accept the opaque token the provider's client SDK hands back.

    This is the integration seam. It records the token and stops - no charge is
    confirmed here, and `status` is untouched. In a real deployment the
    provider is then polled or webhooked, and only a signature-verified webhook
    may move the row to SUCCEEDED.

    Kept separate from the status screen (and POST-only) so that viewing a
    donation can never mutate it.
    """

    def post(self, request, key):
        donation = get_object_or_404(
            Donation, idempotency_key=key, donor=request.user
        )
        if donation.status != DonationStatus.PENDING:
            messages.info(request, _("This pledge has already been processed."))
            return redirect("aid:donation-checkout", key=donation.idempotency_key)

        form = DonationTokenForm(request.POST)
        if not form.is_valid():
            messages.error(
                request, _("The payment provider did not return a usable token.")
            )
            return redirect("aid:donation-checkout", key=donation.idempotency_key)

        donation.payment_token = form.cleaned_data["payment_token"]
        # Note which fields are written: status is deliberately absent.
        donation.save(update_fields=["payment_token", "updated_at"])

        # The token is never logged. Log the row, not the credential.
        logger.info("Recorded provider token for donation %s.", donation.pk)
        messages.success(
            request,
            _("Payment details received. Your gift is pending confirmation from %(provider)s.")
            % {"provider": donation.get_provider_display()},
        )
        return redirect("aid:donation-checkout", key=donation.idempotency_key)


class StripeCheckoutSessionView(DonorRequiredMixin, VerifiedRequiredMixin, View):
    """
    Open a hosted Stripe Checkout Session for one PENDING donation.

    POST-only, and scoped to the signed-in donor: a UUID is not a capability,
    so another donor's key 404s rather than handing them a checkout page for
    someone else's gift.
    """

    def post(self, request, key):
        donation = get_object_or_404(Donation, idempotency_key=key, donor=request.user)

        if donation.status != DonationStatus.PENDING:
            messages.info(request, _("This pledge has already been processed."))
            return redirect("aid:donation-checkout", key=donation.idempotency_key)

        # The row may predate a change to the configured bounds, so re-check it
        # rather than trusting that it was valid when it was written.
        in_bounds = (
            settings.DONATION_MIN_AMOUNT
            <= donation.amount
            <= settings.DONATION_MAX_AMOUNT
        )
        if not in_bounds or donation.currency.upper() not in settings.SUPPORTED_CURRENCIES:
            logger.warning(
                "Refused a checkout session for donation %s: amount or currency "
                "is outside the configured bounds.",
                donation.pk,
            )
            messages.error(request, _("That amount or currency is no longer accepted."))
            return redirect("aid:donation-checkout", key=donation.idempotency_key)

        back = request.build_absolute_uri(
            reverse("aid:donation-checkout", kwargs={"key": donation.idempotency_key})
        )

        try:
            session = StripeCheckout.from_settings().create_checkout_session(
                donation, success_url=back, cancel_url=back
            )
        except PaymentError:
            # Logged with a traceback for the operator; the donor gets a
            # sentence, not a stack. Nothing has been charged at this point.
            logger.exception("Could not open a Stripe session for donation %s.", donation.pk)
            messages.error(
                request,
                _(
                    "We could not reach the payment provider, so nothing has been "
                    "charged. Please try again."
                ),
            )
            return redirect("aid:donation-checkout", key=donation.idempotency_key)

        # The session id is a reference, not a credential: useless without the
        # secret key. Status is deliberately not written here.
        donation.payment_token = session.id
        donation.save(update_fields=["payment_token", "updated_at"])
        return redirect(session.url)


# Events that mean "the money moved". Anything else is acknowledged and ignored.
SETTLEMENT_EVENTS = frozenset(
    {"checkout.session.completed", "checkout.session.async_payment_succeeded"}
)


def _settle_donation(donation, session, payment_intent: str) -> bool:
    """
    Move one donation to SUCCEEDED inside a transaction.

    Returns True if this call performed the transition, False if the donation
    had already been settled - a redelivered event is a no-op, not an error.
    """
    expected = to_minor_units(donation.amount, donation.currency)
    reported = session.get("amount_total")
    currency = (session.get("currency") or "").upper()

    # The payload's numbers are never allowed to define ours; they are only
    # allowed to agree with them.
    if reported != expected or currency != donation.currency.upper():
        raise PaymentError(
            f"Stripe reported {reported} {currency} for donation {donation.pk}, which "
            f"does not match the {expected} {donation.currency.upper()} on record."
        )

    now = timezone.now()
    with transaction.atomic():
        # The conditional UPDATE is the entire concurrency story. The WHERE
        # clause is evaluated by the database, so two deliveries racing each
        # other cannot both match it, and a rowcount of 0 says someone else
        # already settled this donation. That is why there is no
        # select_for_update() here - the update is its own lock, and it works
        # on SQLite, which ignores row locks entirely.
        updated = Donation.objects.filter(
            pk=donation.pk, status=DonationStatus.PENDING
        ).update(
            status=DonationStatus.SUCCEEDED,
            completed_at=now,
            provider_reference=payment_intent or None,
            updated_at=now,
        )
    return updated == 1


@csrf_exempt
@require_POST
def stripe_webhook(request):
    """
    Receive a Stripe webhook and settle the donation it refers to.

    This is the only code path in the project that may write SUCCEEDED. The
    browser is the untrusted party, so nothing reachable from a session may do
    it - see the module docstring.

    `csrf_exempt` is correct here, and is safe *only* because of the signature
    check below. Stripe cannot carry a CSRF token, so a CSRF check on this
    endpoint would reject every legitimate delivery while doing nothing about a
    forged one. The HMAC is the authentication.
    """
    # request.body, not request.POST: reading POST re-serialises the form data
    # and the bytes no longer match the signature. This is the single most
    # common cause of "signature did not verify".
    payload = request.body
    signature = request.headers.get("Stripe-Signature")

    checkout = StripeCheckout.from_settings()
    try:
        event = checkout.construct_event(payload, signature)
    except PaymentConfigurationError:
        # Fail closed and loudly. An unset secret must never mean "skip the
        # check".
        logger.error("Stripe webhook received but PAYMENT_WEBHOOK_SECRET is unset.")
        return HttpResponse(status=503)
    except PaymentSignatureError as exc:
        logger.warning("Rejected a Stripe webhook: %s", exc)
        return HttpResponse(status=400)

    event_type = event["type"]
    event_id = event["id"]
    if event_type not in SETTLEMENT_EVENTS:
        return HttpResponse(status=200)

    # stripe-python v15's StripeObject is no longer a dict subclass - `.get()`
    # raises rather than returning None - so convert once here and work with
    # plain dicts from this point on.
    session = event.to_dict()["data"]["object"]
    metadata = session.get("metadata") or {}
    reference = session.get("client_reference_id") or metadata.get("donation_key")

    if not reference:
        logger.warning("Stripe event %s carried no donation reference.", event_id)
        return HttpResponse(status=200)

    try:
        donation = Donation.objects.get(idempotency_key=reference)
    except (Donation.DoesNotExist, ValidationError, ValueError):
        # This will never become known, so asking Stripe to retry is pointless.
        logger.error("Stripe event %s references unknown donation %r.", event_id, reference)
        return HttpResponse(status=200)

    if session.get("payment_status") != "paid":
        logger.info(
            "Ignoring %s for donation %s: payment_status is %r.",
            event_type,
            donation.pk,
            session.get("payment_status"),
        )
        return HttpResponse(status=200)

    payment_intent = session.get("payment_intent") or ""

    try:
        settled = _settle_donation(donation, session, payment_intent)
    except PaymentError as exc:
        # A mismatch will not resolve itself on a retry, so this is logged for
        # a human and acknowledged - retrying would only bury it in noise and
        # risk Stripe disabling the endpoint.
        logger.error("Refused to settle donation %s: %s", donation.pk, exc)
        return HttpResponse(status=200)

    if settled:
        logger.info("Settled donation %s from Stripe event %s.", donation.pk, event_id)
    else:
        # Already applied. 200 so Stripe stops redelivering.
        logger.info("Stripe event %s was already applied to donation %s.", event_id, donation.pk)

    return HttpResponse(status=200)


# ===========================================================================
# Recipient
# ===========================================================================


def _filtered_requests(request):
    """The recipient's own requests, narrowed by the validated querystring."""
    queryset = (
        RequestForHelp.objects.filter(requester=request.user)
        # Annotated so the template's "alerts sent" figure does not cost one
        # query per row.
        .annotate(alert_count=Count("notifications"))
        .order_by("-created_at")
    )

    status = parse_choice(request.GET.get("status"), RequestStatus.values)
    if status:
        queryset = queryset.filter(status=status)

    urgency = parse_choice(request.GET.get("urgency"), Urgency.values)
    if urgency:
        queryset = queryset.filter(urgency=urgency)

    query = (request.GET.get("q") or "").strip()
    if query:
        queryset = queryset.filter(
            Q(title__icontains=query) | Q(description__icontains=query)
        )

    return queryset


def board_context(request, *, form):
    """
    Everything `recipient.html` needs.

    Shared by the board and the create view so that a request rejected by
    validation re-renders the whole page - list, filters and counters included
    - rather than a bare form with the surrounding page missing.
    """
    paginator = Paginator(_filtered_requests(request), 10)
    page = paginator.get_page(request.GET.get("page"))
    mine = RequestForHelp.objects.filter(requester=request.user)

    return {
        "form": form,
        "requests": page.object_list,
        "page_obj": page,
        "paginator": paginator,
        "is_paginated": page.has_other_pages(),
        "status_choices": RequestStatus.choices,
        "urgency_choices": Urgency.choices,
        "active_status": request.GET.get("status", ""),
        "active_urgency": request.GET.get("urgency", ""),
        "search_query": request.GET.get("q", ""),
        "open_count": mine.filter(
            status__in=[RequestStatus.OPEN, RequestStatus.IN_PROGRESS]
        ).count(),
        "fulfilled_count": mine.filter(status=RequestStatus.FULFILLED).count(),
        "max_open_requests": settings.MAX_OPEN_REQUESTS,
    }


class RequestBoardView(RecipientRequiredMixin, View):
    """
    A recipient's own requests.

    Deliberately not a public board. A browsable list of open requests with
    locations is a directory of people in crisis, so this view shows a
    recipient only their own rows.
    """

    template_name = "recipient.html"

    def get(self, request):
        return render(
            request, self.template_name, board_context(request, form=RequestForHelpForm())
        )


class RequestCreateView(RecipientRequiredMixin, VerifiedRequiredMixin, View):
    """
    Post a request for help.

    Saving a HIGH or CRITICAL request fires the `post_save` receiver in
    `notifications.signals`, which messages every nearby opted-in volunteer.
    That is why verification is required here and why the open-request count is
    capped: each one of these costs real money and real people's attention.
    """

    template_name = "recipient.html"

    def post(self, request):
        form = RequestForHelpForm(request.POST)

        if not form.is_valid():
            return render(request, self.template_name, board_context(request, form=form))

        open_count = RequestForHelp.objects.filter(
            requester=request.user,
            status__in=[RequestStatus.OPEN, RequestStatus.IN_PROGRESS],
        ).count()
        if open_count >= settings.MAX_OPEN_REQUESTS:
            form.add_error(
                None,
                _(
                    "You already have %(count)s open requests. Close one before "
                    "posting another."
                )
                % {"count": open_count},
            )
            return render(request, self.template_name, board_context(request, form=form))

        # `requester` comes from the session, never from POST - that is how one
        # recipient would otherwise file requests in another's name.
        help_request = form.save(commit=False)
        help_request.requester = request.user
        help_request.save()

        if help_request.urgency in getattr(settings, "ALERT_ON_URGENCIES", []):
            messages.success(
                request, _("Posted. Nearby volunteers are being alerted now.")
            )
        else:
            messages.success(request, _("Posted to the board."))

        # Redirect after POST so a refresh does not repost the form.
        return redirect("aid:request-board")


class RequestStatusUpdateView(RecipientRequiredMixin, View):
    """
    POST-only status transition, scoped to the recipient's own request.

    This is the only UI path that writes `status`, and it maintains the
    timestamp invariant that `RequestForHelp.clean()` and the
    `aid_request_fulfilled_requires_timestamp` constraint both require.
    """

    def post(self, request, pk):
        help_request = get_object_or_404(RequestForHelp, pk=pk, requester=request.user)
        form = RequestStatusUpdateForm(request.POST)
        if not form.is_valid():
            messages.error(request, _("That status change was not understood."))
            return redirect("aid:request-board")

        new_status = form.cleaned_data["status"]
        help_request.status = new_status
        if new_status == RequestStatus.FULFILLED:
            help_request.fulfilled_at = timezone.now()
        else:
            # Leaving FULFILLED must clear the timestamp, or the inverse
            # constraint ("only a fulfilled request may have a time") trips.
            help_request.fulfilled_at = None

        try:
            help_request.full_clean()
        except ValidationError:
            messages.error(request, _("That status change is not allowed."))
            return redirect("aid:request-board")

        help_request.save(update_fields=["status", "fulfilled_at", "updated_at"])
        messages.success(request, _("Request updated."))
        return redirect("aid:request-board")


# ===========================================================================
# Volunteer
# ===========================================================================


class VolunteerTaskCenterView(VolunteerRequiredMixin, ListView):
    """
    Two lists: the volunteer's claimed work, and open work near them.

    The nearby list reuses `find_nearby_requests`, which inherits the matching
    module's rule of never falling back to "everyone" - a volunteer with no
    usable location sees an empty list, not a national map.
    """

    template_name = "volunteer.html"
    context_object_name = "my_tasks"
    paginate_by = 10

    def get_queryset(self):
        return (
            VolunteerTask.objects.filter(volunteer=self.request.user)
            .exclude(status=VolunteerTaskStatus.CANCELLED)
            .select_related("request")
            .order_by("scheduled_for", "-created_at")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        radius = parse_int(
            self.request.GET.get("radius"),
            default=settings.ALERT_RADIUS_KM,
            minimum=1,
            maximum=settings.ALERT_RADIUS_KM,
        )
        urgency = parse_choice(self.request.GET.get("urgency"), Urgency.values)

        nearby = find_nearby_requests(self.request.user, radius_km=radius)
        if urgency:
            nearby = [(req, dist) for req, dist in nearby if req.urgency == urgency]

        # One query for every open, unclaimed task on the matched requests,
        # grouped in Python. Fetching `request.volunteer_tasks` per row in the
        # template would be an N+1.
        request_ids = [req.pk for req, _ in nearby]
        open_tasks: dict[int, list[VolunteerTask]] = {}
        for task in (
            VolunteerTask.objects.filter(
                request_id__in=request_ids,
                status=VolunteerTaskStatus.OPEN,
                volunteer__isnull=True,
            )
            .select_related("request")
            .order_by("scheduled_for")
        ):
            open_tasks.setdefault(task.request_id, []).append(task)

        nearby_rows = [
            {
                "request": req,
                "distance_km": dist,
                "open_tasks": open_tasks.get(req.pk, []),
                # Fuzzed here, before the value reaches template context.
                "point": map_point(
                    pk=req.pk,
                    kind="request",
                    title=req.title,
                    city=req.city,
                    urgency=req.get_urgency_display(),
                    latitude=req.latitude,
                    longitude=req.longitude,
                    distance_km=dist,
                ),
            }
            for req, dist in nearby
        ]

        paginator = Paginator(nearby_rows, 10)
        # `npage`, not `page`: ListView already uses `?page=` for the claimed
        # tasks list, and sharing the parameter would paginate one list twice.
        context["nearby_page"] = paginator.get_page(self.request.GET.get("npage"))
        # json_script escapes this for safe embedding; the map config is read
        # from a <script type="application/json"> tag, not interpolated.
        context["map_points"] = [row["point"] for row in nearby_rows if row["point"]]
        context["radius_km"] = radius
        context["max_radius_km"] = settings.ALERT_RADIUS_KM
        context["urgency_choices"] = Urgency.choices
        context["active_urgency"] = urgency or ""
        context["claimed_count"] = VolunteerTask.objects.filter(
            volunteer=self.request.user,
            status__in=[VolunteerTaskStatus.ASSIGNED, VolunteerTaskStatus.IN_PROGRESS],
        ).count()
        context["completed_count"] = VolunteerTask.objects.filter(
            volunteer=self.request.user, status=VolunteerTaskStatus.COMPLETED
        ).count()
        return context


class VolunteerTaskClaimView(VolunteerRequiredMixin, View):
    """
    Claim an open task. POST only.

    The claim is a single conditional UPDATE, which is atomic in the database
    and therefore safe against two volunteers racing for one task without
    relying on row locking (SQLite, the development backend, does not implement
    `SELECT ... FOR UPDATE`). If the filter matches nothing, somebody else won
    the race.

    Claiming is also the privacy boundary: the request's street address is only
    revealed once this succeeds.
    """

    def post(self, request, pk):
        claimed = VolunteerTask.objects.filter(
            pk=pk,
            status=VolunteerTaskStatus.OPEN,
            volunteer__isnull=True,
        ).update(
            volunteer=request.user,
            status=VolunteerTaskStatus.ASSIGNED,
            updated_at=timezone.now(),
        )

        if not claimed:
            messages.warning(
                request, _("That task was already taken. Here are the others.")
            )
        else:
            messages.success(request, _("Task claimed - the address is now visible."))
        return redirect("aid:volunteer-task-center")


class VolunteerTaskCompleteView(VolunteerRequiredMixin, View):
    """Mark the volunteer's own task finished, recording when it completed."""

    def post(self, request, pk):
        task = get_object_or_404(VolunteerTask, pk=pk, volunteer=request.user)
        form = TaskCompletionForm(request.POST)

        if not form.is_valid():
            messages.error(request, _("Please check the hours you entered."))
            return redirect("aid:volunteer-task-center")

        task.status = VolunteerTaskStatus.COMPLETED
        # Mandatory: VolunteerTask.clean() and the
        # aid_task_completed_requires_timestamp constraint both require it.
        task.completed_at = timezone.now()
        task.hours_logged = form.cleaned_data.get("hours_logged")
        if form.cleaned_data.get("notes"):
            task.notes = form.cleaned_data["notes"]

        task.full_clean()
        task.save(
            update_fields=[
                "status",
                "completed_at",
                "hours_logged",
                "notes",
                "updated_at",
            ]
        )
        messages.success(request, _("Thank you - task marked complete."))
        return redirect("aid:volunteer-task-center")

"""
Project-level views.

`LandingView` lives here rather than in `aid` because it aggregates across
apps - requests from `aid`, accounts from `accounts`, money from `aid.Donation`.
A page that reads from three apps belongs to none of them.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db.models import Count, Sum
from django.views.generic import TemplateView

from accounts.models import Role
from aid.models import Donation, DonationStatus, RequestForHelp, RequestStatus


class LandingView(TemplateView):
    """
    The public Project Vision page.

    Shows **counts only**. A public page listing open requests with their
    locations would be a browsable map of where vulnerable people are, so the
    numbers here are deliberately aggregate and the individual rows stay behind
    authentication and role checks.
    """

    template_name = "home.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        requests = RequestForHelp.objects.all()
        context["open_request_count"] = requests.filter(
            status__in=[RequestStatus.OPEN, RequestStatus.IN_PROGRESS]
        ).count()
        context["fulfilled_count"] = requests.filter(
            status=RequestStatus.FULFILLED
        ).count()

        context["volunteer_count"] = (
            get_user_model()
            .objects.filter(role=Role.VOLUNTEER, is_active=True)
            .count()
        )

        # Restricted to one currency: summing mixed ISO codes would produce a
        # meaningless number. The template labels it as USD.
        context["funds_raised"] = (
            Donation.objects.filter(
                status=DonationStatus.SUCCEEDED, currency="USD"
            ).aggregate(total=Sum("amount"))["total"]
            or 0
        )
        context["city_count"] = (
            requests.exclude(city="")
            .values("city")
            .annotate(n=Count("id"))
            .count()
        )

        # The four roles, as the page's central callouts.
        context["pillars"] = [
            {
                "role": Role.RECIPIENT,
                "title": "Ask",
                "blurb": "Post what you need. A neighbour, not a charity queue.",
            },
            {
                "role": Role.DONOR,
                "title": "Give",
                "blurb": "Fund a specific request, or the general fund. No card data ever touches us.",
            },
            {
                "role": Role.VOLUNTEER,
                "title": "Show up",
                "blurb": "Get alerted when someone nearby needs a hand, then claim the task.",
            },
            {
                "role": Role.ADMIN,
                "title": "Steward",
                "blurb": "Keep the ledger honest and the alerts consented.",
            },
        ]
        return context

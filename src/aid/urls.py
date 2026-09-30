"""URLs for the aid app: the donor, recipient and volunteer pages."""

from django.urls import path

from aid import views

app_name = "aid"

urlpatterns = [
    # -- Donor -------------------------------------------------------------
    path("donor/", views.DonorDashboardView.as_view(), name="donor-dashboard"),
    path("donor/donate/", views.DonationCreateView.as_view(), name="donation-create"),
    path(
        "donor/donate/<uuid:key>/",
        views.DonationCheckoutView.as_view(),
        name="donation-checkout",
    ),
    path(
        "donor/donate/<uuid:key>/token/",
        views.DonationAttachTokenView.as_view(),
        name="donation-token",
    ),
    path(
        "donor/donate/<uuid:key>/pay/",
        views.StripeCheckoutSessionView.as_view(),
        name="donation-stripe-session",
    ),
    # -- Webhooks ----------------------------------------------------------
    # Public by necessity: Stripe is not a logged-in user and carries no CSRF
    # token. It is authenticated by HMAC signature instead - see
    # views.stripe_webhook, which is the only path that may settle a donation.
    path("webhooks/stripe/", views.stripe_webhook, name="stripe-webhook"),
    # -- Recipient ---------------------------------------------------------
    path("requests/", views.RequestBoardView.as_view(), name="request-board"),
    path("requests/new/", views.RequestCreateView.as_view(), name="request-create"),
    path(
        "requests/<int:pk>/status/",
        views.RequestStatusUpdateView.as_view(),
        name="request-status",
    ),
    # -- Volunteer ---------------------------------------------------------
    path(
        "volunteer/",
        views.VolunteerTaskCenterView.as_view(),
        name="volunteer-task-center",
    ),
    path(
        "tasks/<int:pk>/claim/",
        views.VolunteerTaskClaimView.as_view(),
        name="task-claim",
    ),
    path(
        "tasks/<int:pk>/complete/",
        views.VolunteerTaskCompleteView.as_view(),
        name="task-complete",
    ),
]

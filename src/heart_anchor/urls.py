"""URL configuration for HeartAnchor."""

from django.contrib import admin
from django.urls import include, path

from heart_anchor.views import LandingView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/", include("accounts.urls")),
    path("", include("aid.urls")),
    path("", LandingView.as_view(), name="home"),
]

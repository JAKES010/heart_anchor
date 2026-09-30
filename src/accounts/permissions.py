"""
Reusable access-control primitives built on `accounts.Role`.

Views declare what they need; the mixin/decorator enforces it. Keeping the
check in one place means a role change is a one-line edit here, not a hunt
through every view.
"""

from __future__ import annotations

from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseForbidden

from accounts.models import Role


def has_any_role(user, roles) -> bool:
    """True if `user` is authenticated, active and holds one of `roles`."""
    return bool(
        user
        and user.is_authenticated
        and user.is_active
        and user.role in set(roles)
    )


class RoleRequiredMixin:
    """
    Class-based view mixin.

    Set `allowed_roles` on the view. Anonymous users are sent to the login
    page; authenticated users with the wrong role get a 403.
    """

    allowed_roles: tuple[str, ...] = ()
    # Superusers pass every role check - they are the break-glass path.
    allow_superuser: bool = True

    def dispatch(self, request, *args, **kwargs):
        user = request.user

        if not user.is_authenticated:
            return redirect_to_login(request.get_full_path())

        if self.allow_superuser and user.is_superuser:
            return super().dispatch(request, *args, **kwargs)

        if not has_any_role(user, self.allowed_roles):
            return HttpResponseForbidden("You do not have access to this resource.")

        return super().dispatch(request, *args, **kwargs)


class VerifiedRequiredMixin:
    """
    Require `User.is_verified` in addition to any role check.

    This is a separate axis from `Role`, so it is a separate mixin: a role says
    what you are, verification says whether you have proved control of your
    account. It matters most on request creation, because posting a CRITICAL
    request sends real SMS to real phones - an unverified account is otherwise
    an amplification vector.

    Put this *after* a `RoleRequiredMixin` in the MRO, so an anonymous user
    gets a login redirect rather than a 403.
    """

    def dispatch(self, request, *args, **kwargs):
        if not (request.user.is_authenticated and request.user.is_verified):
            raise PermissionDenied(
                "Verify your account before performing this action."
            )
        return super().dispatch(request, *args, **kwargs)


def role_required(*roles: str):
    """Function-view equivalent of `RoleRequiredMixin`."""

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            user = request.user
            if not user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            if not (user.is_superuser or has_any_role(user, roles)):
                raise PermissionDenied
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator


# Convenience subclasses for the common cases.
class DonorRequiredMixin(RoleRequiredMixin):
    allowed_roles = (Role.DONOR,)


class RecipientRequiredMixin(RoleRequiredMixin):
    allowed_roles = (Role.RECIPIENT,)


class VolunteerRequiredMixin(RoleRequiredMixin):
    allowed_roles = (Role.VOLUNTEER,)


class AdminRequiredMixin(RoleRequiredMixin):
    allowed_roles = (Role.ADMIN,)

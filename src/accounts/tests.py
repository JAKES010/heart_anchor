from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.views import View as DjangoView

from accounts.models import Role
from accounts.permissions import RoleRequiredMixin, has_any_role

User = get_user_model()


class VolunteerOnlyView(RoleRequiredMixin, DjangoView):
    """Minimal concrete view used to exercise the mixin through a real MRO."""

    allowed_roles = (Role.VOLUNTEER,)

    def get(self, request, *args, **kwargs):
        return HttpResponse("ok")


class UserManagerTests(TestCase):
    def test_superuser_is_forced_to_admin_role(self):
        user = User.objects.create_superuser(
            username="root", email="root@example.com", password="pw-for-tests-123"
        )
        self.assertEqual(user.role, Role.ADMIN)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_verified)

    def test_superuser_cannot_be_created_with_another_role(self):
        with self.assertRaises(ValueError):
            User.objects.create_superuser(
                username="root2",
                email="root2@example.com",
                password="pw-for-tests-123",
                role=Role.DONOR,
            )


class UserModelTests(TestCase):
    def test_role_predicates(self):
        donor = User.objects.create_user("d", email="d@example.com", role=Role.DONOR)
        self.assertTrue(donor.is_donor)
        self.assertFalse(donor.is_volunteer)

    def test_admin_role_grants_staff_on_save(self):
        user = User.objects.create_user("a", email="a@example.com", role=Role.ADMIN)
        self.assertTrue(user.is_staff)

    def test_email_is_normalised(self):
        user = User.objects.create_user("e", email="MiXeD@Example.COM")
        self.assertEqual(user.email, "mixed@example.com")

    def test_email_must_be_unique(self):
        User.objects.create_user("u1", email="same@example.com")
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user("u2", email="same@example.com")

    def test_database_rejects_unknown_role(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user("bad", email="bad@example.com", role="WIZARD")


class HasAnyRoleTests(TestCase):
    def test_inactive_user_is_rejected(self):
        user = User.objects.create_user(
            "x", email="x@example.com", role=Role.DONOR, is_active=False
        )
        self.assertFalse(has_any_role(user, (Role.DONOR,)))

    def test_anonymous_user_is_rejected(self):
        class Anon:
            is_authenticated = False
            is_active = True
            role = Role.DONOR

        self.assertFalse(has_any_role(Anon(), (Role.DONOR,)))


class RoleRequiredMixinTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_wrong_role_is_forbidden(self):
        request = self.factory.get("/task/")
        request.user = User.objects.create_user(
            "d", email="donor@example.com", role=Role.DONOR
        )
        self.assertEqual(VolunteerOnlyView().dispatch(request).status_code, 403)

    def test_matching_role_is_allowed(self):
        request = self.factory.get("/task/")
        request.user = User.objects.create_user(
            "v", email="vol@example.com", role=Role.VOLUNTEER
        )
        self.assertEqual(VolunteerOnlyView().dispatch(request).status_code, 200)

    def test_anonymous_user_is_redirected_to_login(self):
        request = self.factory.get("/task/")
        request.user = AnonymousUser()
        response = VolunteerOnlyView().dispatch(request)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])

    def test_superuser_bypasses_role_check(self):
        request = self.factory.get("/task/")
        request.user = User.objects.create_superuser(
            "root", email="root3@example.com", password="pw-for-tests-123"
        )
        self.assertEqual(VolunteerOnlyView().dispatch(request).status_code, 200)

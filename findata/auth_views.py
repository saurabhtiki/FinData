"""Optional login pages for a standalone FinData site (Phase 35).

A host that has its own login (e.g. CoinErp) ignores this file. A standalone site switches it on:
    urls.py:     path("accounts/", include("findata.auth_urls")),
    settings.py: LOGIN_URL = "findata_auth:login"
                 MIDDLEWARE += ["django.contrib.auth.middleware.LoginRequiredMiddleware"]
Users are added in Django admin (/admin/): tick "Staff status" for managers.
"""

import logging

from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.urls import reverse_lazy

from . import conf

logger = logging.getLogger(__name__)


class _FrameMixin:
    """Hands the page the host's frame (FINDATA["BASE_TEMPLATE"]), like every FinData page."""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["base_template"] = conf.get("BASE_TEMPLATE")
        return context


class LoginView(_FrameMixin, auth_views.LoginView):
    template_name = "findata/login.html"
    redirect_authenticated_user = True

    def form_invalid(self, form):
        logger.warning("Login failed for user name %r", form.data.get("username", ""))
        return super().form_invalid(form)


class LogoutView(auth_views.LogoutView):
    """Log out by POST only (Django's rule), then back to the login page."""

    next_page = reverse_lazy("findata_auth:login")

    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        messages.info(request, "You are logged out.")
        return response


class PasswordChangeView(_FrameMixin, auth_views.PasswordChangeView):
    template_name = "findata/password_change.html"
    success_url = reverse_lazy("findata:datasets")

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, "Your password is changed.")
        return response

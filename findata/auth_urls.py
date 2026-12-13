"""Optional login / logout / change-password pages. See findata/auth_views.py to switch them on."""

from django.urls import path

from . import auth_views

app_name = "findata_auth"

urlpatterns = [
    path("login/", auth_views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("password/", auth_views.PasswordChangeView.as_view(), name="password_change"),
]

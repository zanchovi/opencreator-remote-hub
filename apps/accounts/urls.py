from django.urls import path

from apps.accounts import views

app_name = "accounts"
urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("logout-everywhere/", views.logout_everywhere, name="logout_everywhere"),
    path("signup/", views.signup_view, name="signup"),
    path("invite/<str:token>/", views.signup_view, name="invite"),  # site invite link (same page as ?invite=)
    path("verify/", views.verify_pending, name="verify_pending"),
    path("verify/<str:token>/", views.verify_view, name="verify"),
    path("password/reset/", views.PasswordResetView.as_view(), name="password_reset"),
    path("password/reset/sent/", views.PasswordResetDoneView.as_view(), name="password_reset_done"),
    path("reset/<uidb64>/<token>/", views.PasswordResetConfirmView.as_view(), name="password_reset_confirm"),
    path("password/reset/done/", views.PasswordResetCompleteView.as_view(), name="password_reset_complete"),
    path("password/change/", views.PasswordChangeView.as_view(), name="password_change"),
    path("settings/", views.settings_view, name="settings"),
    path("setup/<str:token>/", views.setup_view, name="setup"),
]

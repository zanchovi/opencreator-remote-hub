from django import forms
from django.conf import settings
from django.contrib.auth import password_validation
from django.contrib.auth.forms import PasswordChangeForm as DjangoPasswordChangeForm
from django.contrib.auth.forms import PasswordResetForm as DjangoPasswordResetForm
from django.contrib.auth.forms import SetPasswordForm as DjangoSetPasswordForm
from django.urls import reverse
from django.utils.html import format_html

from apps.accounts.models import User
from apps.core import email as core_email

MAX_PASSWORD_LEN = 4096
PASSWORD_HELP = "At least 10 characters. A few random words work well."
# Plain wording for the password validators' messages (Django's defaults are stiff and use curly quotes).
PASSWORD_PROBLEMS = {
    "password_too_short": "That password is too short. Use at least 10 characters.",
    "password_too_common": "That password is too common. Try a few random words instead.",
    "password_entirely_numeric": "That password is only numbers. Add some letters or words.",
    "password_too_similar": "That password is too close to your email or name. Make it more different.",
}


def friendly_password_errors(error: forms.ValidationError) -> list[forms.ValidationError]:
    return [forms.ValidationError(PASSWORD_PROBLEMS.get(e.code, e.message), code=e.code) for e in error.error_list]


class LoginForm(forms.Form):
    # Named "username" so django-axes keys lockouts on it (AXES_USERNAME_FORM_FIELD).
    username = forms.CharField(
        label="Email",
        max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "email", "autofocus": True, "autocapitalize": "none"}),
    )
    password = forms.CharField(
        label="Password", max_length=MAX_PASSWORD_LEN, strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )

    def clean_username(self):
        return self.cleaned_data["username"].strip().lower()


class NewPasswordMixin(forms.Form):
    """Two password fields checked against Django's validators (min length 10, common, similar to email)."""

    password1 = forms.CharField(
        label="Password", max_length=MAX_PASSWORD_LEN, strip=False,
        help_text=PASSWORD_HELP,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    password2 = forms.CharField(
        label="Password again", max_length=MAX_PASSWORD_LEN, strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("password1"), data.get("password2")
        if p1 and p2 and p1 != p2:
            self.add_error("password2", "The two passwords don't match.")
        elif p1:
            probe = User(email=data.get("email", ""), display_name=data.get("display_name", ""))
            try:
                password_validation.validate_password(p1, probe)
            except forms.ValidationError as e:
                self.add_error("password1", friendly_password_errors(e))
        return data


class SignupForm(NewPasswordMixin):
    email = forms.EmailField(
        label="Email", max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "email", "autofocus": True, "autocapitalize": "none"}),
    )
    display_name = forms.CharField(
        label="Your name", max_length=80, required=False, help_text="Shown to people you share printers with.",
        widget=forms.TextInput(attrs={"autocomplete": "name"}),
    )
    field_order = ["email", "display_name", "password1", "password2"]

    def __init__(self, *args, bound_email="", **kwargs):
        super().__init__(*args, **kwargs)
        if bound_email:
            # The invite names this address: show it, don't let people mistype it. The server still checks it.
            email = self.fields["email"]
            email.initial = bound_email
            email.widget.attrs.update({"readonly": True, "autofocus": False})
            email.help_text = format_html("This invite is for {}", bound_email)
            self.fields["password1"].widget.attrs["autofocus"] = True

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()

    def clean_display_name(self):
        return " ".join(self.cleaned_data["display_name"].split())


class SetupForm(NewPasswordMixin):
    email = forms.EmailField(
        label="Your email", max_length=254, widget=forms.EmailInput(attrs={"autocomplete": "email", "autofocus": True})
    )
    field_order = ["email", "password1", "password2"]

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class SettingsForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["display_name", "notify_print_finished", "notify_print_failed", "notify_printer_offline"]
        labels = {
            "display_name": "Your name",
            "notify_print_finished": "Email me when a print finishes",
            "notify_print_failed": "Email me when a print fails",
            "notify_printer_offline": "Email me when a printer goes offline",
        }
        help_texts = {"display_name": "Shown to people you share printers with."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not settings.EMAIL_ENABLED:
            # Disabled fields keep their saved value on POST (a disabled checkbox isn't submitted at all).
            for name in ("notify_print_finished", "notify_print_failed", "notify_printer_offline"):
                self.fields[name].disabled = True

    def clean_display_name(self):
        return " ".join(self.cleaned_data["display_name"].split())


class FriendlyPasswordMixin:
    """Plain, consistent wording for the set-password and change-password forms."""

    error_messages = {
        "password_mismatch": "The two new passwords don't match.",
        "password_incorrect": "That isn't your current password. Check it and try again.",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_password1"].label = "New password"
        self.fields["new_password1"].help_text = PASSWORD_HELP
        self.fields["new_password2"].label = "New password again"
        self.fields["new_password2"].help_text = ""
        if "old_password" in self.fields:
            self.fields["old_password"].label = "Current password"

    def validate_password_for_user(self, user, password_field_name="password2"):
        password = self.cleaned_data.get(password_field_name)
        if password:
            try:
                password_validation.validate_password(password, user)
            except forms.ValidationError as error:
                self.add_error(password_field_name, friendly_password_errors(error))


class SetPasswordForm(FriendlyPasswordMixin, DjangoSetPasswordForm):
    pass


class PasswordChangeForm(FriendlyPasswordMixin, DjangoPasswordChangeForm):
    pass


class PasswordResetForm(DjangoPasswordResetForm):
    """Sends through apps.core.email with our templates and an absolute SITE_URL link (never the Host header)."""

    def send_mail(self, subject_template_name, email_template_name, context, from_email, to_email,
                  html_email_template_name=None):
        user = context["user"]
        path = reverse("accounts:password_reset_confirm", args=[context["uid"], context["token"]])
        core_email.send_templated(
            [to_email],
            "email/accounts_password_reset",
            {"name": user.label, "reset_url": f"{settings.SITE_URL}{path}", "minutes": settings.PASSWORD_RESET_TIMEOUT // 60},
        )

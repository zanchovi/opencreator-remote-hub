from django import forms

REASON_MIN = 3
REASON_MAX = 200


class InviteForm(forms.Form):
    email = forms.EmailField(required=False, max_length=254)


class ResetLinkForm(forms.Form):
    """A copied reset link hands over the account, so the audit row records why."""

    reason = forms.CharField(min_length=REASON_MIN, max_length=REASON_MAX)

    def clean_reason(self):
        reason = " ".join(self.cleaned_data["reason"].split())
        if len(reason) < REASON_MIN:
            raise forms.ValidationError(f"Give a reason of at least {REASON_MIN} characters.")
        return reason

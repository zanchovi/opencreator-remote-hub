import re

from django import forms


class PairingCodeForm(forms.Form):
    code = forms.CharField(
        label="Pairing code",
        max_length=20,
        widget=forms.TextInput(attrs={
            "class": "code-input",
            "autocomplete": "one-time-code",
            "autocapitalize": "characters",
            "autocorrect": "off",
            "spellcheck": "false",
            "inputmode": "text",
            "placeholder": "ABCD-EFGH",
            "maxlength": "9",
            "data-code-input": "",
            "aria-describedby": "code-help",
        }),
    )
    workspace = forms.ChoiceField(label="Add it to")

    def __init__(self, *args, workspaces=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["workspace"].choices = [(w.id, w.name) for w in workspaces]

    def clean_code(self):
        code = re.sub(r"[\s-]", "", self.cleaned_data["code"]).upper()
        if len(code) != 8 or not code.isalnum():
            raise forms.ValidationError("A code has 8 letters and numbers, like ABCD-EFGH.")
        return code

    @staticmethod
    def pretty(code: str) -> str:
        return f"{code[:4]}-{code[4:]}" if len(code) == 8 else code


class RenameForm(forms.Form):
    name = forms.CharField(label="Printer name", max_length=64, strip=True,
                           widget=forms.TextInput(attrs={"autocomplete": "off"}))

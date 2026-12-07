from django import forms

from apps.workspaces.models import Role
from apps.workspaces.services import NAME_MAX

ROLE_HELP = "Viewers can watch. Operators can also print and control printers. Owners can do everything."


class WorkspaceNameForm(forms.Form):
    name = forms.CharField(label="Workspace name", max_length=NAME_MAX,
                           help_text="For example: Home, Garage, or Makerspace.")


class DeleteWorkspaceForm(forms.Form):
    confirm_name = forms.CharField(label="Type the workspace name to confirm", max_length=NAME_MAX)

    def __init__(self, *args, workspace, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace

    def clean_confirm_name(self):
        value = " ".join(self.cleaned_data["confirm_name"].split())
        if value != self.workspace.name:
            raise forms.ValidationError("That doesn't match the workspace name. Type it exactly as shown.")
        return value


class InviteForm(forms.Form):
    email = forms.EmailField(label="Their email", max_length=254,
                             widget=forms.EmailInput(attrs={"autocomplete": "off", "autocapitalize": "none"}))
    role = forms.ChoiceField(label="Role", choices=Role.choices, initial=Role.VIEWER, help_text=ROLE_HELP)

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class RoleForm(forms.Form):
    role = forms.ChoiceField(choices=Role.choices)

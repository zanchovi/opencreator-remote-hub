from django.db.models import Case, IntegerField, When

from apps.workspaces.models import Membership


def workspaces(request):
    """The switcher: every workspace the user is in (personal first, then by name) and the current one."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {}
    rows = (
        Membership.objects.select_related("workspace")
        .filter(user=user)
        .annotate(own=Case(When(workspace__is_personal=True, workspace__created_by=user, then=0), default=1,
                           output_field=IntegerField()))
        .order_by("own", "workspace__name", "workspace_id")
    )
    current = getattr(request, "membership", None)
    return {
        "workspaces": [(m.workspace, m.role) for m in rows],
        "current_workspace": current.workspace if current else None,
        "current_role": current.role if current else None,
    }

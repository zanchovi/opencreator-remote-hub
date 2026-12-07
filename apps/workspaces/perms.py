"""Tenancy checks. Every view that touches workspace data goes through these (PROTOCOL.md 6.2).
Lookups outside the user's workspaces are 404, never 403."""
from django.http import Http404

from apps.workspaces.models import ROLE_RANK, Membership, Role


def membership(user, workspace_id: str) -> Membership | None:
    if not getattr(user, "is_authenticated", False):
        return None
    return Membership.objects.select_related("workspace").filter(user=user, workspace_id=workspace_id).first()


def require_role(user, workspace_id: str, minimum: str = Role.VIEWER) -> Membership:
    """The user's membership in that workspace with at least `minimum`, else Http404."""
    m = membership(user, workspace_id)
    if m is None or ROLE_RANK[m.role] < ROLE_RANK[minimum]:
        raise Http404
    return m


def workspace_ids(user, minimum: str = Role.VIEWER) -> list[str]:
    """Ids of the workspaces where the user has at least `minimum`."""
    if not getattr(user, "is_authenticated", False):
        return []
    allowed = [r for r, rank in ROLE_RANK.items() if rank >= ROLE_RANK[minimum]]
    return list(Membership.objects.filter(user=user, role__in=allowed).values_list("workspace_id", flat=True))


def get_scoped(queryset, user, pk: str, minimum: str = Role.VIEWER):
    """queryset.get(pk=pk) limited to objects whose `workspace` the user may access with `minimum`; Http404 otherwise.
    Use for Device, File, Job: `get_scoped(Device.objects, request.user, device_id, Role.OPERATOR)`."""
    obj = queryset.filter(pk=pk, workspace_id__in=workspace_ids(user, minimum)).first()
    if obj is None:
        raise Http404
    return obj

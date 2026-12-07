"""request.workspace / request.membership: the workspace the user is looking at.

Chosen from session["workspace_id"] while the user is still a member there, else their personal workspace, else
their oldest membership, else None (also None for anonymous requests). Resolved on first access only, so agent
API calls, health checks and static files never pay for it.

Laziness without a proxy object: the request's class is swapped once for a cached subclass that adds two
properties. A SimpleLazyObject would break `request.workspace is None`, which callers rely on."""

from apps.workspaces.models import Membership

SESSION_KEY = "workspace_id"
_STATE = "_current_workspace_state"


def resolve(request) -> Membership | None:
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return None
    memberships = Membership.objects.select_related("workspace").filter(user=user)
    ws_id = request.session.get(SESSION_KEY)
    if ws_id:
        m = memberships.filter(workspace_id=ws_id).first()
        if m is not None:
            return m
        request.session.pop(SESSION_KEY, None)  # removed from it, or it was deleted
    m = memberships.filter(workspace__is_personal=True, workspace__created_by=user).first()
    return m or memberships.order_by("created_at", "pk").first()


def _state(request):
    st = request.__dict__.get(_STATE)
    if st is None:
        m = resolve(request)
        st = request.__dict__[_STATE] = (m.workspace if m else None, m)
    return st


def _set(index):
    def setter(request, value):
        st = list(_state(request))
        st[index] = value
        request.__dict__[_STATE] = tuple(st)

    return setter


_subclasses: dict[type, type] = {}


def _lazy_class(cls: type) -> type:
    sub = _subclasses.get(cls)
    if sub is None:
        sub = _subclasses[cls] = type(
            cls.__name__,
            (cls,),
            {
                "workspace": property(lambda r: _state(r)[0], _set(0)),
                "membership": property(lambda r: _state(r)[1], _set(1)),
                "__module__": cls.__module__,
            },
        )
    return sub


def forget(request) -> None:
    """Drop the cached choice (after a switch, join or leave in the same request)."""
    request.__dict__.pop(_STATE, None)


class CurrentWorkspaceMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not isinstance(request, tuple(_subclasses.values())):
            request.__class__ = _lazy_class(request.__class__)
        return self.get_response(request)

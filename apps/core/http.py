"""JSON errors for the /api/v1 endpoints (PROTOCOL.md 6.1): {"error": {"code", "message"}}, never cached.
Messages are fixed strings chosen by the caller; they never echo input or secrets."""
from django.http import JsonResponse


class ApiError(Exception):
    """Raised inside an API view; the view's wrapper turns it into error_response()."""

    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


def error_response(status: int, code: str, message: str, headers: dict | None = None) -> JsonResponse:
    resp = JsonResponse({"error": {"code": code, "message": message}}, status=status)
    for k, v in (headers or {}).items():
        resp[k] = v
    resp["Cache-Control"] = "no-store"
    return resp


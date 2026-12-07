"""Security middleware (ported from a sibling Django project; see docs/PROTOCOL.md section 6.2)."""

PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=()"


class SecurityHeadersMiddleware:
    """Adds Permissions-Policy: camera=(), microphone=(), geolocation=(), payment=()
    to every response. Doesn't overwrite headers a view already set."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault("Permissions-Policy", PERMISSIONS_POLICY)
        return response


MAX_BODY = 2 * 1024 * 1024
# The files app streams blob PUTs itself, with its own size cap.
BODY_GUARD_EXEMPT_PREFIXES = ("/blob/",)
# Reached directly inside the deployment, not through Cloudflare: probes, and EMQX fetching the JWKS
# (public keys only, read-only).
ORIGIN_GATE_EXEMPT = ("/healthz", "/.well-known/jwks.json")


class LargeBodyGuardMiddleware:
    """Reject big (or chunked) request bodies BEFORE any view or
    CsrfViewMiddleware.process_view reads and spools the body. 413 over
    MAX_BODY. Exempt: path prefixes in BODY_GUARD_EXEMPT_PREFIXES (/blob/)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in ("POST", "PUT", "PATCH") and not request.path.startswith(BODY_GUARD_EXEMPT_PREFIXES):
            from django.http import HttpResponse

            raw = request.META.get("CONTENT_LENGTH") or ""
            chunked = "chunked" in request.META.get("HTTP_TRANSFER_ENCODING", "").lower()
            try:
                length = int(raw) if raw else 0
            except ValueError:
                length = MAX_BODY + 1
            if length > MAX_BODY or chunked:
                return HttpResponse("Request too large.", status=413, content_type="text/plain")
        return self.get_response(request)


class RejectNulBytesMiddleware:
    """400 on NUL bytes in the query string or a urlencoded body: Postgres text
    columns reject them, which would otherwise surface as 500s (e.g. /?q=%00).
    Runs after LargeBodyGuardMiddleware, so bodies are small."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.http import HttpResponseBadRequest

        qs = request.META.get("QUERY_STRING", "")
        if "%00" in qs or "\x00" in qs:
            return HttpResponseBadRequest("Bad request.", content_type="text/plain")
        if request.method == "POST" and request.content_type == "application/x-www-form-urlencoded":
            body = request.body
            if b"%00" in body or b"\x00" in body:
                return HttpResponseBadRequest("Bad request.", content_type="text/plain")
        return self.get_response(request)


ORIGIN_SECRET_HEADER = "HTTP_X_ORIGIN_SECRET"


class CloudflareOriginMiddleware:
    """CLIENT_IP_MODE=cloudflare: only requests carrying the origin secret
    (injected by a Cloudflare Transform Rule) are served; everything else is
    a direct-to-origin hit and gets 403. Marks request.via_cloudflare so
    clientip.resolve trusts CF-Connecting-IP. The secret header is removed
    from request.META so it can't end up in error reports or logs.
    /healthz is exempt (container/kubelet probes hit the origin directly)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        import hmac

        from django.conf import settings
        from django.http import HttpResponseForbidden

        request.via_cloudflare = False
        supplied = request.META.pop(ORIGIN_SECRET_HEADER, "")
        if settings.CLIENT_IP_MODE == "cloudflare":
            expected = settings.CLOUDFLARE_ORIGIN_SECRET
            if expected and supplied and hmac.compare_digest(supplied.encode(), expected.encode()):
                request.via_cloudflare = True
            elif request.path not in ORIGIN_GATE_EXEMPT:
                return HttpResponseForbidden("Forbidden.", content_type="text/plain")
        return self.get_response(request)

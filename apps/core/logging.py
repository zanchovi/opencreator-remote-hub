"""Log filter that redacts secrets that may end up in log lines (pattern from a sibling Django project).

Covers: token-addressed paths (invite/accept/reset links), pre-signed URL query strings
(X-Amz-*, our blob ?exp=&sig=), JWTs, and Basic auth headers."""

import logging
import re

TOKEN_PATHS = re.compile(
    r"/(accounts/invite|accounts/verify|accounts/setup|w/invite|setup)/[^/\s'\"?]+"
    r"|/accounts/reset/[^/\s'\"?]+/[^/\s'\"?]+")
SIGNED_QUERY = re.compile(r"(https?://[^\s'\"?]+)\?[^\s'\"]*(?:X-Amz-Signature|sig=)[^\s'\"]*")
JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
BASIC = re.compile(r"(Basic\s+)[A-Za-z0-9+/=]{8,}")
# Invite tokens carried in query strings (?invite=, ?winvite=) and token paths nested in an encoded next=.
QUERY_TOKENS = re.compile(r"([?&](?:invite|winvite|token)=)[^&\s'\"]+")
NEXT_PARAM = re.compile(r"([?&]next=)[^&\s'\"]*(?:invite|reset|verify|setup)[^&\s'\"]*")


def redact(text: str) -> str:
    text = TOKEN_PATHS.sub(lambda m: (f"/{m.group(1)}/[redacted]" if m.group(1) else "/accounts/reset/[redacted]"), text)
    text = SIGNED_QUERY.sub(r"\1?[redacted]", text)
    text = JWT.sub("[jwt redacted]", text)
    text = QUERY_TOKENS.sub(r"\1[redacted]", text)
    text = NEXT_PARAM.sub(r"\1[redacted]", text)
    return BASIC.sub(r"\1[redacted]", text)


class RedactTokensFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = redact(message)
        if redacted != message:
            record.msg, record.args = redacted, None
        return True

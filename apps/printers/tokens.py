"""MQTT JWT minting (PROTOCOL.md 1.2). ES256 with the mqtt key, iss = SITE_URL, aud = ocr-mqtt.

Every mint_* returns (token, expires_at, expires_in, username, client_id)."""
import secrets
import time

import jwt
from django.conf import settings

from apps.printers import acl
from apps.printers.keys import get_keystore

AUD_MQTT = "ocr-mqtt"


def _mint(sub: str, username: str, clientid: str, rules: list[dict], ttl_s: int):
    key = get_keystore().signing_key()
    now = int(time.time())
    payload = {
        "iss": settings.SITE_URL,
        "aud": AUD_MQTT,
        "sub": sub,
        "iat": now,
        "exp": now + ttl_s,
        "jti": secrets.token_hex(16),
        "clientid": clientid,
        "username": username,
        "acl": rules,
    }
    token = jwt.encode(payload, key.private_pem, algorithm="ES256", headers={"kid": key.kid})
    return token, now + ttl_s, ttl_s, username, clientid


def mint_device_token(device):
    username, clientid = acl.device_identity(device.id)
    rules = acl.device_acl(settings.TOPIC_PREFIX, device.id)
    return _mint(f"device:{device.id}", username, clientid, rules, settings.DEVICE_MQTT_TTL_S)


def mint_hub_token():
    username, clientid = acl.hub_identity(settings.HUB_INSTANCE)
    return _mint("hub", username, clientid, acl.hub_acl(settings.TOPIC_PREFIX), settings.HUB_MQTT_TTL_S)


def user_token_and_devices(user):
    """(mint tuple, devices) for GET /mqtt/token. devices: [{device_id, name, workspace_id, can_command}].

    Order matters (PROTOCOL.md 1.5): the session version is read from the DB *before* the memberships. Callers
    change access first and bump session_version after, so a token whose ACL predates a change always carries
    the old session version, whose username is banned by that revocation."""
    from apps.accounts.models import User
    from apps.printers.models import Device
    from apps.workspaces.models import Role
    from apps.workspaces.perms import workspace_ids

    sv = User.objects.values_list("session_version", flat=True).get(pk=user.pk)
    view_ws = workspace_ids(user)
    command_ws = set(workspace_ids(user, Role.OPERATOR))
    rows = list(Device.objects.filter(workspace_id__in=view_ws).order_by("id").values_list("id", "name", "workspace_id"))
    devices = [{"device_id": d, "name": name, "workspace_id": ws, "can_command": ws in command_ws}
               for d, name, ws in rows]
    rules = acl.user_acl(settings.TOPIC_PREFIX, [d["device_id"] for d in devices],
                         [d["device_id"] for d in devices if d["can_command"]])
    username, clientid = acl.user_identity(user.pk, sv)
    return _mint(f"user:{user.pk}", username, clientid, rules, settings.USER_MQTT_TTL_S), devices


def mint_user_token(user):
    return user_token_and_devices(user)[0]

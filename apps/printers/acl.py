"""MQTT client identities and ACL claims (PROTOCOL.md 1.2). EMQX 5 list-form `acl` claim.
Pure Python (no Django imports): tests/broker imports it directly."""
import secrets

LEAVES_DEVICE_PUB = ("status", "conn", "event", "resp")
LEAVES_USER_SUB = ("status", "conn", "event", "resp")


def t(prefix: str, device_id: str, leaf: str) -> str:
    return f"{prefix.rstrip('/')}/d/{device_id}/{leaf}"


def _rule(action: str, topic: str, **extra) -> dict:
    return {"permission": "allow", "action": action, "topic": topic, **extra}


def device_identity(device_id: str) -> tuple[str, str]:
    """(username, clientid)"""
    return device_id, f"dev-{device_id}"


def user_identity(user_id: str, session_version: int) -> tuple[str, str]:
    """(username, clientid). The username carries the session version so a revocation ban (PROTOCOL.md 1.5)
    hits only tokens minted before it."""
    username = f"u-{user_id}-{session_version}"
    return username, f"{username}-{secrets.token_hex(4)}"


def hub_identity(instance: str) -> tuple[str, str]:
    return "hub", f"hub-{instance}-{secrets.token_hex(3)}"


def device_acl(prefix: str, device_id: str) -> list[dict]:
    rules = [_rule("publish", t(prefix, device_id, leaf)) for leaf in LEAVES_DEVICE_PUB]
    rules.append(_rule("subscribe", t(prefix, device_id, "cmd")))
    return rules


def user_acl(prefix: str, view_device_ids, command_device_ids) -> list[dict]:
    """Subscribe to every device the user can see (viewer+); publish cmd only to devices where the user is
    operator or owner. command_device_ids must be a subset of view_device_ids."""
    rules: list[dict] = []
    command = set(command_device_ids)
    for d in view_device_ids:
        rules.extend(_rule("subscribe", t(prefix, d, leaf)) for leaf in LEAVES_USER_SUB)
        if d in command:
            rules.append(_rule("publish", t(prefix, d, "cmd"), retain=False))
    return rules


def hub_acl(prefix: str) -> list[dict]:
    p = prefix.rstrip("/")
    return [
        _rule("publish", f"{p}/d/+/cmd", retain=False),
        _rule("subscribe", f"{p}/d/+/status"),
        _rule("subscribe", f"{p}/d/+/conn"),
        _rule("subscribe", f"{p}/d/+/event"),
        _rule("subscribe", f"{p}/d/+/resp"),
    ]

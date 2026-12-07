"""Template filters for printer pages: {% load dashboard %}.

    {{ device.model|model_name }}        "Creator5Pro" -> "Creator 5 Pro"; unknown ids are shown as they are
    {{ claim.source_ip|connected_from }} "127.0.0.1" -> "this network (127.0.0.1)" for private, loopback and
                                         link-local addresses; anything else (or garbage) unchanged"""

import ipaddress

from django import template

register = template.Library()

# Private ranges spelled out: ipaddress's is_private also counts the documentation and benchmark ranges.
LOCAL_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]

MODEL_NAMES = {
    "Creator5Pro": "Creator 5 Pro",
    "Creator5": "Creator 5",
}


@register.filter
def model_name(value):
    if not isinstance(value, str):
        return value
    return MODEL_NAMES.get(value.strip(), value)


@register.filter
def connected_from(value):
    if not isinstance(value, str) or not value:
        return value
    try:
        ip = ipaddress.ip_address(value.strip())
    except ValueError:
        return value
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local or any(ip in n for n in LOCAL_NETS):
        return f"this network ({value})"
    return value

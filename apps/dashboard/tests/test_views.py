import re
from datetime import timedelta

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from apps.dashboard import views
from apps.dashboard.tests.conftest import login
from apps.printers.models import Device

pytestmark = pytest.mark.django_db

CMD = re.compile(r"data-cmd=")


# ---------- home ----------

def test_home_requires_login(client):
    r = client.get(reverse("dashboard:home"))
    assert r.status_code == 302 and "/accounts/login/" in r["Location"]


def test_home_lists_only_current_workspace(client, world):
    login(client, world["alice"], world["ws"]["Shop"])
    html = client.get(reverse("dashboard:home")).content.decode()
    assert "Shop printer" in html and "Lab printer" not in html and "Elsewhere printer" not in html
    assert f'data-device-id="{world["dev"]["Shop"].id}"' in html
    assert "benchy.gcode" in html and "42%" in html and "1 h 2 min left" in html
    assert "210° / 210°" in html and "60° / 60°" in html
    assert "js/live.js" in html


def test_home_empty_state_for_owner(client, world):
    Device.objects.filter(workspace=world["ws"]["Shop"]).delete()
    login(client, world["alice"], world["ws"]["Shop"])
    html = client.get(reverse("dashboard:home")).content.decode()
    assert "No printers yet" in html and reverse("dashboard:add_printer") in html
    assert "js/live.js" not in html


def test_home_empty_state_without_owner_rights(client, make_user, world):
    carol = make_user("carol@example.com")
    from apps.workspaces.models import Membership, Role
    Membership.objects.create(workspace=world["ws"]["Lab"], user=carol, role=Role.VIEWER)
    Device.objects.filter(workspace=world["ws"]["Lab"]).delete()
    login(client, carol, world["ws"]["Lab"])
    html = client.get(reverse("dashboard:home")).content.decode()
    assert "No printers yet" in html and reverse("dashboard:add_printer") not in html


def test_base_has_csrf_meta_htmx_and_no_inline_script(client, world):
    login(client, world["alice"], world["ws"]["Shop"])
    html = client.get(reverse("dashboard:home")).content.decode()
    assert '<meta name="csrf-token"' in html
    assert '"allowEval":false' in html and "vendor/htmx.min.js" in html
    assert 'style="' not in html and "<style" not in html
    for tag in re.findall(r"<script[^>]*>", html):
        assert "src=" in tag and "nonce=" in tag


# ---------- printer page ----------

def test_printer_viewer_sees_no_controls(client, world):
    login(client, world["alice"])
    html = client.get(reverse("dashboard:printer", args=[world["dev"]["Friends"].id])).content.decode()
    assert "You can watch this printer" in html
    assert not CMD.search(html)
    assert "Emergency stop" not in html and 'id="dlg-' not in html
    assert reverse("dashboard:rename", args=[world["dev"]["Friends"].id]) not in html


def test_printer_operator_has_controls_but_no_owner_actions(client, world):
    login(client, world["alice"])
    d = world["dev"]["Club"]
    html = client.get(reverse("dashboard:printer", args=[d.id])).content.decode()
    for cmd in ("print.pause", "print.resume", "print.cancel", "estop", "temp.set", "queue.remove", "files.list"):
        assert f'data-cmd="{cmd}"' in html
    assert 'id="dlg-estop"' in html and 'data-confirm-dialog="dlg-estop"' in html
    assert "You can watch this printer" not in html
    assert reverse("dashboard:remove", args=[d.id]) not in html


def test_printer_owner_has_rename_and_remove(client, world):
    login(client, world["alice"])
    d = world["dev"]["Shop"]
    html = client.get(reverse("dashboard:printer", args=[d.id])).content.decode()
    assert reverse("dashboard:rename", args=[d.id]) in html
    assert reverse("dashboard:remove", args=[d.id]) in html
    assert "Layer" in html and "12 / 240" in html and "Chamber" in html


def test_printer_out_of_scope_is_404(client, world):
    login(client, world["alice"])
    assert client.get(reverse("dashboard:printer", args=[world["dev"]["Elsewhere"].id])).status_code == 404
    assert client.get(reverse("dashboard:printer", args=["0" * 26])).status_code == 404


def test_printer_strings_from_device_are_escaped(client, world):
    d = world["dev"]["Shop"]
    d.last_status = {**d.last_status, "message": "<img src=x onerror=alert(1)>",
                     "job": {**d.last_status["job"], "filename": "remote/<b>x</b>.gcode"}}
    d.save()
    login(client, world["alice"])
    html = client.get(reverse("dashboard:printer", args=[d.id])).content.decode()
    assert "<img src=x" not in html and "<b>x</b>" not in html
    assert "&lt;img src=x" in html


def test_printer_without_status_renders(client, world):
    d = world["dev"]["Shop"]
    d.last_status, d.online = None, False
    d.save()
    login(client, world["alice"])
    html = client.get(reverse("dashboard:printer", args=[d.id])).content.decode()
    assert "Not connected yet" in html and "Offline" in html


# ---------- rename / remove ----------

def test_rename_owner_only(client, world):
    login(client, world["alice"])
    shop, club = world["dev"]["Shop"], world["dev"]["Club"]
    r = client.post(reverse("dashboard:rename", args=[shop.id]), {"name": "  Garage  "})
    assert r.status_code == 302
    shop.refresh_from_db()
    assert shop.name == "Garage"
    assert client.post(reverse("dashboard:rename", args=[club.id]), {"name": "x"}).status_code == 404
    assert client.get(reverse("dashboard:rename", args=[shop.id])).status_code == 405


def test_remove_owner_calls_revoke(client, world, monkeypatch):
    calls = []
    monkeypatch.setattr(views, "revoke_device", lambda device: calls.append(device.id))
    login(client, world["alice"])
    shop = world["dev"]["Shop"]
    assert client.get(reverse("dashboard:remove", args=[shop.id])).status_code == 200  # no-JS confirm page
    assert calls == []
    r = client.post(reverse("dashboard:remove", args=[shop.id]))
    assert r.status_code == 302 and r["Location"] == reverse("dashboard:home")
    assert calls == [shop.id]


@pytest.mark.parametrize("name", ["Club", "Friends", "Elsewhere"])
def test_remove_non_owner_is_404(client, world, monkeypatch, name):
    calls = []
    monkeypatch.setattr(views, "revoke_device", lambda device: calls.append(device.id))
    login(client, world["alice"])
    assert client.post(reverse("dashboard:remove", args=[world["dev"][name].id])).status_code == 404
    assert client.get(reverse("dashboard:remove", args=[world["dev"][name].id])).status_code == 404
    assert calls == []


# ---------- add printer ----------

@pytest.fixture
def attach(monkeypatch):
    calls = []

    def fake(claim, workspace, user):
        calls.append((claim.pk, workspace.id, user.pk))
        return Device.objects.create(workspace=workspace, name=claim.name, secret_hash="", added_by=user)

    monkeypatch.setattr(views.claims, "attach_claim", fake)
    return calls


def test_add_page_guides_and_offers_owned_workspaces_only(client, world):
    login(client, world["alice"], world["ws"]["Lab"])
    html = client.get(reverse("dashboard:add_printer")).content.decode()
    assert "https://hub.example.com" in html and "oc-remote pair https://hub.example.com" in html
    assert "enabled: true" in html and "remote.conf" in html
    assert 'class="code-input"' in html
    options = re.findall(r'<option value="([^"]+)"( selected)?', html)
    assert {v for v, _ in options} == {world["ws"]["Shop"].id, world["ws"]["Lab"].id}
    assert [v for v, sel in options if sel] == [world["ws"]["Lab"].id]  # defaults to the current workspace


def test_add_flow_attaches_to_chosen_workspace(client, world, claim, attach):
    c = claim("ABCD-EFGH")
    login(client, world["alice"], world["ws"]["Shop"])
    r = client.post(reverse("dashboard:add_printer"), {"code": "abcd efgh", "workspace": world["ws"]["Lab"].id})
    assert r.status_code == 302 and r["Location"] == reverse("dashboard:add_printer_confirm")
    html = client.get(r["Location"]).content.decode()
    assert "Is this your printer?" in html
    assert "creator5pro-7f3a" in html and "Creator 5 Pro" in html and "203.0.113.7" in html and "Lab" in html
    assert attach == []
    r = client.post(reverse("dashboard:add_printer_confirm"))
    assert attach == [(c.pk, world["ws"]["Lab"].id, world["alice"].pk)]
    device = Device.objects.get(workspace=world["ws"]["Lab"], name="creator5pro-7f3a")
    assert r.status_code == 302 and r["Location"] == reverse("dashboard:printer", args=[device.id])
    assert [str(m) for m in get_messages(r.wsgi_request)] == [views.ADDED]
    # The pending claim is gone from the session: confirming again doesn't attach twice.
    client.post(reverse("dashboard:add_printer_confirm"))
    assert len(attach) == 1


def test_add_rejects_workspace_user_does_not_own(client, world, claim, attach):
    claim("ABCD-EFGH")
    login(client, world["alice"], world["ws"]["Shop"])
    for name in ("Club", "Friends", "Elsewhere"):
        r = client.post(reverse("dashboard:add_printer"), {"code": "ABCD-EFGH", "workspace": world["ws"][name].id})
        assert r.status_code == 200
        assert "Select a valid choice" in r.content.decode()
    assert views.SESSION_KEY not in client.session
    assert attach == []


def test_confirm_rechecks_owner_role(client, world, claim, attach):
    c = claim("ABCD-EFGH")
    login(client, world["alice"], world["ws"]["Shop"])
    s = client.session
    s[views.SESSION_KEY] = {"claim_id": c.pk, "workspace_id": world["ws"]["Club"].id}  # tampered / demoted since
    s.save()
    assert client.post(reverse("dashboard:add_printer_confirm")).status_code == 404
    assert attach == []


@pytest.mark.parametrize("code", ["ZZZZ-ZZZZ", "abcd-efgx"])
def test_wrong_code_gives_uniform_message(client, world, claim, code):
    claim("ABCD-EFGH")
    claim("WXYZ-2345", expires_at=timezone.now() - timedelta(seconds=1))
    login(client, world["alice"], world["ws"]["Shop"])
    html = client.post(reverse("dashboard:add_printer"), {"code": code, "workspace": world["ws"]["Shop"].id}).content.decode()
    assert views.WRONG_CODE.replace("'", "&#x27;") in html


def test_expired_code_gives_the_same_message(client, world, claim):
    claim("WXYZ-2345", expires_at=timezone.now() - timedelta(seconds=1))
    login(client, world["alice"], world["ws"]["Shop"])
    html = client.post(reverse("dashboard:add_printer"), {"code": "WXYZ-2345", "workspace": world["ws"]["Shop"].id}).content.decode()
    assert views.WRONG_CODE.replace("'", "&#x27;") in html


def test_claim_expiring_before_confirm(client, world, claim, attach):
    c = claim("ABCD-EFGH")
    login(client, world["alice"], world["ws"]["Shop"])
    client.post(reverse("dashboard:add_printer"), {"code": "ABCD-EFGH", "workspace": world["ws"]["Shop"].id})
    c.expires_at = timezone.now() - timedelta(seconds=1)
    c.save()
    r = client.post(reverse("dashboard:add_printer_confirm"))
    assert r["Location"] == reverse("dashboard:add_printer")
    assert [str(m) for m in get_messages(r.wsgi_request)] == [views.WRONG_CODE]
    assert attach == []


def test_attach_race_gives_the_same_message(client, world, claim, monkeypatch):
    claim("ABCD-EFGH")

    def lose(*a):
        raise views.claims.ClaimError("gone")

    monkeypatch.setattr(views.claims, "attach_claim", lose)
    login(client, world["alice"], world["ws"]["Shop"])
    client.post(reverse("dashboard:add_printer"), {"code": "ABCD-EFGH", "workspace": world["ws"]["Shop"].id})
    r = client.post(reverse("dashboard:add_printer_confirm"))
    assert [str(m) for m in get_messages(r.wsgi_request)] == [views.WRONG_CODE]


def test_code_entry_is_rate_limited(client, world, claim):
    claim("ABCD-EFGH")
    login(client, world["alice"], world["ws"]["Shop"])
    url, ws = reverse("dashboard:add_printer"), world["ws"]["Shop"].id
    for _ in range(10):
        assert views.TOO_MANY not in client.post(url, {"code": "ZZZZ-ZZZZ", "workspace": ws}).content.decode()
    r = client.post(url, {"code": "ABCD-EFGH", "workspace": ws})  # even the right code waits
    assert r.status_code == 200 and views.TOO_MANY in r.content.decode()
    assert views.SESSION_KEY not in client.session


@pytest.fixture
def rl_clock(monkeypatch):
    """Drives apps.core.ratelimit's windows: starts at the beginning of an hour."""
    from types import SimpleNamespace
    now = {"t": 3600.0 * 500_000}
    monkeypatch.setattr("apps.core.ratelimit.time", SimpleNamespace(time=lambda: now["t"]))
    return now


def test_code_entry_is_limited_per_user_per_hour(client, world, rl_clock):
    login(client, world["alice"], world["ws"]["Shop"])
    url, ws = reverse("dashboard:add_printer"), world["ws"]["Shop"].id
    for _ in range(3):
        rl_clock["t"] += 60
        for _ in range(10):
            html = client.post(url, {"code": "ZZZZ-ZZZZ", "workspace": ws}).content.decode()
            assert views.TOO_MANY not in html and views.TOO_MANY_HOUR not in html
    rl_clock["t"] += 60
    assert views.TOO_MANY_HOUR in client.post(url, {"code": "ZZZZ-ZZZZ", "workspace": ws}).content.decode()
    rl_clock["t"] += 3600
    assert views.TOO_MANY_HOUR not in client.post(url, {"code": "ZZZZ-ZZZZ", "workspace": ws}).content.decode()


def test_code_entry_is_limited_per_ip(client, world, make_user, rl_clock):
    from apps.workspaces.models import Membership, Role, Workspace
    url = reverse("dashboard:add_printer")
    users = []
    for i in range(7):
        u = make_user(f"u{i}@example.com")
        w = Workspace.objects.create(name=f"W{i}", created_by=u)
        Membership.objects.create(workspace=w, user=u, role=Role.OWNER)
        users.append((u, w))
    for u, w in users[:6]:                                   # 6 users x 10 = 60 from one IP: all allowed
        login(client, u, w)
        for _ in range(10):
            assert views.TOO_MANY not in client.post(url, {"code": "ZZZZ-ZZZZ", "workspace": w.id},
                                                     REMOTE_ADDR="198.51.100.7").content.decode()
    u, w = users[6]
    login(client, u, w)
    assert views.TOO_MANY in client.post(url, {"code": "ZZZZ-ZZZZ", "workspace": w.id},
                                         REMOTE_ADDR="198.51.100.7").content.decode()
    assert views.TOO_MANY not in client.post(url, {"code": "ZZZZ-ZZZZ", "workspace": w.id},
                                             REMOTE_ADDR="198.51.100.8").content.decode()


def test_code_entry_has_no_hub_wide_limit(client, world, monkeypatch):
    calls, real = [], views.hit

    def spy(key, limit, window):
        calls.append((key, limit, window))
        return real(key, limit, window)
    monkeypatch.setattr(views, "hit", spy)
    login(client, world["alice"], world["ws"]["Shop"])
    client.post(reverse("dashboard:add_printer"), {"code": "ZZZZ-ZZZZ", "workspace": world["ws"]["Shop"].id},
                REMOTE_ADDR="198.51.100.9")
    uid = world["alice"].pk
    assert calls == [(f"pair-code:user:{uid}", 10, 60), (f"pair-code:user-hour:{uid}", 30, 3600),
                     ("pair-code:ip:198.51.100.9", 60, 60)]


def test_full_workspace_message_shown(client, world, claim, settings):
    settings.MAX_DEVICES_PER_WORKSPACE = 1                  # Shop already has its one printer
    c = claim("ABCD-EFGH")
    login(client, world["alice"], world["ws"]["Shop"])
    client.post(reverse("dashboard:add_printer"), {"code": "ABCD-EFGH", "workspace": world["ws"]["Shop"].id})
    r = client.post(reverse("dashboard:add_printer_confirm"))
    assert r["Location"] == reverse("dashboard:add_printer")
    assert [str(m) for m in get_messages(r.wsgi_request)] == [
        "This workspace already has the maximum number of printers (1)."]
    assert Device.objects.filter(workspace=world["ws"]["Shop"]).count() == 1
    c.refresh_from_db()
    assert c.attached_at is None


def test_add_page_for_user_without_owned_workspace(client, make_user, world):
    carol = make_user("carol@example.com")
    from apps.workspaces.models import Membership, Role
    Membership.objects.create(workspace=world["ws"]["Lab"], user=carol, role=Role.OPERATOR)
    login(client, carol)
    html = client.get(reverse("dashboard:add_printer")).content.decode()
    assert "Only owners can add printers" in html and "code-input" not in html


def test_confirm_without_pending_claim_redirects(client, world):
    login(client, world["alice"])
    r = client.get(reverse("dashboard:add_printer_confirm"))
    assert r.status_code == 302 and r["Location"] == reverse("dashboard:add_printer")


# ---------- one status, sorting, owner-only add (UX pass) ----------

def _set(dev, **kw):
    for k, v in kw.items():
        setattr(dev, k, v)
    dev.save()


def test_home_sorts_attention_first_then_printing_then_idle(client, world):
    shop = world["ws"]["Shop"]
    base = world["dev"]["Shop"].last_status
    Device.objects.filter(workspace=shop).delete()
    for name, state, online in [("b idle", "standby", True), ("a idle", "complete", True), ("printing", "printing", True),
                                ("offline", "printing", False), ("paused", "paused", True), ("klippy", "offline_klippy", True),
                                ("error", "error", True)]:
        Device.objects.create(workspace=shop, name=name, secret_hash="x", online=online, last_status={**base, "state": state})
    login(client, world["alice"], shop)
    html = client.get(reverse("dashboard:home")).content.decode()
    order = re.findall(r'data-device-name="([^"]+)"', html)
    assert order == ["error", "klippy", "paused", "offline", "printing", "a idle", "b idle"]


def test_home_card_shows_one_status_and_the_reason(client, world):
    d = world["dev"]["Shop"]
    _set(d, last_status={**d.last_status, "state": "paused", "message": "Paused: filament runout"})
    login(client, world["alice"], world["ws"]["Shop"])
    html = client.get(reverse("dashboard:home")).content.decode()
    assert ">Paused<" in html and "Paused: filament runout" in html
    _set(d, last_status={**d.last_status, "state": "offline_klippy"})
    html = client.get(reverse("dashboard:home")).content.decode()
    assert "Printer software not running" in html


def test_home_add_button_only_for_owner_of_current_workspace(client, world):
    login(client, world["alice"], world["ws"]["Club"])  # operator here, owner elsewhere
    html = client.get(reverse("dashboard:home")).content.decode()
    assert reverse("dashboard:add_printer") not in html
    login(client, world["alice"], world["ws"]["Shop"])
    assert reverse("dashboard:add_printer") in client.get(reverse("dashboard:home")).content.decode()


def test_add_printer_explains_view_only_workspace_and_picks_an_owned_one(client, world):
    login(client, world["alice"], world["ws"]["Friends"])
    html = client.get(reverse("dashboard:add_printer")).content.decode()
    assert "only add printers to workspaces where you" in html and "<strong>Friends</strong> is view-only for you" in html
    assert "We've picked <strong>Lab</strong>" in html  # first owned, by name
    assert re.search(r'<option value="%s" selected>' % world["ws"]["Lab"].id, html)


def test_add_printer_code_field_comes_before_the_instructions(client, world):
    login(client, world["alice"], world["ws"]["Shop"])
    html = client.get(reverse("dashboard:add_printer")).content.decode()
    assert "only add printers" not in html
    assert html.index('name="code"') < html.index("How do I get the code?") < html.index("remote.conf")


def test_printer_controls_follow_state(client, world):
    login(client, world["alice"])
    d = world["dev"]["Shop"]
    url = reverse("dashboard:printer", args=[d.id])

    def visible(html):
        tags = re.findall(r'<button[^>]*data-cmd="(print\.(?:pause|resume|cancel))"([^>]*)>', html)
        return {cmd for cmd, rest in tags if not re.search(r"\shidden(\s|$)", rest)}

    assert visible(client.get(url).content.decode()) == {"print.pause", "print.cancel"}
    _set(d, last_status={**d.last_status, "state": "paused"})
    assert visible(client.get(url).content.decode()) == {"print.resume", "print.cancel"}
    for state in ("standby", "error", "offline_klippy"):
        _set(d, last_status={**d.last_status, "state": state})
        assert visible(client.get(url).content.decode()) == set()
    _set(d, online=False, last_status={**d.last_status, "state": "printing"})
    assert visible(client.get(url).content.decode()) == set()


def test_printer_terms_and_offline_last_seen(client, world):
    d = world["dev"]["Shop"]
    _set(d, model="Creator5", agent_version="1.2.0", online=False, last_seen_at=timezone.now() - timedelta(hours=3))
    login(client, world["alice"])
    html = client.get(reverse("dashboard:printer", args=[d.id])).content.decode()
    assert "Remote plugin" in html and "Plugin version" not in html
    assert ">Creator 5<" in html
    assert "Last seen 3 h ago" in html and ">Offline<" in html

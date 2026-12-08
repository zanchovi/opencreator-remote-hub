# Security policy

## Supported versions

Security fixes go into the latest 0.1.x release. Older versions are not patched; please upgrade.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub private vulnerability reporting: open the repository's **Security** tab, choose **Report a vulnerability**, or go directly to <https://github.com/zanchovi/opencreator-remote-hub/security/advisories/new>.

Please do not open a public issue or pull request for a suspected vulnerability.

A useful report includes:

- the affected version (image tag or commit) and how you deployed it (Docker Compose, Kubernetes);
- what you found and its impact (for example: cross-workspace access, privilege escalation, token or key exposure, a way to make a printer run unintended G-code);
- steps or a proof of concept to reproduce it;
- any suggested fix.

This project is maintained by a volunteer. I aim to acknowledge a report within 7 days (best effort), keep you updated as I investigate, and credit you in the advisory if you want that.

## Scope

In scope:

- the hub (the Django application, the MQTT worker and the staff portal);
- the reference deployment configs in this repository (`deploy/`, `k8s/`, the Dockerfile and the EMQX configuration);
- the protocol described in `docs/PROTOCOL.md`.

Out of scope here, and best reported to the projects that own them: EMQX, Klipper, Moonraker, OpenCreator itself, and other third-party dependencies. If a flaw comes from how this repository configures or uses one of them, report it here.

The printer plugin has its own repository and policy: <https://github.com/zanchovi/opencreator-remote>.

## Security model

The hub never trusts a printer with identity, scopes every lookup to the user's workspaces, gives each MQTT client a short-lived, role-scoped JWT whose topic ACL the broker enforces, and revokes broker access immediately when a printer or membership is removed. The staff portal is not mounted on the public deployment and requires TOTP. See [docs/PROTOCOL.md](docs/PROTOCOL.md) (sections 1, 6.2 and 8) and the "Security model" section of the [README](README.md) for the full design.

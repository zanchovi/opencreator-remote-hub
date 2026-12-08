# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-12-07

First release.

### Added

- Django multi-tenant hub with workspaces and owner, operator and viewer roles.
- Printer pairing with codes shown on the printer.
- Role-scoped MQTT JWTs for EMQX 5.8.9, with immediate broker-side revocation.
- Pre-signed file uploads and downloads on S3/R2 or local storage.
- Job tracking with plain-language error messages.
- Optional SMTP notifications (print finished or failed, printer offline).
- Staff portal on a separate admin deployment, with mandatory TOTP.
- Abuse limits and quotas for pairing, uploads, jobs, invites and workspaces.
- Docker Compose and Kubernetes deployments.
- Multi-arch (amd64 and arm64) non-root (uid 10001) images at `ghcr.io/zanchovi/opencreator-remote-hub`, built by GitHub Actions with SBOM and provenance.
- `manage.py backup`: an age-encrypted Postgres dump plus the data volume, to S3/R2 or local disk, with retention; a Kubernetes CronJob component and a Compose `backup` service.
- Dependabot for dependency updates.
- Protocol, self-hosting and Kubernetes documentation.

### Security

- Argon2id password hashing, login lockout, CSRF protection and strict security headers (HSTS, CSP without inline script, `X-Frame-Options: DENY`).
- Every lookup is scoped to the user's workspaces and returns 404 otherwise.
- The hub refuses to start if a configured secret still contains `change-me`.
- EMQX hardened with JWT-only authentication, default deny and per-client rate limits.

[Unreleased]: https://github.com/zanchovi/opencreator-remote-hub/releases/tag/v0.1.0
[0.1.0]: https://github.com/zanchovi/opencreator-remote-hub/releases/tag/v0.1.0

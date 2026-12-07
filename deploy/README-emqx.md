# EMQX notes

## Version: 5.8.9 (pinned, `emqx/emqx:5.8.9`)

EMQX moved to the Business Source License from 5.9 on (the repo `LICENSE` on `master` is BSL 1.1;
the `v5.8.9` tag is Apache-2.0). 5.8.9 is the newest release of the last Apache-2.0 line, so it is
free to self-host with no licence question. I did not rely on BSL terms for a newer version. Moving
to 5.9+ or 6.x needs a licence review first, and a re-run of `tests/broker/run.sh`.

## Config

`emqx/emqx.conf` is mounted as a template and rendered by `emqx/entrypoint.sh`, because EMQX does
not expand environment variables in `emqx.conf`. Only `__SITE_URL__` (the JWT `iss`) is
substituted. The node cookie and dashboard password come from `EMQX_NODE__COOKIE` and
`EMQX_DASHBOARD__DEFAULT_PASSWORD`. The API key comes from `emqx/api_key.bootstrap`
(`api_key.bootstrap_file`, lines of `key:secret:role`, written by `init.sh`).

Verified against 5.8.9 by running it: `authentication[].disconnect_after_expire` (not an `mqtt.*`
key), `refresh_interval` in plain seconds, and the list-form `acl` claim.

## Known behaviour

- EMQX ignores the JWT `kid` header: any token signed by a key in the JWKS is accepted whatever
  `kid` it carries. Tokens signed by unpublished keys are refused. Covered by an `xfail` test.
- Banning a connected client also disconnects it. A kick alone does not revoke (the token still
  works), hence the bans in PROTOCOL.md 1.5.

## Optional: MQTT over TLS on 8883

Not enabled. To enable: provide a certificate and key (for example the ones Caddy obtains,
mounted read-only), add to `emqx.conf`
`listeners.ssl.default { enable = true, bind = "0.0.0.0:8883", ssl_options { certfile = "...", keyfile = "..." } }`,
publish `8883:8883` on the emqx service in `docker-compose.yml` (commented stub there), and set
`MQTT_URL=mqtts://<HUB_DOMAIN>:8883` in `.env`. Renew the certificate files and restart EMQX when
they change.

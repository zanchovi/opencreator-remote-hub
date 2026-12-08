# OpenCreator Remote hub on Kubernetes (k3s)

Kustomize manifests for the hub in namespace `opencreator`: PSA `restricted`, read-only
root filesystems, default-deny NetworkPolicies, Secrets created by hand from git-ignored
env files, a typed-confirmation deploy gate, and a staff portal reachable only over
Tailscale.

The manifests in this directory are **generic**: placeholder hosts, no registry, no pull
secret, no node pinning. Everything specific to one deployment lives in an **overlay**,
which you copy from `overlays/example/` to `overlays/local/` (git-ignored) and edit.

```
Cloudflare (proxied, Full (strict), Transform Rule adds X-Origin-Secret)
  -> Traefik (kube-system), cert opencreator-tls
       /       -> Service web:8000    Deployment web      ROLE=public, 1 replica, release init
       /mqtt   -> Service emqx:8083   Deployment emqx     EMQX 5.8.9, WebSocket listener
Tailscale  -> <ADMIN_HOST> (e.g. hub-admin.<tailnet>.ts.net)
             -> Service opencreator-admin:80 -> Deployment opencreator-admin  ROLE=admin
Deployment worker (manage.py mqtt_worker) -> emqx:1883
StatefulSet postgres (local-path 10Gi)       PVC hub-data (local-path 1Gi, /data)
R2 (S3 API, 443) and SMTP (587) are the only internet egress.
```

| Path | What |
|------|------|
| `base/` | namespace, hub-data PVC, postgres, web, worker, emqx, ingress, certificate, redirect middleware, NetworkPolicies |
| `admin/` | the staff portal Deployment, its Tailscale Ingress and NetworkPolicies. Applied after `base/` |
| `components/app-config/` | ConfigMap `hub-config` and the image name, shared by `base/` and `admin/` |
| `components/site/` | kustomize `replacements` that copy the overlay's hosts (ConfigMap `hub-site`) into every manifest |
| `base/emqx/emqx.conf` | **generated** from `deploy/emqx/emqx.conf` by `make k8s-emqx-conf`, with the iss left as `__SITE_URL__`; never edit it |
| `overlays/example/` | a complete overlay with placeholder values; copy it, don't deploy it |
| `overlays/local/` | **your** overlay. Git-ignored. `make` uses it by default (`K8S_OVERLAY`) |
| `secrets-examples/` | one `*.env.example` per Secret |
| `secrets/` | your filled-in env files. Git-ignored. Never commit, never put in the image |

## Prerequisites

A k3s (or similar) cluster with:

- **Traefik** as the ingress controller (k3s default), with entrypoints `web` and `websecure`;
- **cert-manager** with a `ClusterIssuer` named `letsencrypt-prod` that solves DNS-01 for
  your zone (Cloudflare);
- **external-dns** for Cloudflare (it creates the proxied record from the Ingress);
- the **Tailscale operator** in namespace `tailscale` (IngressClass `tailscale`), for the
  staff portal;
- the **local-path** storage class (k3s default);
- a NetworkPolicy controller (k3s ships one), and pod CIDR `10.42.0.0/16` (k3s default;
  otherwise change `TRUSTED_PROXY_CIDRS` / `FORWARDED_ALLOW_IPS`).

And outside it: a Cloudflare zone for your host, a private R2 bucket, SMTP credentials,
a container registry you can push to, and a tailnet.

## Single-node limitation (read this first)

The hub keeps its MQTT and API signing keys, `state.json` and `blob_hmac.key` in
`DATA_DIR=/data`, and every hub process (web, worker, admin, the release step) must see
the **same files**. Here that is one `local-path` PVC, `hub-data`. `local-path` is
ReadWriteOnce and lives on one node's disk, so **every pod that mounts it runs on that
node**: local-path gives the volume a node affinity, and the overlay can pin all hub pods
(web, worker, opencreator-admin, postgres, emqx) to it explicitly (`site/kustomization.yaml`).
RWO is per node, so pods on that node can share the volume.

Consequences:

- If that node is down or drained, the whole hub is down. Nothing reschedules elsewhere.
- `web` runs **one replica**. There is no PodDisruptionBudget, because `minAvailable: 1`
  of 1 would block node drains.
- Losing that node's disk loses Postgres and the signing keys. See Backups.
- Scaling out would need a shared RWX volume, or the keys moved out of `/data` (into a
  Secret or the database). Both are design changes, not manifest tweaks.

## Your overlay

| Value | Where |
|-------|-------|
| Public host, staff portal tailnet name, From address | `overlays/local/site/hub-site.yaml` (`HOST`, `ADMIN_HOST`, `DEFAULT_FROM_EMAIL`) |
| Registry repository and image tag | `overlays/local/site/kustomization.yaml` (`images`), and `K8S_IMAGE` in `env.mk` |
| Pull secret for a private registry (optional) | `overlays/local/site/kustomization.yaml` (first patch) |
| Node pinning (optional) | `overlays/local/site/kustomization.yaml` (second patch) |
| EMQX conf with your iss | `overlays/local/emqx.conf`, written by `make k8s-emqx-conf` |
| kubeconfig, image repository, `https://<HOST>` | `overlays/local/env.mk` (`K8S_KUBECONFIG`, `K8S_IMAGE`, `K8S_SITE_URL`); environment variables win |
| R2 endpoint, bucket, bucket-scoped token | `secrets/r2.env` |
| The R2 bucket's CORS rule | Cloudflare dashboard (step 4) |
| `CLOUDFLARE_ORIGIN_SECRET`, also typed into the Transform Rule | `secrets/django.env` and Cloudflare (step 6) |
| SMTP credentials | `secrets/smtp.env` |
| A tailnet ACL that lets staff reach `tag:k8s` devices | Tailscale admin |
| The first admin's email and password, and a TOTP app | setup link (step 9) |

Everything else is generated (`openssl rand`) or already decided in `components/app-config`.

`components/site` fills, from `hub-site`: the Ingress hosts, TLS hosts and external-dns
hostname, the Certificate, the http->https redirect's `Host(...)`, both probe `Host`
headers, `SITE_URL`, `MQTT_URL`, `MQTT_WS_URL`, `DJANGO_ALLOWED_HOSTS`, `ADMIN_SITE_URL`,
`CSRF_TRUSTED_ORIGINS`, `DEFAULT_FROM_EMAIL` and the Tailscale device name (the first
label of `ADMIN_HOST`). Rendering `base/` or `admin/` alone shows the placeholders
`hub.example.com` and `hub-admin.example.ts.net`.

## Runbook: first deploy

Run everything from the repository root. The order matters: Secrets before the first
apply, the Transform Rule before you expect public traffic to work.

### 0. One-time repo prerequisite

The image build context is the repository root, so `.dockerignore` must exclude `k8s`
(else `k8s/secrets/*.env` would be copied into the image). `make k8s-build-push` refuses
to build until it does.

### 1. Create your overlay

```sh
cp -R k8s/overlays/example k8s/overlays/local
git check-ignore -v k8s/overlays/local/kustomization.yaml    # must print the .gitignore rule
```

Edit, in `k8s/overlays/local/`:

- `site/hub-site.yaml`: `HOST`, `ADMIN_HOST` and `DEFAULT_FROM_EMAIL`;
- `site/kustomization.yaml`: `newName` (your registry repository), the pull secret name or
  delete that patch, the node name (`kubectl get nodes`) or delete that patch;
- `env.mk`: `K8S_KUBECONFIG`, `K8S_IMAGE` (the same repository as `newName`) and
  `K8S_SITE_URL=https://<HOST>`.

Then write the EMQX conf with your iss and check that everything agrees:

```sh
make k8s-emqx-conf
make k8s-check
```

### 2. Build and push the image to your registry

```sh
git status                    # clean; the tag is the commit's short sha
docker login <your registry>
make k8s-build-push           # buildx linux/amd64 -> $K8S_IMAGE:<sha>
make k8s-set-tag K8S_TAG=<sha printed above>   # edits overlays/local/site/kustomization.yaml
```

`make k8s-build-push` refuses a dirty tree. `ALLOW_DIRTY=1` builds anyway and tags
`<sha>-dirty`. `K8S_PLATFORM` (default `linux/amd64`) must match your nodes.

### 3. Namespace and Secrets

```sh
kubectl apply -f k8s/base/namespace.yaml        # PSA restricted labels

mkdir -p k8s/secrets && chmod 700 k8s/secrets
for f in django postgres emqx r2 smtp; do cp k8s/secrets-examples/$f.env.example k8s/secrets/$f.env; done
# fill them in: openssl rand -hex 32 / -hex 24 as each file says; r2.env from step 4

kubectl -n opencreator create secret generic opencreator-django   --from-env-file=k8s/secrets/django.env
kubectl -n opencreator create secret generic opencreator-postgres --from-env-file=k8s/secrets/postgres.env
kubectl -n opencreator create secret generic opencreator-emqx     --from-env-file=k8s/secrets/emqx.env
kubectl -n opencreator create secret generic opencreator-r2       --from-env-file=k8s/secrets/r2.env
kubectl -n opencreator create secret generic opencreator-smtp     --from-env-file=k8s/secrets/smtp.env

# Only for a private registry; the name must match the overlay's pull-secret patch.
kubectl -n opencreator create secret docker-registry registry-pull \
  --docker-server=<your registry> --docker-username=<user> --docker-password=<token>

kubectl -n opencreator get secrets
```

If an SMTP or pull Secret already exists in another namespace of the cluster, you can copy
it instead of retyping it (values are never printed):

```sh
kubectl -n <other-namespace> get secret <name> -o json \
  | jq '{apiVersion, kind, type, data, metadata: {name: "opencreator-smtp", namespace: "opencreator"}}' \
  | kubectl create -f -
```

`kubectl create` (not `apply`) keeps the values out of a `last-applied-configuration`
annotation. If the SMTP Secret carries a `DEFAULT_FROM_EMAIL`, `hub-config` overrides it
with `hub-site`'s, because the ConfigMap is loaded after the Secret.

### 4. R2 bucket

Create a private bucket, a token with Object Read & Write on that bucket only, and the
CORS rule from `docs/SELF-HOSTING.md` section 7 with
`"AllowedOrigins": ["https://<HOST>"]`.

### 5. Check what will be applied

```sh
make k8s-render | less        # no cluster access
make k8s-diff                 # read-only diff against the cluster
```

### 6. Cloudflare (your zone)

- SSL/TLS mode **Full (strict)**.
- **Rules, Transform Rules, Modify Request Header**, a new rule:
  - when: `http.host eq "<HOST>"`
  - then: **Set static** header `X-Origin-Secret` to the `CLOUDFLARE_ORIGIN_SECRET` from
    `k8s/secrets/django.env`.

  Use one rule (and one secret) per host. Until the rule exists, every public request
  except `/healthz` and `/.well-known/jwks.json` gets a 403 from the app.
- Network, **WebSockets on** (the default). MQTT runs over WSS at `/mqtt`.

The DNS record is created by external-dns from the Ingress (proxied). Nothing to add by hand.

### 7. Deploy

```sh
make k8s-deploy
```

The command shows the kubeconfig, context, overlay, image and both diffs. You type
`opencreator`, and then it runs `kubectl apply -k k8s/overlays/local`, `kubectl apply -k
k8s/overlays/local/admin`, and waits for postgres, web, emqx, worker and
opencreator-admin to roll out. It refuses an image tag of `CHANGE-ME`.

On the first start, web's `release` initContainer may restart once or twice while
Postgres initialises. EMQX waits (`wait-for-jwks`) until web serves its JWKS, and
worker and opencreator-admin wait (`wait-for-release`) until the migrations are applied.

### 8. Verify

```sh
kubectl -n opencreator get pods,pvc,certificate,ingress
kubectl -n opencreator get certificate opencreator      # READY True (DNS-01 takes a minute or two;
                                                        # until then Cloudflare shows 526)
curl -sS https://<HOST>/healthz                         # {"ok": true}
curl -sS -o /dev/null -w '%{http_code}\n' https://<HOST>/   # not 403 => Transform Rule works
kubectl -n opencreator logs deploy/emqx | tail          # no failed_to_request_jwks
```

### 9. Create the first admin

```sh
kubectl -n opencreator logs deploy/web -c release
# First start: create the admin at https://<HOST>/accounts/setup/<token>/
```

Open the link and choose the email and password. The link works once. Every web
restart or rollout issues a new link while no staff user exists, so always use the
newest pod's log.

### 10. Staff portal and TOTP (over Tailscale)

From a device on the tailnet, browse to `https://<ADMIN_HOST>/staff/`. The first request
can take a few seconds while the proxy gets its certificate. Sign in with the account from
step 9, scan the QR code, confirm a code, and save the recovery codes. TOTP is mandatory,
and staff sessions last 12 hours.

### 11. Email and invites

```sh
kubectl -n opencreator exec deploy/web -- python manage.py sendtestemail you@example.com
kubectl -n opencreator exec deploy/web -- python manage.py create_invite --email friend@example.com
```

## Upgrades

```sh
make k8s-build-push && make k8s-set-tag K8S_TAG=<sha>
make k8s-deploy
```

The web rollout migrates in `release`. The new web pod starts beside the old one on the
same node, so the site stays up. Worker and emqx use `Recreate`: they stop before the new
pod starts, because two workers would each handle every message, and two unclustered
brokers would split clients between them. Expect a few seconds of MQTT reconnects.

If you change `deploy/emqx/emqx.conf`, run `make k8s-emqx-conf` (it rewrites both the
generic copy in `base/` and your overlay's). `k8s-render`, `k8s-diff` and `k8s-deploy`
refuse to run while either is stale. Do not bump EMQX past 5.8.9 without the licence
review in `deploy/README-emqx.md`.

To work with a different overlay, pass `K8S_OVERLAY=<dir>`; its `env.mk` is read instead.

## Operations

- **Rotate MQTT keys:** `kubectl -n opencreator exec deploy/web -- python manage.py rotate_mqtt_keys`
  (docs/SELF-HOSTING.md section 11).
- **EMQX API (break-glass):** `kubectl -n opencreator port-forward svc/emqx 18083`. It is never exposed otherwise.
- **Staff portal without Tailscale (break-glass):** `kubectl -n opencreator port-forward svc/opencreator-admin 8001:80`.
  Plain http only gets redirects, because the app needs `X-Forwarded-Proto: https`. Put a
  local TLS proxy in front, and add `localhost` to `DJANGO_ALLOWED_HOSTS` in your overlay
  temporarily.

## Backups

Optional nightly encrypted backup: CronJob `backup` (`components/backup`, 03:17 UTC; Postgres
dump plus `/data`, age-encrypted, uploaded to the R2 bucket under `_backups/`, 14 days kept).
Enable it by listing the component **before** `site` in your overlay and adding a
`backup-config` ConfigMap with `BACKUP_AGE_RECIPIENTS` (your age public key); see
`overlays/example/kustomization.yaml`, which also pins the CronJob to the hub node. Key
generation, retention and the restore runbook are in `docs/SELF-HOSTING.md`, "Backups and
restore". Run one now:

```sh
kubectl -n opencreator create job --from=cronjob/backup backup-manual-$(date +%s)
kubectl -n opencreator logs -f job/backup-manual-<id>
```

Without the component, by hand:

```sh
kubectl -n opencreator exec postgres-0 -- pg_dump -U app app | gzip > ocr-db-$(date +%F).sql.gz
kubectl -n opencreator exec deploy/web -- tar czf - -C /data . > ocr-data-$(date +%F).tgz   # private keys
```

Also keep `k8s/secrets/*.env` and `k8s/overlays/local/`. EMQX's emptyDir holds only
retained status messages, which printers republish.

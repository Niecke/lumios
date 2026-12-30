# Deploying Lumios

Merges to `main` reach staging, release tags reach production, both on the
Talos cluster and both through Flux. Nothing pushes: the cluster pulls, so no
GitHub workflow holds cluster credentials and the Kubernetes API stays
unpublished.

```
merge to main
  ├─ promote.yml           retags the tested image digest, commits sha-<short>
  │                        into deploy/flux/staging/helmrelease.yaml
  └─ source-controller     fetches the commit
       ├─ kustomize-ctrl   applies deploy/flux/prod-talos/ (production) and
       │                   deploy/flux/staging-talos/ (staging) — so the
       │                   committed tag reaches the HelmRelease objects
       └─ helm-controller  re-renders charts/lumios, upgrades staging

merge the release-please pull request → tag vX.Y.Z
  └─ release.yml           retags sha-<short> as X.Y.Z, X.Y, X, stable,
                           pushes charts/lumios as the OCI chart X.Y.Z,
                           signs both and attests the SBOMs (cosign keyless),
                           commits X.Y.Z into deploy/flux/prod/ — images in
                           helmrelease.yaml, chart in ocirepository.yaml
```

Production and staging run on the Talos cluster (see "Production (Talos)" and
"Staging (Talos, private)"):

| | Namespace | Hosts | Chart from | Image tag written by |
|---|---|---|---|---|
| `deploy/flux/staging/` | `lumios-staging` | `lumios-staging`, `lumios-app-staging`, `lumios-api-staging` (`.niecke-it.de`) | `charts/lumios` on `main` | `promote.yml`, every merge. Values and image tags of the staging, included by `staging-talos/` |
| `deploy/flux/prod/` | `lumios` | `lumios.at`, `app.lumios.at`, `api.lumios.at`; the old `lumios`, `lumios-app`, `lumios-api` (`.niecke-it.de`) and `www.lumios.at` redirect permanently to them (`ingress.redirects`) | `oci://ghcr.io/niecke/lumios/charts/lumios`, pinned to the release | `release.yml`, every `vX.Y.Z` tag. Values and tags of production, included by `prod-talos/` |
| `deploy/flux/prod-talos/` | `lumios` on the Talos cluster | same as `prod/` | same as `prod/` | the same as `prod/`, via `release.yml`; this is production |
| `deploy/flux/staging-talos/` | `lumios-staging` on the Talos cluster | same as `staging/` | `charts/lumios` on `main` | the same as `staging/`, via `promote.yml`; this is the staging |

`prod-talos/` and `staging-talos/` are the two entry points, each with its own
Flux Kustomization. They never include each other.

The kustomize step is not optional. A HelmRelease is a cluster object; editing
its manifest in git changes nothing until something applies it. Without that
controller the images get tagged, the sha lands in git, and the cluster silently
keeps running the previous release.

## What the chart deploys

| Workload | Kind | Notes |
|---|---|---|
| `backend` | Deployment + Service `:8080` | Runs `entrypoint.py` with `RUN_MIGRATIONS=false`: waits for the database, starts Gunicorn, never migrates. 2 replicas in production, 1 in staging. |
| `migrate-install` / `migrate` | `migrate-install`: regular Job, rendered on a first install only; `migrate`: Helm `pre-upgrade` hook Job | The backend image, `entrypoint.py migrate`: runs `flask db upgrade` once per release, waiting up to 2.5 minutes for PostgreSQL first. A failed upgrade is not retried; the Job has `backoffLimit: 0` and a 300 s deadline, and the HelmReleases set `timeout: 10m`. The install Job runs while Helm waits (a `post-install` hook would deadlock: the backend and workers are only ready once the schema exists) and reads the backend Secret; the hook has its own hook Secret. A failed Job fails the release, and `remediateLastFailure` rolls it back. |
| `postgres-exporter-role` | Helm `post-install,post-upgrade` hook Job, rendered only when `monitoring.exporterUser.secretName` is set (staging and production set `postgres-exporter`) | Creates or updates the read-only PostgreSQL role `postgres_exporter` (member of `pg_monitor`) for the cluster's Postgres exporter (Niecke/infrastructure#227). The password comes from the Secret `postgres-exporter`, key `password`, which Terraform makes in the release namespace; the Job never prints it. Changing the Secret does not start a Helm upgrade (Flux only upgrades when the chart revision or the values change), so after rotating it run `flux reconcile hr <name> --force` to reset the role's password. It is a post hook because the regular Postgres Secret exists by then and the pods get ready through `migrate-install`, so it cannot deadlock the install. If the Secret is missing (or its key is wrong), the Job fails after 120 s and the release is rolled back although the migration has already run: create the Secret in both namespaces before the release that contains this Job is deployed. Production gets the Job with the next release. |
| `worker-default`, `worker-video` | one Deployment each | The backend image, `entrypoint.py worker --queue <name> --concurrency <n>`: background jobs from the Procrastinate queue in PostgreSQL. `default` (4 jobs at once, small) runs short jobs and the stalled-job recovery; `video` (one job at a time, 512Mi limit, `lumios-video` priority class in production) runs the ffmpeg thumbnail extraction. Each worker's `/tmp` is an `emptyDir` limited by `workers.<name>.tmpSizeLimit` (video `512Mi`, others `64Mi`); past it the pod is evicted. Probes are HTTP on port 8081, served by a thread in the worker (no exec probe): `/live` (database answered recently, schema irrelevant) for startup and liveness, `/ready` (schema at or past the code's head) for readiness. Values: `workers.<name>` in `charts/lumios/values.yaml`. |
| `worker-photo` | Deployment, on (`workers.photo.enabled: true`) | The `photo` queue, one job at a time: the thumbnail and watermarked preview of every uploaded photo (`process_photo`; the upload request only stores the original), watermark runs over a library (`apply_library_watermark`, one `process_photo` job per photo) and library cover generation. Memory measured for the worst accepted upload (89.5 MP, file of 10 MB or more, so the downscaled preview path): ~1.1 GiB peak RSS for one job (~175 MiB baseline + ~930 MiB; a 50 MP camera JPEG needs ~520 MiB, a small file of 89.5 MP ~350 MiB), hence `requests.memory: 1152Mi`, `limits.memory: 1536Mi` and `concurrency: 1`; a higher concurrency needs about 930Mi more limit per job. Photos stay `processing` (hidden from customers) while this worker is down. |
| `worker-export` | Deployment, on (`workers.export.enabled: true`) | The `export` queue, one job at a time: GDPR exports (`gdpr_export`), which stream the account's files into ZIPs in object storage for up to hours. On their own queue so a long export never holds back the photo jobs. Memory is the worker baseline plus one 8 MiB upload part: `requests.memory: 256Mi`, `limits.memory: 384Mi`. A queued export waits while this worker is down. |
| `frontend` | Deployment + Service `:8080` | nginx; proxies `/api/` to the backend Service inside the cluster (buffering request and response bodies). It passes `X-Forwarded-For` on unchanged (`BACKEND_FORWARDED_FOR=$http_x_forwarded_for`), so Traefik is the only proxy that appends to it on both hosts (`TRUSTED_PROXY_COUNT=1`, while Cloudflare does not proxy, see #492). Move the frontend and backend image tags together: a backend that keys on the right-most entry behind an old frontend image (which appends) would key every SPA user on the Traefik pod IP. |
| `landingpage` | Deployment + Service `:8080` | nginx; `APP_URL` and `BACKEND_URL` are substituted at start. |
| `postgres` | StatefulSet + Service `:5432` | One replica, PVC on the environment's StorageClass (`hcloud-volumes` on Talos). |
| `redis` | Deployment + Service `:6379` | Sessions and rate limits. No persistence. |
| `purge-deleted-accounts`, `purge-audit-logs`, `purge-notifications` | one CronJob each | The backend image, daily at 02:00 UTC. Replaces the Cloud Run cleanup job. |
| `apply_agb_acceptance` | periodic task on the `default` worker, no CronJob | Daily at 03:00 UTC (`worker.py`, logic in `services/agb.py`): applies AGB notices whose effective date has passed. Manual run: `flask apply-agb-acceptance`. Keep `worker-default` enabled. |
| `backup-database`, `backup-photos` | one CronJob each, **off in staging** | The `backup` image (`backup/`): a daily `pg_dump` and a mirror of the object storage, both shipped to GCS and reported to healthchecks.io. See "Backup and disaster recovery". |
| ServiceAccount `lumios`, `lumios-migrate` | ServiceAccount; `lumios-migrate` is a `pre-upgrade` hook (weight -10, before the hook Job) | Every pod runs as `lumios` (the `pre-upgrade` migrate hook as `lumios-migrate`, which must exist before the hook runs), with `automountServiceAccountToken: false` on the account and the pod: no pod gets a Kubernetes API token. The chart has no Role or RoleBinding. |
| Ingress | one per host, plus Traefik Middlewares | cert-manager issues one certificate per host. |
| PodDisruptionBudget, spread | one PDB per Deployment with more than one replica | `highAvailability` in `charts/lumios/values.yaml`: a Deployment with `replicas` > 1 (backend, frontend, landingpage in production; any scaled worker) gets `topologySpreadConstraints` on `kubernetes.io/hostname` (`maxSkew: 1`, `whenUnsatisfiable: ScheduleAnyway`, `matchLabelKeys: [pod-template-hash]`, so a rollout spreads the new ReplicaSet on its own and a small cluster still schedules every pod) and a `policy/v1` PodDisruptionBudget with `maxUnavailable: 1`, so a node drain evicts its replicas one after the other. `unhealthyPodEvictionPolicy: AlwaysAllow` lets a drain evict pods that are not Ready (e.g. all backend pods while Postgres is down), so the PDB never blocks a drain while the app is already down. Single-replica Deployments, Postgres and Redis get neither. |

Uploaded photos and videos are checked inside the existing `worker-photo` and
`worker-video` pods (`services/scan.py`, #523): no scanner pod, no new value, no
external service. The photo check decodes the stored original once, in full,
before the preview step: at most 64 MP, about 256 MiB for a 4-channel image,
freed before the preview is built. The peak of a job stays the preview step's
figure above, so `worker-photo`'s limits are unchanged (an estimate from the
pixel limit, not a measurement). The video check reads the first 16 bytes of the
downloaded file and the output of the `ffmpeg -i` call the job already makes;
every ffmpeg call runs with `-protocol_whitelist file` and a container
`-format_whitelist`, and `worker-video` is unchanged too. Video uploads now go
to a staging key `photos/<user>/<library>/uploads/`; the video worker writes the
checked bytes to `originals/` and deletes the staging object. Rejected originals stay
in the same bucket under `photos/<user>/<library>/quarantine/` and are listed on
`/admin/workers` under **Rejected uploads**.

Staging (on the Talos cluster) redeploys on two kinds of commit on `main`:

- a chart change under `charts/lumios/` — picked up because the staging
  HelmRelease sets `reconcileStrategy: Revision`
- a new image — `promote.yml` writes `sha-<short>` into the staging HelmRelease

Production redeploys only on `release.yml`'s `Deploy X.Y.Z to production`
commit, which moves the chart and the images together.

## Production (Talos)

Production runs on the Talos cluster (Niecke/infrastructure#209) in the
namespace `lumios`, on the hosts `lumios.at`, `app.lumios.at` and
`api.lumios.at` and the bucket `lumios-prod` (nbg1). The old hosts `lumios`,
`lumios-app` and `lumios-api` (`.niecke-it.de`) and `www.lumios.at` answer
with a permanent redirect to the same path on the new host
(`ingress.redirects` in `prod/helmrelease.yaml`).

The Google OAuth clients (backend and frontend) need `https://app.lumios.at`
and `https://api.lumios.at` as JavaScript origins and
`https://api.lumios.at/auth/callback` as redirect URI. Keep the old
`.niecke-it.de` entries as long as the redirects exist. The cluster itself, cert-manager
with the ClusterIssuer `letsencrypt-dns01`, Flux and the public Traefik
(`traefik-public`) come from
[Niecke/infrastructure](https://github.com/Niecke/infrastructure); this
repository only adds what runs on top.

`deploy/flux/prod-talos/` holds the entry point: the Kustomization
`lumios-prod-talos` and `../prod` as a resource. `helmrelease-patch.yaml`
overrides only what Talos needs: `ingress.className: traefik-public`,
`ingress.tls.clusterIssuer: letsencrypt-dns01`,
`postgres.storage.storageClass: hcloud-volumes` and
`postgres.storage.size: 10Gi`. Everything else, the image and chart tags
included, comes from `prod/`, so `release.yml` reaches production. The
namespace `lumios` and the GitRepository `lumios` belong to
`lumios-staging-talos`, so `staging-talos/` is bootstrapped first.

### The bucket

Create the bucket, its access key and pick its location before the first
deploy. The backend never creates a bucket: at startup `entrypoint.py` runs
`flask check-storage`, a `HeadBucket` on `s3.bucket`, and the container exits
before Gunicorn starts when the bucket is missing or the endpoint or key cannot
reach it. Each attempt gives up after 10 seconds (connect and read). A 4xx
answer (missing bucket, wrong key, wrong region) and a configuration error
such as missing credentials fail at once; connection errors, timeouts,
5xx and throttling (including 429) are retried, six attempts five seconds apart, so the
check ends within about two and a half minutes, inside the startup probe
(300 s). The log line names the bucket and the endpoint, never the keys. Such a pod never becomes ready, so a
rollout with a wrong bucket name, endpoint, region or key leaves the old pods
serving and Flux rolls the release back. `STORAGE_STARTUP_CHECK=false` skips
the check (local use only). With `DEBUG=true` the check also sets the dev CORS
rule on the bucket that the browser's presigned video PUT needs, so skipping it
locally skips that rule too.

Set `s3.region` (rendered as `S3_REGION` for the backend, workers and
CronJobs) to the bucket's location: requests are signed for that region, and
Hetzner Object Storage expects `nbg1`, `fsn1` or `hel1`, not the chart default
`auto`. All environments use `nbg1`, set in `prod/helmrelease.yaml` and
`staging/helmrelease.yaml`.

### The credentials Secret

The one thing that is never in git. It carries the same YAML a local
`values-secrets.yaml` would, and Flux merges it underneath the HelmRelease's
inline values.

```bash
cat > /tmp/values.yaml <<EOF
postgres:
  password: $(openssl rand -base64 24)
redis:
  password: $(openssl rand -hex 24)
s3:
  endpointUrl: https://<object storage endpoint>
  accessKey: ...
  secretKey: ...
backend:
  secretKey: $(openssl rand -hex 32)
  jwtSecret: $(openssl rand -hex 32)
  google:
    clientId: ...
    frontendClientId: ...
    clientSecret: ...
  mail:
    brevoApiKey: ...
    adminEmail: ...
# Off-site backups (see "Backup and disaster recovery"); two keys, two checks
backup:
  database:
    gcs:
      accessKey: ...
      secretKey: ...
    healthcheckUrl: https://hc-ping.com/<uuid>
  photos:
    gcs:
      accessKey: ...
      secretKey: ...
    healthcheckUrl: https://hc-ping.com/<uuid>
# Optional, error tracking (see "Error tracking with Sentry")
sentry:
  backendDsn: https://<key>@<org>.ingest.de.sentry.io/<backend-project>
  frontendDsn: https://<key>@<org>.ingest.de.sentry.io/<frontend-project>
EOF

# The namespace lumios belongs to lumios-staging-talos. On a fresh cluster
# bootstrap the staging first (see below), or create the namespace here:
kubectl get namespace lumios || kubectl apply -k deploy/flux/staging-talos/
kubectl -n lumios create secret generic lumios-values \
  --from-file=values.yaml=/tmp/values.yaml

shred -u /tmp/values.yaml
```

The chart splits these values into two Secrets: `lumios-backend` for the
backend and the install migration Job, and the reduced `lumios-worker` for the
workers and the cleanup CronJobs. The latter carries no Google client secret
and no backup keys, and placeholder `SECRET_KEY`/`JWT_SECRET` values instead of
the real ones (see `charts/lumios/templates/worker-secret.yaml`).

Put every value in a password manager before deleting the file.
`postgres.password` cannot be rotated by re-running this: Postgres sets it when
it first initialises the volume, and changing it afterwards leaves the backend
with a password the database rejects. Change it with `ALTER USER` first, then
update the Secret.
`redis.password` is Redis's `requirepass` and is sent to the backend in
`REDIS_URL`. Rotating it is an edit of the Secret plus a Flux reconcile, which
restarts Redis and logs everybody out. Generate it with `openssl rand -hex`.

Then bootstrap the entry points, once, with the Talos kubeconfig. The staging
first: it owns the `lumios` namespace and the GitRepository that production
reads from.

```bash
# -k, not -f: kustomization.yaml is a kustomize build file, not a cluster
# resource, and `apply -f` would try to POST it to the API.
kubectl apply -k deploy/flux/staging-talos/
kubectl apply -k deploy/flux/prod-talos/
flux -n lumios get kustomization lumios-prod-talos
flux -n lumios get helmrelease lumios
```

From then on `lumios-prod-talos` manages everything in
`deploy/flux/prod-talos/`, itself included, so later changes go through git.
To stop it applying git for a while (the HelmRelease keeps running):

```bash
flux -n lumios suspend kustomization lumios-prod-talos
# ... and when done
flux -n lumios resume kustomization lumios-prod-talos
```

Until the first release exists, `deploy/flux/prod/` points at chart and image
tag `0.1.0`, which have no package behind them: the production HelmRelease
reports not-ready and nothing runs. That is expected. The first `vX.Y.Z` tag
fills both in. Staging likewise starts on the placeholder tag `sha-0000000`
until the first promotion after this lands.

## Staging setup

The staging runs on the private Talos cluster only, see "Staging (Talos,
private)" for bootstrap and Secrets. It has its cleanup CronJobs switched off,
runs at a negative priority so the kubelet evicts it before production, and is
sized small. It runs the same images as production; the frontend's Google
client id, landing-page links and app URL are set per environment at runtime
(`/config.js`, written from the container's environment). It uses the bucket
`lumios-staging` (location `nbg1`), with a key that cannot reach the
production bucket.

## Staging (Talos, private)

The staging runs on the private Talos cluster; there is no second staging. It
uses the hosts `lumios-staging`, `lumios-app-staging` and `lumios-api-staging`
(`.niecke-it.de`) and the bucket `lumios-staging`.

`deploy/flux/staging-talos/` holds the entry point: the `lumios` namespace for
the Flux source, a GitRepository, the Kustomization `lumios-staging-talos`, and
`../staging` as a resource. `helmrelease-patch.yaml` overrides only what Talos
needs: `ingress.tls.clusterIssuer: letsencrypt-dns01`,
`postgres.storage.storageClass: hcloud-volumes`, `postgres.storage.size: 10Gi`
and an empty `ingress.basicAuth.secretName`. Everything else, the image tags
included, comes from `staging/helmrelease.yaml`, so `promote.yml` reaches the
staging.

Bootstrap, once, with the Talos kubeconfig:

```bash
kubectl apply -k deploy/flux/staging-talos/
```

After that Flux keeps it in sync with `main`. `prod-talos/` and
`staging-talos/` never include each other.

History: the staging moved from k3s to Talos in #602/#616; the DNS records were
repointed (Niecke/infrastructure#172, 2026-11-11) and `staging` was dropped from
`deploy/flux/kustomization.yaml` in #625, whose prune removed the k3s staging.
Production moved to Talos in #714, and the k3s entry point was removed in #717.

**Hosts.** They come only from `ingress.hosts`. `PUBLIC_BASE_URL`,
`FRONTEND_URL` and `LANDINGPAGE_URL` are derived from them in
`charts/lumios/templates/_helpers.tpl`, and the frontend's `/config.js` URLs in
`charts/lumios/templates/frontend.yaml`. Because hosts and bucket are unchanged,
the bucket CORS rule (see "CORS on the bucket") and the Google OAuth origins and
redirect URIs need no change.

**Secrets by hand**, in `lumios-staging` (Niecke/infrastructure runbook §10):
`lumios-values`, the credentials Secret in the same shape as production's, all
values specific to the staging (bucket `lumios-staging`):

```bash
kubectl -n lumios-staging create secret generic lumios-values \
  --from-file=values.yaml=/tmp/values.yaml
```

There is no Basic Auth Secret: `ingress.basicAuth.secretName` is empty on Talos.

**Keep it private.** The staging is reachable only through the VPN, so Basic
Auth is off. With a public DNS target the landing page and the frontend would
be open: keep the records on the private load balancer.

## Releasing

release-please keeps a `chore(main): release X.Y.Z` pull request open against
`main`. Merging it is the production decision: `promote.yml` retags the images,
release-please tags `vX.Y.Z`, and `release.yml` retags `sha-<short>` as `X.Y.Z`,
packages `charts/lumios` and pushes it to `oci://ghcr.io/niecke/lumios/charts`,
signs everything, and commits `Deploy X.Y.Z to production` into
`deploy/flux/prod/`.

**Before the release that first ships the backup:** add the `backup.*` keys
(`backup.database.gcs`, `backup.photos.gcs`, the healthcheck URLs) and
`s3.endpointUrl` to `lumios-values` and roll the Secret out first, see "Backup
and disaster recovery". The chart requires them while `backup.enabled` is true,
so without them the production HelmRelease fails and the app release with it.
`deploy/flux/prod/helmrelease.yaml` has no `backup.image.tag` until then;
`release.yml` adds it with the other tags.

**Before the release that first ships `worker-export`:** GDPR exports move from
the `photo` queue to the new `export` queue, but Procrastinate keeps the queue
name in the job row, so an export queued (or waiting for a retry) before the
rollout would still run on `worker-photo` and hold back photo processing for
its whole length. Check that none waits, or move them, in the database:

```sql
UPDATE procrastinate_jobs SET queue_name = 'export'
 WHERE task_name = 'gdpr_export' AND status = 'todo';
```

### Rolling back

```bash
# flips production's images and chart back to the previous release
git revert <Deploy X.Y.Z to production commit>   # through a pull request
```

Or edit the three image tags in `deploy/flux/prod/helmrelease.yaml` and the
chart tag in `deploy/flux/prod/ocirepository.yaml` directly — keep all four on
the same release — then:

```bash
flux -n lumios reconcile helmrelease lumios --with-source
```

To freeze the cluster where it stands: `flux -n lumios suspend helmrelease lumios`.

> [!WARNING]
> Migrations run in the `migrate` hook Job before an upgrade touches the backend (on a first install in the `migrate-install` Job),
> and do not roll back with the image.
> Every Alembic migration has to work with release N−1: add and backfill in one
> release, stop writing the old column in the next, drop it in a third.

## Operating it

```bash
flux -n lumios get helmrelease lumios                         # what is deployed, and whether it reconciled
flux -n lumios reconcile helmrelease lumios --with-source     # don't wait for the interval
flux -n lumios events --for HelmRelease/lumios                # why an upgrade failed
helm -n lumios history lumios                                 # rollback targets
kubectl -n lumios logs deploy/lumios-backend                  # JSON lines
kubectl -n lumios logs job/lumios-migrate                     # the last release's migration run
kubectl -n lumios logs deploy/lumios-worker-video             # a pipeline's worker (worker-default, worker-photo, worker-export)
kubectl -n lumios exec deploy/lumios-worker-default -- /usr/bin/python3 -m procrastinate --app=worker.worker_app shell   # list/retry/cancel jobs
```

Jobs live in PostgreSQL (`procrastinate_jobs`), so a restarted backend or worker
loses none. A job that fails is retried with backoff; after its last attempt it
stays in status `failed` (the dead letter) and, for a video, the video is marked
`failed`. A job whose worker died is retried by the recovery task of the
`default` worker within about 5 minutes. To run a failed job again, retry it from
the shell above (`retry <job id>`). Postgres is the queue: a Postgres restart
pauses the workers, nothing is lost.

To confirm that the pods really run the new build, open `/admin/system` as an
admin: it shows the version, commit and build time of the backend, frontend and
landing page, warns when their commits differ (a half-done rollout), and checks
PostgreSQL, Redis and the bucket. Without a login, `GET /version` on the backend
returns the same `commit`, `version` and `built_at` as JSON (the frontend and
landing page serve `/version.json`).

```bash
curl -s https://<backend-host>/version
```

A failed upgrade is retried three times and then rolled back
(`remediateLastFailure`), so a bad merge leaves the previous release running
rather than a half-applied one.

If an upgrade times out mid-flight, Helm can be left claiming an operation is
still running. `helm -n lumios list -a` shows `pending-upgrade` when that has
happened; `helm -n lumios rollback lumios` clears it, then reconcile.

`flux resume` and `flux reconcile` block while watching. Ctrl-C only stops the
watching — pass `--wait=false` to skip it.

### Rotating a secret

Edit the values in the Secret and reconcile; the backend's credentials checksum
rolls its pods.

```bash
kubectl -n lumios get secret lumios-values \
  -o jsonpath='{.data.values\.yaml}' | base64 -d > /tmp/values.yaml
$EDITOR /tmp/values.yaml
kubectl -n lumios create secret generic lumios-values \
  --from-file=values.yaml=/tmp/values.yaml --dry-run=client -o yaml \
  | kubectl apply -f -
shred -u /tmp/values.yaml
flux -n lumios reconcile helmrelease lumios
```

Rotating `backend.jwtSecret` signs every photographer out; `backend.secretKey`
invalidates sessions and CSRF tokens.

### Video uploads

Two plain chart values control them, set in the HelmRelease `values` of each
environment (`deploy/flux/<env>/helmrelease.yaml`), not in the `lumios-values`
Secret, because neither is a secret:

| Value | Default | Becomes |
|---|---|---|
| `backend.videoUploadsEnabled` | `false` | `VIDEO_UPLOADS_ENABLED` |
| `backend.maxVideoFileSize` | `209715200` (200 MB, in bytes) | `MAX_VIDEO_FILE_SIZE` |

The backend and all worker Deployments get both through `lumios.backendEnv`.
With the flag off every video route answers 501 and the frontend hides the
video UI. Staging and production both set it to `true` (production from chart 0.5.0).

Unlike the Secret keys, which only roll the pods through the credentials
checksum, a plain env value sits in the Deployment's pod template: changing it
rolls the backend and the worker pods on the next reconcile.

#### CORS on the bucket

The browser PUTs the video straight to a presigned URL on
`S3_PUBLIC_ENDPOINT_URL`, so the bucket needs a CORS rule that allows `PUT` and
the `Content-Type` header from the frontend origin. Without it the browser's
preflight fails and no upload starts. The rule also needs `GET`: on phones the
customer gallery's share button ("Save to Photos") fetches the photo from the
bucket. Without it customers only get the plain download link. It is a bucket
setting at the storage provider: nothing in the cluster, this repository or
Terraform configures it. `put-bucket-cors` replaces the whole configuration, so
always keep both methods.

Check the current Hetzner Object Storage documentation for CORS support before
relying on this. The S3 API route works with any S3 tool; the Hetzner Console
has no CORS settings, so apply it with the bucket's access key:

```bash
cat > cors.json <<'EOF2'
{
  "CORSRules": [{
    "AllowedOrigins": ["https://app.lumios.at", "https://lumios-app.niecke-it.de"],
    "AllowedMethods": ["GET", "PUT"],
    "AllowedHeaders": ["Content-Type"],
    "MaxAgeSeconds": 3600
  }]
}
EOF2
# Production bucket lumios-prod (nbg1). The owner has set this rule already,
# so it allows https://app.lumios.at; the old origin stays while
# lumios-app.niecke-it.de still redirects to app.lumios.at.
# Staging bucket lumios-staging (Talos kubeconfig for any kubectl): use https://lumios-app-staging.niecke-it.de
aws s3api put-bucket-cors --bucket lumios-prod \
  --endpoint-url https://<region>.your-objectstorage.com \
  --cors-configuration file://cors.json
```

A change can take up to 15 minutes to reach the whole storage cluster. Test the
preflight (expect `200`/`204` with `access-control-allow-origin` in the answer):

```bash
curl -si -X OPTIONS "https://<region>.your-objectstorage.com/lumios-prod/cors-test" \
  -H "Origin: https://app.lumios.at" \
  -H "Access-Control-Request-Method: PUT" \
  -H "Access-Control-Request-Headers: content-type" | head -20

# The same for GET (share button of the customer gallery)
curl -si -X OPTIONS "https://<region>.your-objectstorage.com/lumios-prod/cors-test" \
  -H "Origin: https://app.lumios.at" \
  -H "Access-Control-Request-Method: GET" | head -20
```

#### Switching it on in production

Done: production has video uploads on from release 0.5.0. The steps were:

1. Merge the video bug fixes of #533 (done).
2. Release a chart that contains these values, release-please PR (done, 0.5.0).
3. Apply the CORS rule to the production bucket (`lumios-prod`) and check it with the preflight
   (done).
4. In staging (CORS on `lumios-staging` first), upload a real video, including a
   large one, and wait for status `ready` (done).
5. `backend.videoUploadsEnabled: true` is set in
   `deploy/flux/prod/helmrelease.yaml` (#575). After the reconcile the pods
   roll; confirm `video_uploads_enabled: true` in the public library response.

To switch it off again, set the value back to `false` through a PR (all video
routes answer 501, the frontend hides the video UI) or revert the merge commit.

### Error tracking with Sentry

Unhandled backend exceptions, failed Brevo calls, failed cleanup CronJobs and
frontend crashes are reported to Sentry. It is off while the DSNs are empty
(local dev, CI), and the app then makes no network calls for it.

**Setup.** Create an organisation in the EU region (`de.sentry.io`) and two
projects, a Flask one and a React one. Put their DSNs in the `lumios-values`
Secret of each namespace (`sentry.backendDsn`, `sentry.frontendDsn`, see
above) and reconcile. `sentry.environment` defaults to the namespace, so events
arrive as `lumios` or `lumios-staging`; the release is `lumios-backend@<tag>`
and `lumios-frontend@<tag>`. The frontend DSN is public by design (it ships in
`/config.js`); the backend DSN lives in the backend Secret. Traces are off
(`sentry.tracesSampleRate: 0.0`), so only errors count against the free quota.
The frontend CSP allows `*.ingest.sentry.io` and `*.ingest.de.sentry.io`.

**Alert.** In Sentry, Alerts → Create Alert → Issues, condition "A new issue is
created", action "Send a notification" by email. Do it per project.

**Verify on staging** (Talos kubeconfig). Backend, a one-off event from inside the running pod
(the scrubber is not applied here, the event carries no request data):

```bash
kubectl -n lumios-staging exec deploy/lumios-backend -- /usr/bin/python3 -c \
  'import os, sentry_sdk; sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], environment=os.environ["SENTRY_ENVIRONMENT"], release=os.environ["SENTRY_RELEASE"]); sentry_sdk.capture_exception(RuntimeError("Sentry test")); sentry_sdk.flush(timeout=5)'
```

Frontend: open the staging app and run `sendSentryTestEvent()` in the browser
console. The hook only exists when `SENTRY_ENVIRONMENT` is set and is not the
production namespace `lumios`, so it is never exposed in production.
`/admin/system` shows whether the backend DSN is configured.

**What is sent, and why this is acceptable.** Sentry SaaS in the EU region
was chosen over self-hosting GlitchTip: nothing to run, back up or patch in the
cluster, and the SDK is the same, so moving to GlitchTip later is a DSN
change. Privacy measures (all in code, applied before an event leaves the
process):

- The SDK's `data_collection` is set restrictively (`DATA_COLLECTION` in
  `sentry.py`): no user info, request bodies, frame locals or Sentry Logs, and
  cookies, headers and query parameters that carry network identity are filtered.
- `Authorization`, `Cookie`, `X-Forwarded-For` and `X-Real-IP` headers and the
  cookies are redacted; request bodies are dropped entirely, so no passwords
  and no image or video content.
- JWTs, email addresses and UUIDs (share links) in URLs, query strings,
  messages, exception texts and breadcrumbs are replaced with
  `[REDACTED_JWT]`, `[REDACTED_EMAIL]` and `[REDACTED_UUID]`.
- A failed mail is reported with the Brevo status code only, never the
  recipient.
- Logged errors are not forwarded automatically (they stay breadcrumbs); only
  explicit reports and unhandled exceptions are events.

Remaining personal data is limited to stack traces and request paths. Sentry is listed as a processor in the section "Fehlerüberwachung (Sentry)"
of `landingpage/src/datenschutz.html` and in `avv.html`; the Sentry data
processing agreement (EU data residency) has to be concluded before that text
goes live.

### Running a maintenance command now

```bash
kubectl -n lumios create job purge-now --from=cronjob/lumios-purge-audit-logs
kubectl -n lumios logs job/purge-now
kubectl -n lumios delete job purge-now
```

### Setting or resetting a password, creating an admin user

The seeded `admin` login (the text `admin`, not an email address) gets a random
password from the first migration that nobody sees, unless
`INIT_ADMIN_PASSWORD` was set. After the first bootstrap, set its password with
one command in the backend pod; no database access is needed:

```bash
kubectl -n lumios exec -it deploy/lumios-backend -- /usr/bin/python3 -m flask set-admin-password
```

It asks twice for the new password (hidden input, at least
`MIN_PASSWORD_LENGTH` characters) and writes a `password_set_by_admin` audit log
entry. The same command resets the password later. Use `--email <login>` for
another existing, non-deleted user with the admin role.

Without a terminal the command reads one line from stdin. Pipe it from a file
or a secret manager, never `echo`, which leaves the password in the shell
history: `kubectl -n lumios exec -i deploy/lumios-backend -- /usr/bin/python3 -m flask set-admin-password < password.txt`.
The password is never accepted as an argument.

To create a new admin user (an active local account with the `admin` role and a
random password):

```bash
kubectl -n lumios exec -it deploy/lumios-backend -- /usr/bin/python3 -m flask create-admin-user --email you@example.org
```

The generated password is printed once to the terminal; store it right away. It
fails if the email already exists. Use `set-admin-password` to change it.

### Backup and disaster recovery

All state is in two places: the Postgres PVC (`hcloud-volumes`), and the
object-storage bucket with the
photos and videos. Everything else is in git, or in the `lumios-values` Secret,
which is in the password manager. Both are backed up off-site, to buckets at
Google Cloud Storage, by two CronJobs of the `backup` image (`backup/`). Neither
runs in staging (`backup.enabled: false`): its data is disposable.

| CronJob | Schedule | What it writes |
|---|---|---|
| `lumios-backup-database` | daily 03:00 Europe/Berlin | `lumios-postgres-<TS>.tar` (UTC timestamp) with one file, `dump.sql.br`: `pg_dump` as plain SQL, brotli-compressed |
| `lumios-backup-photos` | daily 04:00 Europe/Berlin | a mirror of the object-storage bucket (`rclone`, streamed from bucket to bucket, no local scratch disk) |

Each has its own Secret and its own HMAC key, so one leaked key does not reach
both buckets. The buckets, service accounts and keys are defined in the
`Niecke/infrastructure` repository (issue 107 there), not here.

Add the keys to `lumios-values`, then roll it out as in "Rotating a secret":

```yaml
backup:
  database:
    gcs:
      accessKey: ...    # HMAC key of the database backup service account
      secretKey: ...
    healthcheckUrl: https://hc-ping.com/<uuid>
  photos:
    gcs:
      accessKey: ...    # a different key
      secretKey: ...
    healthcheckUrl: https://hc-ping.com/<uuid>
```

The photo job reads the live bucket with `s3.accessKey` / `s3.secretKey`, the
backend's own key. A read-only key for that bucket is enough and would be the
better choice.

#### Alerting

Each job pings its own check at healthchecks.io: `/start` when it begins, the
plain URL on success, `/fail` when it breaks. Create two checks with a period of
one day and a grace time of a few hours. The alarm is the *missing* ping, so a
job that never starts, a down node or a deleted CronJob is caught as well. The
ping URLs are secrets (anyone holding one can turn the check green) and live
only in `lumios-values`. Without `healthcheckUrl` the jobs run, log a warning
and raise no alarm.

#### Retention

| What | Kept | Enforced by |
|---|---|---|
| Database archives | 14 days | lifecycle rule on the bucket |
| Photos and videos | the current state, plus what was deleted or overwritten for up to 30 days | depends on `backup.photos.mode`, below |

The database key may add and read archives but not delete or overwrite them
(`objectCreator` + `objectViewer`; archive names carry a timestamp and never
collide). A leaked key cannot destroy existing archives. What it cannot do is
protect against a bad archive: if the database was already damaged, the dump is
too, which is what the 14 days are for.

`backup.photos.mode` decides how deletes in the object storage reach the backup:

| Mode | Behaviour | What the key needs |
|---|---|---|
| `backup-dir` (default) | `rclone sync` into `current/`; objects it would delete or overwrite are moved to `deleted/<date>/`. A lifecycle rule on `deleted/` (30 days) empties it. | Create, read **and delete** on the bucket: the move is a copy plus a delete. A leaked key can therefore remove `current/` and `deleted/`. |
| `mirror` | `rclone sync` into `current/`, nothing kept aside. For a bucket that versions its objects and expires the old versions itself. | Create, read and delete; deleting a version needs the same right. |
| `copy` | `rclone copy`: adds and updates, never deletes. | Create and read only, so a leaked key cannot destroy anything. Deleted photos then stay in the backup indefinitely. |

Both sync modes stop with an error when one run would delete more than
`backup.photos.maxDelete` objects (default 500, `0` turns it off). A wrong or
unlistable source bucket looks empty to rclone and would otherwise move the whole
of `current/` aside and still report success; now the job fails and pings `/fail`.
Raise the value for a run that legitimately removes more, such as a large
account purge.

Which mode fits depends on what the bucket offers; the permission model is
decided in the infrastructure repository. Set the mode in `backup.photos.mode`.

**Deleted photos stay in the backup.** A photo that is deleted, or purged with
its account by `purge-deleted-accounts`, remains in `deleted/<date>/` for up to
the retention period (30 days in `backup-dir` mode) and in database archives for
14 days; in `copy` mode it is never removed. The privacy policy says so (section
"Datenspeicherung und Löschung").

#### Running a backup now

```bash
kubectl -n lumios create job backup-db-now --from=cronjob/lumios-backup-database
kubectl -n lumios logs -f job/backup-db-now
kubectl -n lumios delete job backup-db-now
```

`lumios-backup-photos` works the same way. A run that finishes shows the
archive name and size (`rclone lsl`) at the end of the log.

#### Restoring the database

The restore was tried against a throwaway PostgreSQL 19: dump, archive upload,
download, `brotli -d`, restore into a database that still held stale data, then
a check of the `alembic_version` and row counts. Repeat it from time to time.

1. Fetch the archive. Any machine with `rclone` and the *read* side of the
   database key works; pick the newest (or the wanted) `lumios-postgres-<TS>.tar`:

   ```bash
   export RCLONE_CONFIG_GCS_TYPE=s3 RCLONE_CONFIG_GCS_PROVIDER=GCS \
     RCLONE_CONFIG_GCS_ENDPOINT=https://storage.googleapis.com \
     RCLONE_CONFIG_GCS_ACCESS_KEY_ID=... RCLONE_CONFIG_GCS_SECRET_ACCESS_KEY=...
   rclone lsl gcs:niecke-it-lumios-backups
   rclone copy gcs:niecke-it-lumios-backups/lumios-postgres-<TS>.tar .
   tar -xf lumios-postgres-<TS>.tar        # -> dump.sql.br
   brotli -d dump.sql.br                   # -> dump.sql
   ```

2. Get a running, empty or stale Postgres 19: on a rebuilt cluster wait for
   `lumios-postgres-0` to be ready (see "Rebuilding the cluster"); on
   the existing one, stop the writers first so nothing is written during the
   restore:

   ```bash
   kubectl -n lumios scale deploy/lumios-backend deploy/lumios-worker-default \
     deploy/lumios-worker-video --replicas=0
   ```

3. Drop the old schema and restore in one transaction. The dump has no owner and
   no grants, so it restores as the user running `psql`; `ON_ERROR_STOP` with
   `--single-transaction` leaves the database untouched if anything fails:

   ```bash
   kubectl -n lumios exec -i lumios-postgres-0 -- \
     psql -U lumios -d lumios -v ON_ERROR_STOP=1 \
     -c 'DROP SCHEMA public CASCADE' -c 'CREATE SCHEMA public'
   kubectl -n lumios exec -i lumios-postgres-0 -- \
     psql -U lumios -d lumios --single-transaction -v ON_ERROR_STOP=1 < dump.sql
   ```

4. Check it: the migration revision matches the release you are running and the
   tables have rows.

   ```bash
   kubectl -n lumios exec lumios-postgres-0 -- psql -U lumios -d lumios \
     -c 'SELECT version_num FROM alembic_version' \
     -c 'SELECT count(*) FROM "user"' -c 'SELECT count(*) FROM library'
   ```

5. Scale the backend and workers back up (Flux does it on its next reconcile, or
   `kubectl -n lumios scale ... --replicas=<n>`).

An archive from before a migration restores an older schema than the running
release expects; the next release's migrate Job upgrades it, or run
`entrypoint.py migrate` by hand.

#### Upgrading PostgreSQL to a new major version

A new major version cannot start on the old data directory: the pod crash-loops.
The upgrade is a dump and restore onto a fresh volume. Merging a change of the
`postgres.image` pin to `main` deploys staging at once, so run steps 1 to 3 on
staging **before** that merge, and on production before the release PR is
merged. Use `<ns>` = `lumios-staging` first, then `lumios`; `<hr>` is the
HelmRelease name (`lumios`).

1. Dump with the old server still running. On production take the backup the
   CronJob makes (see "Running a backup now") and fetch it as in
   "Restoring the database". Staging has no backup CronJob
   (`backup.enabled: false`); dump by hand with the same flags as
   `backup/backup.sh`:

   ```bash
   kubectl -n <ns> exec lumios-postgres-0 -- \
     pg_dump -U lumios -d lumios --format=plain --no-owner --no-privileges > dump-old.sql
   kubectl -n <ns> exec lumios-postgres-0 -- psql -U lumios -d lumios \
     -c 'SELECT version_num FROM alembic_version' \
     -c 'SELECT count(*) FROM "user"' -c 'SELECT count(*) FROM library' \
     -c 'SELECT count(*) FROM image' -c 'SELECT count(*) FROM video'
   ```

   The tables are named after the model classes (`user`, `library`, `image`,
   `video`); `user` is a reserved word in PostgreSQL and must stay quoted.
   Note the numbers. Keep `dump-old.sql` (and the archive) until the upgrade is
   verified: it is the rollback.

2. Stop every writer (step 3 then takes the whole release down):

   ```bash
   kubectl -n <ns> scale deploy/lumios-backend deploy/lumios-worker-default \
     deploy/lumios-worker-video deploy/lumios-worker-photo deploy/lumios-worker-export --replicas=0
   ```

3. Uninstall the release and delete the database volume. Resuming an existing
   release would run a Helm *upgrade*, whose `pre-upgrade` migrate hook runs
   before the StatefulSet is recreated and waits for a database that does not
   exist, so the upgrade fails. A fresh *install* applies the regular
   `migrate-install` Job together with PostgreSQL. Deleting the HelmRelease
   uninstalls the release (the app is down from here on: the Ingress and
   Service go with it, so requests get 404 or 503 until step 4 recreates
   them); the claim is not owned by Helm (it comes from the `data`
   volumeClaimTemplate), so delete it too and check with
   `kubectl -n <ns> get pvc`. `<ks>` is the Kustomization that owns the
   HelmRelease: `lumios-staging-talos` or `lumios-prod-talos` (namespace
   `lumios`). Suspend it first, otherwise it recreates the HelmRelease at
   once:

   ```bash
   flux suspend ks <ks> -n lumios
   kubectl -n <ns> delete hr <hr>
   kubectl -n <ns> wait --for=delete sts/lumios-postgres --timeout=5m
   kubectl -n <ns> delete pvc data-lumios-postgres-0
   ```

4. Roll out the new image, then recreate the HelmRelease. Keep the
   Kustomization suspended until Flux has fetched the new revision: resumed
   earlier, it installs the old revision with the old image pin. Both
   Kustomizations (staging and production) read the GitRepository `lumios`
   (namespace `lumios`, polled every minute; the source-controller keeps
   polling it while a Kustomization is suspended). Production also takes its
   chart from the OCIRepository `lumios-chart`, whose tag the release's
   Deploy commit updates. That object is applied by `lumios-prod-talos`
   itself, so while it is suspended the new tag never reaches the cluster:
   apply it by hand from the Deploy commit. In this order:

   1. Leave `<ks>` suspended.
   2. Staging: merge the change to `main`. Production: merge the release PR.
   3. Wait until the build is green: on staging `promote.yml`, which pushes a
      `Deploy <sha> to staging` commit; on production `release.yml`, which
      pushes `Deploy <version> to production`. That Deploy commit is the
      revision Flux must deploy. On staging `promote.yml` pushes no Deploy
      commit when no application code changed (a change of only the
      `postgres.image` pin in `charts/`; its summary says "Nothing to
      promote"): then the merge commit itself is the revision, because
      staging reads the chart and the HelmRelease from git.
   4. Fetch the new revision and check it:

      ```bash
      flux reconcile source git lumios -n lumios
      flux get sources git -A    # revision: the Deploy commit (staging without
                                 # one: the merge commit) or a later one on main
      # production only: the suspended lumios-prod-talos owns the
      # OCIRepository, so apply its new tag from the Deploy commit by hand
      git fetch origin main
      git show <Deploy commit>:deploy/flux/prod/ocirepository.yaml | kubectl apply -f -
      flux reconcile source oci lumios-chart -n lumios
      flux get sources oci -A    # revision must be the released tag
      ```

   5. Only then resume and reconcile:

      ```bash
      flux resume ks <ks> -n lumios
      flux reconcile ks <ks> -n lumios --with-source
      ```

   This is a first install: the new pod starts on an empty volume and the
   `migrate-install` Job creates the schema; the `post-install` hook creates
   the `postgres_exporter` role. Wait until the release is `Ready`
   (`flux get hr <hr> -n <ns>`) and `lumios-postgres-0` is Ready. If the
   HelmRelease is left in a failed state, run
   `flux reconcile hr <hr> -n <ns> --force`. This flow was run on staging on
   2026-12-02; the production-only OCIRepository step has not been run yet.

5. Only when the migrate Job has finished and `lumios-postgres-0` is Ready,
   scale the writers to 0 again (the install started them) and restore as in
   step 3 of "Restoring the database", with `-n <ns>` instead of `-n lumios`
   and the dump from step 1 (`dump-old.sql` on staging, `dump.sql` from the
   archive on production). The schema the
   migrate Job created is dropped first, so it does not matter that it exists.
   Keep the writers at 0 until the restore is done.

6. Verify: run the query of step 1 again and compare the numbers and
   `alembic_version`. The `postgres_exporter` role is not in the dump; check it
   exists, and if not run `flux reconcile hr <hr> -n <ns> --force`:

   ```bash
   kubectl -n <ns> exec lumios-postgres-0 -- psql -U lumios -d lumios \
     -c "SELECT 1 FROM pg_roles WHERE rolname='postgres_exporter'"
   ```

7. Scale backend and workers back up (Flux on its next reconcile, or
   `kubectl scale ... --replicas=<n>`). On production run the backup CronJob
   once against the new server and check `pg_up` in Prometheus.

**Rollback.** Revert the image pin to the old major version and repeat steps
2 to 5 with the dump from step 1: the new data directory cannot be read by the old
server either.

**Local development.** The compose volume holds the old data directory, which
the new image cannot use. Either wipe it (`podman-compose down -v`, then `up`),
or `pg_dump` before the upgrade and restore into the fresh database after.

#### Restoring photos

The mirror is in `current/` of the photo backup bucket (`backup.photos.gcs.bucket`,
`niecke-it-lumios-photo-backups` by default) in every mode. Copy it back with
the *read* side of the photo key; in `backup-dir` mode a file overwritten or
deleted by mistake is in `deleted/<date>/`:

```bash
export RCLONE_CONFIG_GCS_TYPE=s3 RCLONE_CONFIG_GCS_PROVIDER=GCS \
  RCLONE_CONFIG_GCS_ENDPOINT=https://storage.googleapis.com \
  RCLONE_CONFIG_GCS_ACCESS_KEY_ID=... RCLONE_CONFIG_GCS_SECRET_ACCESS_KEY=...
export RCLONE_CONFIG_LIVE_TYPE=s3 RCLONE_CONFIG_LIVE_PROVIDER=Other \
  RCLONE_CONFIG_LIVE_ENDPOINT=https://<object storage endpoint> \
  RCLONE_CONFIG_LIVE_ACCESS_KEY_ID=... RCLONE_CONFIG_LIVE_SECRET_ACCESS_KEY=...
rclone copy gcs:niecke-it-lumios-photo-backups/current live:lumios
```

#### Rebuilding the cluster

1. Recreate the Talos cluster from Niecke/infrastructure, with cert-manager,
   the `letsencrypt-dns01` ClusterIssuer, Flux and the public Traefik.
2. Bootstrap the entry points as in "Production (Talos)":
   `kubectl apply -k deploy/flux/staging-talos/`, then
   `kubectl apply -k deploy/flux/prod-talos/`.
3. Recreate `lumios-values` (in `lumios` and in `lumios-staging`) from the
   password manager.
4. A fresh `hcloud-volumes` volume has no data: once `lumios-postgres-0` is
   ready, restore the database as above.
5. If the object-storage bucket is gone too, restore the photos.

## Repository settings this depends on

`promote.yml` and `release.yml` push their `Deploy …` commits to `main` over SSH
with the `DEPLOY_KEY` secret — a write deploy key on this repository, which the
branch ruleset allows. Without it the job fails at the push step, images are
tagged but the deployed sha never moves.

The chart package `lumios/charts/lumios` on GHCR must be **public**: the
production `OCIRepository` pulls it anonymously, like the kubelet pulls the
images. GHCR creates a package private on its first push, and there is no API to
change that — after the first release, set it under the package's settings,
*Change visibility*. Until then the `OCIRepository` reports an authentication
error and production stays on the release it already runs. The three image
packages need the same.

The tag that starts `release.yml` must come from `RELEASE_PLEASE_TOKEN`, not
`GITHUB_TOKEN` — GitHub starts no workflows for a tag pushed with the latter.

`DEPLOY_KEY` and `RELEASE_PLEASE_TOKEN` are secrets of the GitHub Environment
`release`, not repository secrets. The `release-please`, `promote` and `release`
jobs set `environment: release`, and the environment only admits runs from
`main` and `v*` tags, so a workflow run from any other branch is rejected
before it can read them. A repository admin sets it up once:

```bash
# Environment limited to the branch/tag policies below
gh api -X PUT repos/Niecke/lumios/environments/release \
  -F 'deployment_branch_policy[protected_branches]=false' \
  -F 'deployment_branch_policy[custom_branch_policies]=true'
gh api -X POST repos/Niecke/lumios/environments/release/deployment-branch-policies \
  -f name=main -f type=branch
gh api -X POST repos/Niecke/lumios/environments/release/deployment-branch-policies \
  -f name='v*' -f type=tag

# Move the secrets: set them in the environment first, then drop the
# repository-level copies (until then the jobs fall back to those)
gh secret set DEPLOY_KEY --env release --repo Niecke/lumios < deploy_key
gh secret set RELEASE_PLEASE_TOKEN --env release --repo Niecke/lumios
gh secret delete DEPLOY_KEY --repo Niecke/lumios
gh secret delete RELEASE_PLEASE_TOKEN --repo Niecke/lumios
```

Pushes to the legacy `release/**` branches that `promote.yml` and
`release-please.yml` still list as triggers are rejected by the environment.

## Local install, without Flux

For a k3d cluster, or to test the chart before merging:

```bash
helm upgrade --install lumios ./charts/lumios \
  -n lumios --create-namespace \
  -f values-secrets.yaml \
  --set ingress.hosts.landingpage=lumios.localtest.me \
  --set ingress.hosts.frontend=app.lumios.localtest.me \
  --set ingress.hosts.backend=api.lumios.localtest.me \
  --set ingress.tls.enabled=false \
  --set backend.image.tag=sha-<short> \
  --set frontend.image.tag=sha-<short> \
  --set landingpage.image.tag=sha-<short>
```

The chart has no default image tag, so leaving these out fails the render.
`values-secrets.yaml` holds credentials: keep it out of git.

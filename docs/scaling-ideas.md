# Scaling ideas

These are ideas, not decisions. Where this file and [`CLAUDE.md`](../CLAUDE.md)
disagree, `CLAUDE.md` wins.

## Managed database and cache

Move PostgreSQL and Redis to managed services for backups, patching and high
availability.

Status: not pursued. Both run in the Talos cluster, see
[What NOT to do](../CLAUDE.md#what-not-to-do).

## Image processing outside the request

Do not build thumbnails and previews while handling the upload.

Status: done with Procrastinate workers, not Celery or Cloud Run, see
[Background Worker](../CLAUDE.md#background-worker). More throughput means more
`worker-photo` replicas or more memory.

## CDN via Cloudflare

Serve through the Cloudflare CDN to reduce latency and load on the origin, with
caching, DDoS protection and SSL termination.

Status: open. An optional proxy in front, see
[#492](https://github.com/Niecke/lumios/issues/492).

## Pinned image versions in the deployment

Commit the exact image version to deploy, so deployments are controlled through
git.

Status: done through Flux, see [`deploy/README.md`](../deploy/README.md).

## Storage deletes files by itself

If object storage deletes files on its own, their metadata stays in the database.

Status: open question. There is no lifecycle rule today, see
[Rules](../CLAUDE.md#rules).

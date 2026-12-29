# Lumios

Lumios is a photo library platform for professional photographers. A
photographer uploads a library and sends the customer a link; the customer views
the photos and marks favourites, and the photographer is notified when the
selection is done. Lumios is in beta and open source.

- Website: <https://lumios.at>
- App: <https://app.lumios.at>
- Legal (German): [Impressum](https://lumios.at/impressum.html),
  [Datenschutz](https://lumios.at/datenschutz.html),
  [AGB](https://lumios.at/agb.html),
  [AVV](https://lumios.at/avv.html)

## Who it is for

- **Photographers** who want their customers to choose pictures from a shoot.
- **Their customers**, who only need the link and a browser, no account.

## How it works

As a photographer:

1. Sign up, then create a library.
2. Upload photos and videos.
3. Check the settings: your own watermark, downloads, visitor uploads.
4. Send the share link to your customer.
5. Get notified when the customer has finished, and look at the liked files.
6. Deliver the pictures. If the customer should download them from Lumios, allow
   downloads; for the original photos also turn on "Use originals as preview",
   which shows the originals in the gallery instead of watermarked previews.

As a customer:

1. Open the link.
2. Like the pictures you want.
3. Press "Done selecting".
4. Download the files, if the photographer allows it.

All features are listed in [`FEATURES.md`](FEATURES.md). Planned work is in
[GitHub Issues](https://github.com/Niecke/lumios/issues).

## Local development

Needs Podman with podman-compose.

```
cp .env.example .env
```

In `.env`:

- Set `POSTGRES_PASSWORD`, `SECRET_KEY` and `JWT_SECRET` (at least 32 characters
  each for the last two).
- Set `GUNICORN_WORKERS` to a number such as `2`, or delete the line; the backend
  does not start with an empty value.
- Add `DEBUG=true`, otherwise HTTPS is enforced.
- Optional: set `INIT_ADMIN_PASSWORD` before the first start to log in to the
  admin interface as `admin`.
- Optional: add `SEED_TEST_DATA=true` for demo logins (see `seed_test_data` in
  [`backend/app/commands.py`](backend/app/commands.py)) and
  `VIDEO_UPLOADS_ENABLED=true` for video uploads.

```
podman-compose up -d --build
```

| Service | URL |
|---|---|
| App | <http://localhost:8081> |
| Backend and admin interface | <http://localhost:8080> |
| Landing page | <http://localhost:8082> |
| Jaeger (traces need `OTEL_EXPORTER_ENDPOINT=http://jaeger:4317`) | <http://localhost:16686> |

Database migrations run when the backend starts. To create one, see
[`CLAUDE.md`](CLAUDE.md#commands).

Frontend with hot reload on <http://localhost:5173> (proxies `/api` to `:8080`):

```
cd frontend
npm install
npm run dev
```

### Tests

The backend tests need a PostgreSQL server. Start a throwaway one on tmpfs:

```
./scripts/test-db.sh start    # or: podman compose --profile test up -d postgres-test
# port 5432 taken? POSTGRES_TEST_PORT=55432 ./scripts/test-db.sh start, then run pytest with POSTGRES_PORT=55432
./scripts/test-db.sh stop     # when done
```

```
cd backend
uv sync --group test
uv run python -m pytest
uv run python -m pytest --cov=app --cov-report=term-missing --cov-report=html   # with coverage
```

Frontend tests: `npm test` in `frontend/`.

## Deployment

Merges to `main` deploy to staging and release tags deploy to production through
Flux GitOps on a Talos cluster, see [`deploy/README.md`](deploy/README.md).
Infrastructure is managed in
[Niecke/infrastructure](https://github.com/Niecke/infrastructure).

## Development workflow

Branch from `main` and open the pull request against `main`. PR titles must be
conventional commits, as they drive the release-please release PR.

## Documentation

- [`FEATURES.md`](FEATURES.md): what Lumios can do, per role
- [`CLAUDE.md`](CLAUDE.md): architecture, configuration and conventions
- [`deploy/README.md`](deploy/README.md): deployment and operations
- [`docs/scaling-ideas.md`](docs/scaling-ideas.md): ideas for scaling
- [`pentest/README.md`](pentest/README.md): local pentest target
- [`CHANGELOG.md`](CHANGELOG.md): release history

## License

[MIT](LICENSE)

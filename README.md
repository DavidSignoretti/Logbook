# FlightLog Pro

## Development with Docker Compose

Start the development server with live-reloaded project files and an isolated, seeded SQLite database:

```bash
docker compose -f compose.dev.yaml up --build
```

Open <http://127.0.0.1:5000>. Development records are kept in the Docker volume `development-data`, separate from the production bind mount. The dev container uses Flask's development server and a development-only secret key; do not expose it publicly.

To run tests locally, install the locked dependencies with `uv sync` and run `uv run python -m unittest discover -s tests -v`.

## Production with Docker Compose

The project `.env` sets `DATA_DIR=/home/david-signoretti/instances`; Compose mounts this host directory at `/app/instance`, where Flask stores `logbook.db`. The app runs under UID/GID `1000`; change `APP_UID` and `APP_GID` in `.env` if the host directory should be owned by a different account.

Before starting production, add a unique secret to `.env`. Generate one with:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Put the generated value in `.env` as `SECRET_KEY=...`. Configure SMTP settings there if logbook email delivery is needed. The production service binds to `127.0.0.1:8000` by default, suitable for a local reverse proxy; set `WEB_PORT` to change the host port.

Build and start the production service:

```bash
docker compose up --build -d
```

Production sets `SEED_DATABASE=false`: startup creates and upgrades the tables, but inserts no sample flights, pilot, or ratings. Add the actual profile and flights through the app. SQLite data persists in `DATA_DIR` across container rebuilds and restarts; back up that directory before upgrades or deployment changes. Do not remove the production bind-mounted data when recreating the service.
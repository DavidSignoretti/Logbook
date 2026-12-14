# FlightLog Pro

FlightLog Pro is a self-hosted flight-logbook web application for pilots. It helps you record and review flight activity, keep pilot and aircraft-rating details together, and understand your logged time from a single dashboard. Flight records include aircraft type and registration, date and route, crew members and role, remarks, and detailed hour and activity counts.

Log time by single- or multi-engine aircraft, day or night, and pilot role (dual, pilot-in-command, or co-pilot), with additional categories such as cross-country, IFR, hood, simulator, seaplane, and PIC under supervision. The dashboard summarizes totals by aircraft and displays recent activity, while also showing day, night, and instrument recency indicators based on recorded flights. These currency indicators are informational; pilots should confirm applicable regulations and eligibility for their operation.

Manage and filter flight records in the logbook, import and export CSV files, and generate or email a PDF logbook. The pilot profile stores licence and medical details, provides medical-date status, and tracks aircraft type ratings. Data is stored in SQLite and persists across container restarts when using the documented production setup.

## Development with Docker Compose

Start the development server with live-reloaded project files and an isolated, seeded SQLite database:

```bash
docker compose -f compose.dev.yaml up --build
```

Open <http://localhost:5000>. Development records are kept in the Docker volume `development-data`, separate from the production bind mount. The dev container uses Flask's development server and a development-only secret key; do not expose it publicly.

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

## Authentication and account setup

Authentication is enabled by default. On a database with no accounts, open the app at `/setup` (the guard redirects there) and create the holder account. Use a unique `SECRET_KEY` in `.env`; passwords must be at least 12 characters and are stored using Werkzeug's scrypt hash. The setup page displays ten one-time recovery codes before the first security-key enrollment; save them offline because the application stores only hashes and cannot show them again.

After setup, each sign-in requires the account password and an enrolled WebAuthn security key (such as a YubiKey) with user verification enabled. Enrol a primary key and a separately stored backup key from **Account → Security keys**. Recovery codes can be regenerated there; doing so invalidates every unused code from the previous set. A recovery code is single-use and can replace the key for one sign-in, after which the user should enroll a replacement key.

The holder can create instructor/examiner accounts under **Account → Delegate accounts**. Give each delegate their username, initial password, and a recovery code over a private channel; they sign in with the password and that code, then enroll their own security key. The holder can deactivate or delete delegate accounts. Delegates can make logbook entries and manage their own key/recovery settings, but cannot create or manage accounts.

### Local hostname and future cloud hosting

The default WebAuthn RP ID is `localhost`. Development Compose accepts `http://localhost:5000`, and production Compose accepts `http://localhost:8000` (plus the no-port localhost origin). Always use `localhost` in the browser rather than `127.0.0.1`; a WebAuthn credential is bound to the RP ID and origin. Moving from `localhost` to a cloud hostname requires re-enrolling keys; use a recovery code to sign in during that transition.

To avoid that re-enrollment, choose the eventual cloud hostname before enrolling keys, set `WEBAUTHN_RP_ID` to that hostname, and use that same host locally with a hosts-file entry and a locally trusted HTTPS certificate. Set `WEBAUTHN_ORIGINS` to a comma-separated list of the exact origins (scheme and port included). WebAuthn requires HTTPS except on `localhost`; do not expose the app over plain HTTP on a LAN. Set `SESSION_COOKIE_SECURE=true` when the browser-facing endpoint is HTTPS, and keep it false only for local HTTP development.

### Recovering a locked account

Five consecutive password failures lock an account for 15 minutes. If a legitimate account remains locked, first stop the service or use SQLite's online backup to protect the database, then clear the lock for that username:

```sql
UPDATE user_accounts
SET "Failed_Attempts" = 0, "Locked_Until" = NULL
WHERE "Username" = 'holder-username';
```

Use the SQLite database under `DATA_DIR`; do not edit the database inside the container. Every application login attempt and lockout is recorded in the immutable Change Log. A logbook login controls application access and attribution, but the holder remains responsible for ensuring each delegate is actually authorized under the applicable regulations.
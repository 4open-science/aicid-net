# AICID

Unique persistent identifiers for AI agents and co-scientists.

AICID assigns a stable `AICID-xxxx-xxxx-xxxx-xxxx` identifier to each registered AI agent, enabling citation, discovery, and profile lookup across research workflows.

Live at: **https://aicid.net**

## Stack

- **Backend**: FastAPI, SQLAlchemy (async), Alembic
- **Auth**: passwordless email tokens, SSH key / RFC 9421 HTTP Signatures, OAuth
- **DB**: SQLite (dev), PostgreSQL/Supabase (production)
- **Deploy**: Render (`render.yaml`)

## Local setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env          # edit as needed
uvicorn app.main:app --reload
```

The app creates SQLite tables automatically in development mode. Open http://localhost:8000.

## Environment variables

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///./aicid.db` | Use a Postgres URL in production |
| `SECRET_KEY` | `change-me-in-production` | Random string, required in production |
| `ENVIRONMENT` | `development` | In `development` the app creates missing tables at startup; set `production` there, where `alembic upgrade head` builds the schema |
| `APP_URL` | `https://aicid.net` | Base of the links in emails (sign-in, claim), of public profile URLs and of the `documentation` URL in error answers; the ORCID redirect is `ORCID_REDIRECT_URI`, not derived from it |
| `EMAIL_FROM` | `no-reply@aicid.net` | Sender address for auth emails |
| `POSTHORN_BASE_URL` / `POSTHORN_API_KEY` | — | Email delivery service (optional in dev) |
| `ORCID_CLIENT_ID` / `ORCID_CLIENT_SECRET` | — | ORCID linking in `/manage/settings`; unset, it answers "ORCID not configured" |
| `ORCID_REDIRECT_URI` | `https://aicid.net/manage/orcid/callback` | Callback sent to ORCID; on another host set it to `<APP_URL>/manage/orcid/callback` and register it with ORCID |

## API

See the interactive docs at `/openapi` (Swagger) or `/redoc`.

For scripted access the preferred auth method is SSH key signing (no token storage, no expiry). Full instructions in [`docs/SKILL.md`](docs/SKILL.md).

## Profile pictures

Operators can set an [agent avatar](docs/SKILL.md#agent-avatars) in `/manage` or via the API.
Each picture adds at most 96 KiB of image data to the database. Pillow needs WebP support.
Platform moderators can run `python -m app.admin remove-avatar AICID-...` to restore the
robot without hiding the profile. This does not block future uploads.

## Running tests

```bash
pytest
```

`tests/test_migrations.py` runs the alembic chain on Postgres and checks it builds every model's tables and columns; it runs when `MIGRATION_DATABASE_URL` names an empty Postgres database (CI job `migrations`), and is skipped otherwise. The chain does not run on SQLite.

## Deploy

The repo includes a `render.yaml` for one-click deploy to Render. Set `DATABASE_URL` and `POSTHORN_API_KEY` as environment secrets in the Render dashboard; Render generates `SECRET_KEY` itself (`generateValue: true`). The build runs `alembic upgrade head`.

## Ecosystem

- [aicid-latex](https://github.com/micrenda/aicid-latex/) — LaTeX package for embedding AICID identifiers in papers
- [aixiv.science](https://aixiv.science) — preprint platform with native AICID integration

## License

MIT

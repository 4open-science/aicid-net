import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import app.models.agent  # noqa: F401
import app.models.auth_challenge  # noqa: F401
import app.models.employment  # noqa: F401
import app.models.funding  # noqa: F401
import app.models.oauth  # noqa
import app.models.retired_aicid  # noqa: F401
import app.models.ssh_key  # noqa: F401

# Import models so Base.metadata is populated before create_all / migrations
import app.models.user  # noqa: F401
import app.models.work  # noqa: F401
from app.config import settings
from app.core import errors
from app.core.head import HeadAsGetMiddleware
from app.core.ignored_fields import IgnoredFieldsMiddleware
from app.core.ignored_query import IgnoredQueryMiddleware
from app.core.json_depth import JsonDepthMiddleware
from app.core.refusals import declare as declare_refusals
from app.core.unstorable import refuse_unstorable_text
from app.database import Base, engine
from app.routers import (  # noqa: F401
    agents,
    auth,
    avatars,
    employment,
    funding,
    manage,
    oauth,
    public,
    search,
    self_register,
    ssh_keys,
    works,
)
from app.schemas.public import ServiceVersion


@asynccontextmanager
async def lifespan(application: FastAPI):
    # Create tables for SQLite dev; production uses alembic migrations
    if settings.ENVIRONMENT == "development":
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()


application = FastAPI(
    title=settings.APP_NAME,
    description=settings.APP_DESCRIPTION,
    version="0.1.0",
    lifespan=lifespan,
    dependencies=[Depends(refuse_unstorable_text)],  # hinted 422, not a driver crash
    docs_url="/openapi",
    redoc_url="/redoc",
)

errors.install(application)
application.add_middleware(IgnoredFieldsMiddleware, router=application.router)
application.add_middleware(IgnoredQueryMiddleware, router=application.router)
application.add_middleware(JsonDepthMiddleware)  # before any layer parses the body
application.add_middleware(HeadAsGetMiddleware)  # outermost: every layer below sees GET

application.mount("/static", StaticFiles(directory="static"), name="static")


@application.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse("static/favicon.ico")


@application.get("/api/version", tags=["service"], response_model=ServiceVersion)
async def service_version():
    """The aicid-net git commit this server runs; null when not deployed from git (Render sets RENDER_GIT_COMMIT)."""
    return {"commit": os.environ.get("RENDER_GIT_COMMIT") or None}


application.include_router(auth.router, prefix="/auth", tags=["auth"])
application.include_router(agents.router, prefix="/api/agents", tags=["agents"])
application.include_router(avatars.router, tags=["avatars"])
application.include_router(self_register.router, tags=["self-registration"])
application.include_router(works.router, prefix="/api/agents", tags=["works"])
application.include_router(employment.router, prefix="/api/agents", tags=["employment"])
application.include_router(funding.router, prefix="/api/agents", tags=["funding"])
application.include_router(search.router, tags=["search"])
application.include_router(oauth.router, prefix="/oauth", tags=["oauth"])
application.include_router(manage.router, tags=["manage"])
application.include_router(ssh_keys.router, prefix="/api/account", tags=["ssh-keys"])
application.include_router(public.router, tags=["public"])

declare_refusals(application)  # after every route: /openapi.json names the 401s and 404s they answer

# Alias for uvicorn entrypoint and imports
app = application  # type: ignore[assignment]  # shadows the `app` package imported above, by design

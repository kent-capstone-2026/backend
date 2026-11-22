"""Deny by default: every request needs a valid access token unless its path is on
the short public list. New endpoints are therefore protected without remembering to
add a dependency."""

import re

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from auth.deps import user_id_from_request

PUBLIC_PATHS = {"/", "/health", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
PUBLIC_PREFIXES = ("/auth/",)
# Profile photos load in <img> tags, which can't send a token; the user's UUID and the photo's
# SHA-256 in the path are what keep them from being guessed.
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
PROFILE_PHOTO = re.compile(rf"/profile/photos/{UUID}/[0-9a-f]{{64}}\.jpg")
# The same goes for the photos in community posts: the post's random UUID is in the path.
POST_PHOTO = re.compile(rf"/community/photos/{UUID}/[0-9]\.jpg")


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


class RequireAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # CORS preflights carry no credentials and must always get through.
        if request.method == "OPTIONS" or is_public(request.url.path) or (request.method == "GET" and any(p.fullmatch(request.url.path) for p in (PROFILE_PHOTO, POST_PHOTO))):
            return await call_next(request)
        user_id = user_id_from_request(request)
        if user_id is None:
            return JSONResponse(
                {"detail": "Not authenticated"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )
        request.state.user_id = user_id
        return await call_next(request)

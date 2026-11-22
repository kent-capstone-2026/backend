"""FastAPI dependencies for routes that need the signed-in user."""

import uuid
from typing import Annotated

from fastapi import Depends, Request
from sqlmodel import Session

from auth.errors import AuthError
from auth.tokens import user_id_from_access_token
from database import get_session
from models import User


def bearer_token(request: Request) -> str | None:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def user_id_from_request(request: Request) -> uuid.UUID | None:
    token = bearer_token(request)
    return user_id_from_access_token(token) if token else None


def get_current_user(request: Request, session: Session = Depends(get_session)) -> User:
    user_id = user_id_from_request(request)
    user = session.get(User, user_id) if user_id is not None else None
    if user is None:
        raise AuthError(401, "Not authenticated")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]

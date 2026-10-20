from fastapi import HTTPException


class AuthError(HTTPException):
    """An authentication failure with a status code and a message safe to show users."""

    def __init__(self, status_code: int, detail: str):
        headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
        super().__init__(status_code=status_code, detail=detail, headers=headers)

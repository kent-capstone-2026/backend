import uuid
from hashlib import sha256
from io import BytesIO
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from auth.deps import CurrentUser
from database import get_session
from models import ProfilePhoto, User, UserProfile, utcnow

router = APIRouter(prefix="/profile", tags=["profile"])
MAX_PHOTO_BYTES = 256 * 1024


class ProfileSettings(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    username: str = Field(pattern=r"^[a-zA-Z0-9_]{1,30}$")
    bio: str = Field(default="", max_length=160)
    title: Literal["", "Night owl", "Classics devotee", "Trivia champ", "Shelf builder", "Nature nerd"] = ""
    avatar_tone: Literal["moss", "clay", "ochre", "slate", "berry"] = "clay"
    banner: Literal["#4A6530", "#B85A33", "#E3B552", "#4E7278", "#7D4656", "#2F2821"] = "#4A6530"
    # Friends see the book you're on only when this is on.
    share_reading: bool = False

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a display name")
        return value.strip()

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        return value.lower()


class ProfileOut(BaseModel):
    name: str
    username: str
    bio: str
    title: str
    avatar_tone: str
    banner: str
    share_reading: bool
    photo: str | None


def profile_out(session: Session, user: User) -> ProfileOut:
    profile = session.get(UserProfile, user.id)
    digest = session.exec(select(ProfilePhoto.digest).where(ProfilePhoto.user_id == user.id)).first()
    return ProfileOut(
        name=profile.name if profile else " ".join(filter(None, [user.first_name, user.last_name])) or user.email.split("@")[0],
        username=(profile.username or "") if profile else "",
        bio=profile.bio if profile else "", title=profile.title if profile else "",
        avatar_tone=profile.avatar_tone if profile else "clay",
        banner=profile.banner if profile else "#4A6530",
        share_reading=profile.share_reading if profile else False,
        photo=f"/profile/photos/{user.id}/{digest}.jpg" if digest else None,
    )


@router.get("")
def get_profile(user: CurrentUser, session: Session = Depends(get_session)) -> ProfileOut:
    return profile_out(session, user)


@router.put("")
def save_profile(body: ProfileSettings, user: CurrentUser, session: Session = Depends(get_session)) -> ProfileOut:
    profile = session.get(UserProfile, user.id)
    if profile is None:
        profile = UserProfile(user_id=user.id, **body.model_dump())
    else:
        profile.sqlmodel_update(body.model_dump())
    session.add(profile)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(409, "That username is already taken")
    return profile_out(session, user)


class GoalIn(BaseModel):
    # Books to finish this calendar year; null clears the goal.
    target: int | None = Field(default=None, ge=1, le=500)


@router.put("/goal", status_code=204)
def set_goal(body: GoalIn, user: CurrentUser, session: Session = Depends(get_session)):
    """Set this year's reading goal. Progress toward it is on the profile (community.py)."""
    profile = session.get(UserProfile, user.id)
    if profile is None:
        # Readers who never saved their profile get one named as they appear elsewhere.
        current = profile_out(session, user)
        profile = UserProfile(user_id=user.id, name=current.name)
    profile.reading_goal = body.target
    profile.reading_goal_year = utcnow().year if body.target else None
    session.add(profile)
    session.commit()


def compressed_photo(content: bytes) -> bytes:
    try:
        with Image.open(BytesIO(content)) as image:
            if image.format != "JPEG" or image.size != (512, 512):
                raise HTTPException(422, "Choose a cropped 512 × 512 JPEG photo")
            output = BytesIO()
            image.convert("RGB").save(output, "JPEG", quality=85, optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        raise HTTPException(422, "That photo could not be read")


@router.put("/photo")
async def save_photo(photo: UploadFile, user: CurrentUser, session: Session = Depends(get_session)) -> ProfileOut:
    content = await photo.read(MAX_PHOTO_BYTES + 1)
    if len(content) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "The cropped photo must be under 256 KB")
    jpeg = compressed_photo(bytes(content))
    photo = session.get(ProfilePhoto, user.id) or ProfilePhoto(user_id=user.id, digest="", jpeg=b"")
    photo.jpeg = jpeg
    photo.digest = sha256(jpeg).hexdigest()
    session.add(photo)
    session.commit()
    return profile_out(session, user)


@router.delete("/photo", status_code=204)
def remove_photo(user: CurrentUser, session: Session = Depends(get_session)):
    photo = session.get(ProfilePhoto, user.id)
    if photo:
        session.delete(photo)
        session.commit()


@router.get("/photos/{user_id}/{digest}.jpg")
def get_photo(user_id: uuid.UUID, digest: str, session: Session = Depends(get_session)) -> Response:
    photo = session.get(ProfilePhoto, user_id)
    if photo is None or photo.digest != digest:
        raise HTTPException(404, "Photo not found")
    return Response(photo.jpeg, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=31536000, immutable", "ETag": f'"{digest}"'})

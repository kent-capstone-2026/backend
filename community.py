from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from auth.deps import CurrentUser
from database import get_session
from models import (
    CommunityComment, CommunityFollow, CommunityFriendship, CommunityGroup,
    CommunityGroupMember, CommunityLike, CommunityPost, ProfilePhoto, User, UserProfile,
)
from profiles import profile_data, profile_out

router = APIRouter(prefix="/community", tags=["community"])


class TextBody(BaseModel):
    text: str = Field(min_length=1, max_length=500)

    @field_validator("text")
    @classmethod
    def trim_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Text cannot be empty")
        return value


class PostBody(TextBody):
    kind: Literal["text", "passage"] = "text"


class GroupBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Group name cannot be empty")
        return value


def person(session: Session, user: User) -> dict:
    profile = profile_out(session, user)
    return {"id": user.id, "name": profile.name, "username": profile.username,
            "avatar_tone": profile.avatar_tone, "photo": profile.photo}


def people(session: Session, ids: set[int]) -> dict[int, dict]:
    if not ids:
        return {}
    rows = session.exec(
        select(User, UserProfile, ProfilePhoto.digest)
        .outerjoin(UserProfile, UserProfile.user_id == User.id)
        .outerjoin(ProfilePhoto, ProfilePhoto.user_id == User.id)
        .where(User.id.in_(ids))
    ).all()
    result = {}
    for user, settings, digest in rows:
        profile = profile_data(user, settings, digest)
        result[user.id] = {"id": user.id, "name": profile.name, "username": profile.username,
                           "avatar_tone": profile.avatar_tone, "photo": profile.photo}
    return result


def target_user(session: Session, user: User, target_id: int) -> User:
    if user.id == target_id:
        raise HTTPException(422, "You cannot perform this action on yourself")
    target = session.get(User, target_id)
    if target is None:
        raise HTTPException(404, "Reader not found")
    return target


def get_post(session: Session, post_id: int) -> CommunityPost:
    post = session.get(CommunityPost, post_id)
    if post is None:
        raise HTTPException(404, "Post not found")
    return post


def post_out(session: Session, post: CommunityPost, user: User) -> dict:
    author = session.get(User, post.author_id)
    return {
        "id": post.id, "author": person(session, author), "text": post.text,
        "kind": post.kind, "created_at": post.created_at,
        "likes": session.exec(select(func.count()).select_from(CommunityLike).where(CommunityLike.post_id == post.id)).one(),
        "comments": session.exec(select(func.count()).select_from(CommunityComment).where(CommunityComment.post_id == post.id)).one(),
        "liked": session.get(CommunityLike, (post.id, user.id)) is not None,
    }


def commit_unique(session: Session) -> None:
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(409, "That action has already been completed")


@router.get("/posts")
def list_posts(user: CurrentUser, session: Session = Depends(get_session)):
    posts = session.exec(select(CommunityPost).order_by(CommunityPost.created_at.desc(), CommunityPost.id.desc()).limit(100)).all()
    ids = [post.id for post in posts]
    if not ids:
        return []
    authors = people(session, {post.author_id for post in posts})
    likes = dict(session.exec(select(CommunityLike.post_id, func.count()).where(
        CommunityLike.post_id.in_(ids)).group_by(CommunityLike.post_id)).all())
    comments = dict(session.exec(select(CommunityComment.post_id, func.count()).where(
        CommunityComment.post_id.in_(ids)).group_by(CommunityComment.post_id)).all())
    liked = set(session.exec(select(CommunityLike.post_id).where(
        CommunityLike.post_id.in_(ids), CommunityLike.user_id == user.id)).all())
    return [{"id": post.id, "author": authors[post.author_id], "text": post.text,
             "kind": post.kind, "created_at": post.created_at, "likes": likes.get(post.id, 0),
             "comments": comments.get(post.id, 0), "liked": post.id in liked} for post in posts]


@router.post("/posts", status_code=201)
def create_post(body: PostBody, user: CurrentUser, session: Session = Depends(get_session)):
    post = CommunityPost(author_id=user.id, text=body.text, kind=body.kind)
    session.add(post)
    session.commit()
    session.refresh(post)
    return post_out(session, post, user)


@router.put("/posts/{post_id}/like", status_code=204)
def like_post(post_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    get_post(session, post_id)
    if not session.get(CommunityLike, (post_id, user.id)):
        session.add(CommunityLike(post_id=post_id, user_id=user.id))
        commit_unique(session)
    return Response(status_code=204)


@router.delete("/posts/{post_id}/like", status_code=204)
def unlike_post(post_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    get_post(session, post_id)
    like = session.get(CommunityLike, (post_id, user.id))
    if like:
        session.delete(like)
        session.commit()
    return Response(status_code=204)


@router.get("/posts/{post_id}/comments")
def list_comments(post_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    get_post(session, post_id)
    comments = session.exec(select(CommunityComment).where(CommunityComment.post_id == post_id)
                            .order_by(CommunityComment.created_at, CommunityComment.id).limit(200)).all()
    authors = people(session, {comment.author_id for comment in comments})
    return [{"id": comment.id, "author": authors[comment.author_id],
             "text": comment.text, "created_at": comment.created_at} for comment in comments]


@router.post("/posts/{post_id}/comments", status_code=201)
def create_comment(post_id: int, body: TextBody, user: CurrentUser, session: Session = Depends(get_session)):
    get_post(session, post_id)
    comment = CommunityComment(post_id=post_id, author_id=user.id, text=body.text)
    session.add(comment)
    session.commit()
    session.refresh(comment)
    return {"id": comment.id, "author": person(session, user), "text": comment.text, "created_at": comment.created_at}


@router.get("/readers")
def list_readers(user: CurrentUser, session: Session = Depends(get_session)):
    readers = session.exec(select(User).where(User.id != user.id).order_by(User.id).limit(200)).all()
    follows = set(session.exec(select(CommunityFollow.followed_id).where(CommunityFollow.follower_id == user.id)).all())
    friendships = session.exec(select(CommunityFriendship).where(
        or_(CommunityFriendship.user_low_id == user.id, CommunityFriendship.user_high_id == user.id))).all()
    by_user = {f.user_high_id if f.user_low_id == user.id else f.user_low_id: f for f in friendships}
    profiles = people(session, {reader.id for reader in readers})
    result = []
    for reader in readers:
        friendship = by_user.get(reader.id)
        status = "none" if not friendship else (
            "friends" if friendship.accepted else "sent" if friendship.requester_id == user.id else "received"
        )
        result.append({**profiles[reader.id], "following": reader.id in follows, "friendship": status})
    return result


@router.put("/following/{target_id}", status_code=204)
def follow(target_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    target_user(session, user, target_id)
    if not session.get(CommunityFollow, (user.id, target_id)):
        session.add(CommunityFollow(follower_id=user.id, followed_id=target_id))
        commit_unique(session)
    return Response(status_code=204)


@router.delete("/following/{target_id}", status_code=204)
def unfollow(target_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    target_user(session, user, target_id)
    row = session.get(CommunityFollow, (user.id, target_id))
    if row:
        session.delete(row)
        session.commit()
    return Response(status_code=204)


@router.post("/friends/{target_id}", status_code=204)
def request_friend(target_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    target_user(session, user, target_id)
    low, high = sorted((user.id, target_id))
    if session.get(CommunityFriendship, (low, high)):
        raise HTTPException(409, "A friendship or request already exists")
    session.add(CommunityFriendship(user_low_id=low, user_high_id=high, requester_id=user.id))
    commit_unique(session)
    return Response(status_code=204)


@router.put("/friends/{target_id}", status_code=204)
def accept_friend(target_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    target_user(session, user, target_id)
    row = session.get(CommunityFriendship, tuple(sorted((user.id, target_id))))
    if not row or row.requester_id != target_id or row.accepted:
        raise HTTPException(404, "Incoming friend request not found")
    row.accepted = True
    session.add(row)
    session.commit()
    return Response(status_code=204)


@router.delete("/friends/{target_id}", status_code=204)
def remove_friend(target_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    target_user(session, user, target_id)
    row = session.get(CommunityFriendship, tuple(sorted((user.id, target_id))))
    if not row:
        raise HTTPException(404, "Friendship or request not found")
    session.delete(row)
    session.commit()
    return Response(status_code=204)


def group_out(session: Session, group: CommunityGroup, user: User) -> dict:
    count = session.exec(select(func.count()).select_from(CommunityGroupMember)
                         .where(CommunityGroupMember.group_id == group.id)).one()
    return {"id": group.id, "name": group.name, "members": count,
            "joined": session.get(CommunityGroupMember, (group.id, user.id)) is not None}


@router.get("/groups")
def list_groups(user: CurrentUser, session: Session = Depends(get_session)):
    groups = session.exec(select(CommunityGroup).order_by(CommunityGroup.created_at.desc(), CommunityGroup.id.desc()).limit(200)).all()
    ids = [group.id for group in groups]
    if not ids:
        return []
    counts = dict(session.exec(select(CommunityGroupMember.group_id, func.count()).where(
        CommunityGroupMember.group_id.in_(ids)).group_by(CommunityGroupMember.group_id)).all())
    joined = set(session.exec(select(CommunityGroupMember.group_id).where(
        CommunityGroupMember.group_id.in_(ids), CommunityGroupMember.user_id == user.id)).all())
    return [{"id": group.id, "name": group.name, "members": counts.get(group.id, 0),
             "joined": group.id in joined} for group in groups]


@router.post("/groups", status_code=201)
def create_group(body: GroupBody, user: CurrentUser, session: Session = Depends(get_session)):
    group = CommunityGroup(name=body.name, creator_id=user.id)
    session.add(group)
    session.flush()
    session.add(CommunityGroupMember(group_id=group.id, user_id=user.id))
    session.commit()
    session.refresh(group)
    return group_out(session, group, user)


@router.put("/groups/{group_id}/membership", status_code=204)
def join_group(group_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    if not session.get(CommunityGroup, group_id):
        raise HTTPException(404, "Group not found")
    if not session.get(CommunityGroupMember, (group_id, user.id)):
        session.add(CommunityGroupMember(group_id=group_id, user_id=user.id))
        commit_unique(session)
    return Response(status_code=204)


@router.delete("/groups/{group_id}/membership", status_code=204)
def leave_group(group_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    if not session.get(CommunityGroup, group_id):
        raise HTTPException(404, "Group not found")
    membership = session.get(CommunityGroupMember, (group_id, user.id))
    if membership:
        session.delete(membership)
        session.commit()
    return Response(status_code=204)

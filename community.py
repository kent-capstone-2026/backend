"""The community: readers follow each other and share posts (a thought, photos, a book with
stars, a passage, a poll) that others like, vote on and comment on. Two readers who follow
each other are friends.

    GET    /community/feed                       you and the readers you follow, newest first
    POST   /community/posts                      share a post (a multipart form, for photos)
    DELETE /community/posts/{id}                 delete your own post
    PUT    /community/posts/{id}/like            like it; DELETE takes the like back
    PUT    /community/posts/{id}/vote            answer a poll, or change your answer
    GET    /community/posts/{id}/comments        its comments, each with its replies
    POST   /community/posts/{id}/comments        comment, or reply with parent_id
    DELETE /community/comments/{id}              delete your comment, or one on your post
    GET    /community/photos/{id}/{n}.jpg        a post's photo (public, see below)
    GET    /community/readers                    readers by name or username; suggestions without q
    GET    /community/following                  readers you follow
    GET    /community/friends                    readers you follow who follow you, with what they're reading
    PUT    /community/follows/{user_id}          follow; DELETE unfollows
    GET    /community/profiles/{user_id|me}      a reader's profile: current book, goal, pinned and recent posts
    GET    /community/profiles/{user_id}/posts   more of their posts (pinned ones excluded), newest first
    PUT    /community/posts/{id}/pin             pin your post to the top of your profile; DELETE unpins

Every signed-in reader can see every post; members-only posts come with groups. Readers are
shown by their profile name, else their account name, never their email address, and search
never matches email addresses either.

Photos load in image tags, which can't send a token, so like profile photos they are served
without one: the post's id is a random UUID, so a photo's address can't be guessed.
"""

import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlmodel import Session, delete, select

import images
import storage
from auth.deps import CurrentUser
from database import get_session
from library import authors_by_book, to_items
from models import (
    Book,
    BookshelfEntry,
    Follow,
    PollVote,
    Post,
    PostComment,
    PostKind,
    PostLike,
    ProfilePhoto,
    ReadingProgress,
    User,
    UserProfile,
    utcnow,
)
from books import book_cover
from settings import settings

log = logging.getLogger(__name__)
router = APIRouter(prefix="/community", tags=["community"])

FEED_PAGE = 20
MAX_POST_TEXT = 2000
MAX_COMMENT_TEXT = 1000
MAX_PHOTOS = 4
POLL_OPTIONS = (2, 4)
MAX_POLL_OPTION = 80
READING = (ReadingProgress.JUST_STARTED, ReadingProgress.HALFWAY, ReadingProgress.ALMOST_FINISHED)
# Pinned posts per profile, as on TikTok: enough to feature a few, not enough to bury the rest.
MAX_PINNED = 3
PROFILE_POSTS = 10


# --- Output shapes -----------------------------------------------------------------------------


class ReaderOut(BaseModel):
    id: uuid.UUID
    name: str
    username: str | None
    avatar_tone: str
    # Path of their profile photo on this API, or null.
    photo: str | None
    # You follow them / they follow you. Both means friends.
    following: bool
    follows_you: bool


class ReadingOut(BaseModel):
    book_name: str
    authors: list[str]
    cover_url: str | None
    open_library_key: str | None
    # just_started, halfway or almost_finished
    reading_progress: str
    # How far through (0-100) when known.
    progress_percent: int | None


class FriendOut(ReaderOut):
    # Whether they let friends see what they're reading (their profile setting).
    reading_shared: bool
    # The book they started most recently and haven't finished, if any, when they share it.
    reading: ReadingOut | None


class PostBookOut(BaseModel):
    open_library_key: str | None
    book_name: str
    authors: list[str]
    cover_url: str | None
    first_publish_year: int | None


class PhotoOut(BaseModel):
    # Path on this API.
    url: str
    width: int
    height: int


class PollOptionOut(BaseModel):
    text: str
    votes: int


class PollOut(BaseModel):
    options: list[PollOptionOut]
    total: int
    # The option you picked, or null.
    voted: int | None


class CommentPreview(BaseModel):
    author: str
    text: str


class PostOut(BaseModel):
    id: uuid.UUID
    author: ReaderOut
    kind: str
    text: str
    book: PostBookOut | None
    rating: int | None
    spoiler: bool
    photos: list[PhotoOut]
    poll: PollOut | None
    likes: int
    liked: bool
    comments: int
    # The newest comment, shown under the post.
    latest_comment: CommentPreview | None
    own: bool
    # Pinned to the top of the author's profile.
    pinned: bool
    created_at: datetime


class CommentOut(BaseModel):
    id: uuid.UUID
    author: ReaderOut
    text: str
    own: bool
    # You can delete it: it is yours, or it is on your post.
    can_delete: bool
    created_at: datetime
    replies: list["CommentOut"]


class VoteIn(BaseModel):
    option: int = Field(ge=0)


class CommentIn(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_COMMENT_TEXT)
    parent_id: uuid.UUID | None = None


# --- Readers -----------------------------------------------------------------------------------


def display_name(user: User, profile: UserProfile | None) -> str:
    """What other readers see. Never derived from the email address."""
    if profile and profile.name.strip():
        return profile.name.strip()
    return " ".join(filter(None, [user.first_name, user.last_name])) or "A reader"


def readers_out(session: Session, me: uuid.UUID, users: list[User]) -> list[ReaderOut]:
    """Any number of readers in four queries."""
    ids = [u.id for u in users]
    if not ids:
        return []
    profiles = {p.user_id: p for p in session.exec(select(UserProfile).where(UserProfile.user_id.in_(ids))).all()}
    photos = dict(session.exec(select(ProfilePhoto.user_id, ProfilePhoto.digest).where(ProfilePhoto.user_id.in_(ids))).all())
    follows = session.exec(
        select(Follow.follower_id, Follow.followee_id).where(
            or_((Follow.follower_id == me) & Follow.followee_id.in_(ids), (Follow.followee_id == me) & Follow.follower_id.in_(ids))
        )
    ).all()
    i_follow = {followee for follower, followee in follows if follower == me}
    follow_me = {follower for follower, followee in follows if followee == me}
    out = []
    for user in users:
        profile = profiles.get(user.id)
        out.append(
            ReaderOut(
                id=user.id,
                name=display_name(user, profile),
                username=(profile.username or None) if profile else None,
                avatar_tone=profile.avatar_tone if profile else "clay",
                photo=f"/profile/photos/{user.id}/{photos[user.id]}.jpg" if user.id in photos else None,
                following=user.id in i_follow,
                follows_you=user.id in follow_me,
            )
        )
    return out


def reader_out(session: Session, me: uuid.UUID, user: User) -> ReaderOut:
    return readers_out(session, me, [user])[0]


def get_user(session: Session, user_id: uuid.UUID) -> User:
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "No such reader")
    return user


# --- Posts -------------------------------------------------------------------------------------


def posts_out(session: Session, me: uuid.UUID, posts: list[Post]) -> list[PostOut]:
    """Any number of posts in a fixed number of queries, whatever the page size."""
    if not posts:
        return []
    ids = [p.id for p in posts]
    likes = dict(session.exec(select(PostLike.post_id, func.count()).where(PostLike.post_id.in_(ids)).group_by(PostLike.post_id)).all())
    liked = set(session.exec(select(PostLike.post_id).where(PostLike.post_id.in_(ids), PostLike.user_id == me)).all())
    comment_counts = dict(
        session.exec(select(PostComment.post_id, func.count()).where(PostComment.post_id.in_(ids)).group_by(PostComment.post_id)).all()
    )
    latest = {
        c.post_id: c
        for c in session.exec(
            select(PostComment)
            .where(PostComment.post_id.in_(ids))
            .ext(distinct_on(PostComment.post_id))
            .order_by(PostComment.post_id, PostComment.id.desc())
        ).all()
    }
    poll_ids = [p.id for p in posts if p.kind == PostKind.POLL.value]
    tallies: dict[uuid.UUID, dict[int, int]] = {}
    my_votes: dict[uuid.UUID, int] = {}
    if poll_ids:
        for post_id, option, votes in session.exec(
            select(PollVote.post_id, PollVote.option, func.count()).where(PollVote.post_id.in_(poll_ids)).group_by(PollVote.post_id, PollVote.option)
        ).all():
            tallies.setdefault(post_id, {})[option] = votes
        my_votes = dict(session.exec(select(PollVote.post_id, PollVote.option).where(PollVote.post_id.in_(poll_ids), PollVote.user_id == me)).all())

    book_ids = [p.book_id for p in posts if p.book_id is not None]
    books = {b.id: b for b in session.exec(select(Book).where(Book.id.in_(book_ids))).all()} if book_ids else {}
    book_authors = authors_by_book(session, book_ids)

    user_ids = {p.author_id for p in posts} | {c.author_id for c in latest.values()}
    users = session.exec(select(User).where(User.id.in_(user_ids))).all()
    readers = {r.id: r for r in readers_out(session, me, list(users))}

    out = []
    for post in posts:
        book = books.get(post.book_id) if post.book_id else None
        poll = None
        if post.kind == PostKind.POLL.value:
            counts = tallies.get(post.id, {})
            poll = PollOut(
                options=[PollOptionOut(text=text, votes=counts.get(i, 0)) for i, text in enumerate(post.poll_options)],
                total=sum(counts.values()),
                voted=my_votes.get(post.id),
            )
        comment = latest.get(post.id)
        out.append(
            PostOut(
                id=post.id,
                author=readers[post.author_id],
                kind=post.kind,
                text=post.text,
                book=PostBookOut(
                    open_library_key=book.open_library_key,
                    book_name=book.book_name,
                    authors=book_authors.get(book.id, []),
                    cover_url=book_cover(book),
                    first_publish_year=book.first_publish_year,
                )
                if book
                else None,
                rating=post.rating,
                spoiler=post.spoiler,
                photos=[PhotoOut(url=f"/community/photos/{post.id}/{i}.jpg", width=p["width"], height=p["height"]) for i, p in enumerate(post.photos)],
                poll=poll,
                likes=likes.get(post.id, 0),
                liked=post.id in liked,
                comments=comment_counts.get(post.id, 0),
                latest_comment=CommentPreview(author=readers[comment.author_id].name, text=comment.text) if comment else None,
                own=post.author_id == me,
                pinned=post.pinned_at is not None,
                created_at=post.created_at,
            )
        )
    return out


def post_out(session: Session, me: uuid.UUID, post: Post) -> PostOut:
    return posts_out(session, me, [post])[0]


def get_post(session: Session, post_id: uuid.UUID) -> Post:
    post = session.get(Post, post_id)
    if post is None:
        raise HTTPException(404, "No such post")
    return post


def like_pattern(q: str) -> str:
    """`q` as a case-insensitive substring pattern, with LIKE's wildcards taken literally."""
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@router.get("/feed")
def feed(
    user: CurrentUser,
    before: uuid.UUID | None = None,
    q: str | None = Query(None, max_length=100),
    limit: int = Query(FEED_PAGE, ge=1, le=50),
    session: Session = Depends(get_session),
) -> list[PostOut]:
    """Your posts and those of readers you follow, newest first; pass the last post's id as
    `before` for the next page. A search (`q`) looks through everyone's posts."""
    stmt = select(Post)
    if q and q.strip():
        stmt = stmt.where(Post.text.ilike(like_pattern(q.strip()), escape="\\"))
    else:
        followed = select(Follow.followee_id).where(Follow.follower_id == user.id)
        stmt = stmt.where(or_(Post.author_id == user.id, Post.author_id.in_(followed)))
    if before:
        stmt = stmt.where(Post.id < before)
    posts = session.exec(stmt.order_by(Post.id.desc()).limit(limit)).all()
    return posts_out(session, user.id, list(posts))


def clean_text(value: str) -> str:
    return value.strip()


def store_photos(user: User, uploads: list[UploadFile]) -> list[dict]:
    """Normalise and store a post's photos; on any failure, remove the ones already stored."""
    if not storage.configured():
        raise HTTPException(503, "Photo storage is not configured")
    limit = settings.scan_max_upload_mb * 1024 * 1024
    folder = f"posts/{user.id}/{uuid.uuid4().hex}"
    stored: list[dict] = []
    try:
        for index, upload in enumerate(uploads):
            if upload.content_type not in images.ACCEPTED_CONTENT_TYPES:
                raise HTTPException(415, "Photos must be JPEG, PNG, WebP or HEIC")
            data = upload.file.read(limit + 1)
            if len(data) > limit:
                raise HTTPException(413, f"Each photo must be under {settings.scan_max_upload_mb} MB")
            try:
                photo = images.feed_photo(data)
            except images.BadImage as e:
                raise HTTPException(422, str(e))
            pathname = f"{folder}/{index}.jpg"
            storage.put_photo(pathname, photo.data)
            stored.append({"pathname": pathname, "width": photo.width, "height": photo.height})
    except Exception:
        if stored:
            try:
                storage.delete_photos([p["pathname"] for p in stored])
            except Exception:
                log.exception("could not clean up the photos of an unsaved post")
        raise
    return stored


@router.post("/posts", status_code=201)
def create_post(
    user: CurrentUser,
    kind: PostKind = Form(...),
    text: str = Form("", max_length=MAX_POST_TEXT),
    open_library_key: str | None = Form(None),
    rating: int | None = Form(None, ge=1, le=5),
    spoiler: bool = Form(False),
    poll_options: list[str] | None = Form(None),
    photos: list[UploadFile] | None = File(None),
    session: Session = Depends(get_session),
) -> PostOut:
    """Text and passage posts need text; a book post needs a book (an Open Library key from
    the reader's library) and may have stars; a poll needs a question and two to four
    options; a photo post needs one to four photos. Anything that doesn't belong to the kind
    is refused rather than silently dropped."""
    text = clean_text(text)
    options = [clean_text(o) for o in poll_options or []]
    uploads = photos or []

    if kind in (PostKind.TEXT, PostKind.PASSAGE, PostKind.POLL) and not text:
        raise HTTPException(422, "Write something first" if kind != PostKind.POLL else "Ask a question")
    if kind == PostKind.BOOK and not open_library_key:
        raise HTTPException(422, "Choose a book")
    if open_library_key and kind not in (PostKind.BOOK, PostKind.PASSAGE):
        raise HTTPException(422, "Only book and passage posts have a book")
    if rating is not None and kind != PostKind.BOOK:
        raise HTTPException(422, "Only book posts have stars")
    if kind == PostKind.POLL:
        low, high = POLL_OPTIONS
        if not low <= len(options) <= high or not all(options):
            raise HTTPException(422, f"A poll needs {low} to {high} options")
        if any(len(o) > MAX_POLL_OPTION for o in options):
            raise HTTPException(422, f"Keep each option under {MAX_POLL_OPTION} characters")
        if len({o.lower() for o in options}) != len(options):
            raise HTTPException(422, "Each option must be different")
    elif options:
        raise HTTPException(422, "Only polls have options")
    if kind == PostKind.PHOTO:
        if not 1 <= len(uploads) <= MAX_PHOTOS:
            raise HTTPException(422, f"Add one to {MAX_PHOTOS} photos")
    elif uploads:
        raise HTTPException(422, "Only photo posts have photos")

    book_id = None
    if open_library_key:
        book_id = session.exec(select(Book.id).where(Book.open_library_key == open_library_key)).first()
        if book_id is None:
            raise HTTPException(422, "Add the book to your library first")

    stored = store_photos(user, uploads) if uploads else []
    post = Post(
        author_id=user.id,
        kind=kind.value,
        text=text,
        book_id=book_id,
        rating=rating,
        spoiler=spoiler,
        photos=stored,
        poll_options=options,
    )
    session.add(post)
    session.commit()
    session.refresh(post)
    return post_out(session, user.id, post)


@router.delete("/posts/{post_id}", status_code=204)
def delete_post(post_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)):
    post = get_post(session, post_id)
    if post.author_id != user.id:
        raise HTTPException(403, "You can only delete your own posts")
    pathnames = [p["pathname"] for p in post.photos]
    # Likes, votes and comments go with it (ON DELETE CASCADE).
    session.delete(post)
    session.commit()
    if pathnames:
        try:
            storage.delete_photos(pathnames)
        except Exception:
            log.exception("could not delete the photos of post %s", post_id)


@router.put("/posts/{post_id}/like")
def like(post_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)) -> PostOut:
    post = get_post(session, post_id)
    session.exec(insert(PostLike).values(post_id=post.id, user_id=user.id, created_at=utcnow()).on_conflict_do_nothing())
    session.commit()
    return post_out(session, user.id, post)


@router.delete("/posts/{post_id}/like")
def unlike(post_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)) -> PostOut:
    post = get_post(session, post_id)
    session.exec(delete(PostLike).where(PostLike.post_id == post.id, PostLike.user_id == user.id))
    session.commit()
    return post_out(session, user.id, post)


@router.put("/posts/{post_id}/vote")
def vote(post_id: uuid.UUID, body: VoteIn, user: CurrentUser, session: Session = Depends(get_session)) -> PostOut:
    post = get_post(session, post_id)
    if post.kind != PostKind.POLL.value:
        raise HTTPException(422, "That post isn't a poll")
    if body.option >= len(post.poll_options):
        raise HTTPException(422, "No such option")
    stmt = insert(PollVote).values(post_id=post.id, user_id=user.id, option=body.option)
    session.exec(stmt.on_conflict_do_update(index_elements=["post_id", "user_id"], set_={"option": stmt.excluded.option}))
    session.commit()
    return post_out(session, user.id, post)


# --- Photos ------------------------------------------------------------------------------------


@router.get("/photos/{post_id}/{index}.jpg")
def post_photo(post_id: uuid.UUID, index: int, session: Session = Depends(get_session)) -> Response:
    post = session.get(Post, post_id)
    if post is None or not 0 <= index < len(post.photos):
        raise HTTPException(404, "Photo not found")
    data = storage.get_photo(post.photos[index]["pathname"])
    # A post's photos never change, so browsers and CDNs can keep them for good.
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=31536000, immutable"})


# --- Comments ----------------------------------------------------------------------------------


@router.get("/posts/{post_id}/comments")
def comments(post_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)) -> list[CommentOut]:
    """Oldest first, each with its replies (also oldest first)."""
    post = get_post(session, post_id)
    rows = session.exec(select(PostComment).where(PostComment.post_id == post.id).order_by(PostComment.id)).all()
    users = session.exec(select(User).where(User.id.in_({c.author_id for c in rows}))).all() if rows else []
    readers = {r.id: r for r in readers_out(session, user.id, list(users))}

    def out(c: PostComment) -> CommentOut:
        return CommentOut(
            id=c.id,
            author=readers[c.author_id],
            text=c.text,
            own=c.author_id == user.id,
            can_delete=c.author_id == user.id or post.author_id == user.id,
            created_at=c.created_at,
            replies=[],
        )

    threads: dict[uuid.UUID, CommentOut] = {}
    for c in rows:
        if c.parent_id is None:
            threads[c.id] = out(c)
        elif c.parent_id in threads:
            threads[c.parent_id].replies.append(out(c))
    return list(threads.values())


@router.post("/posts/{post_id}/comments", status_code=201)
def add_comment(post_id: uuid.UUID, body: CommentIn, user: CurrentUser, session: Session = Depends(get_session)) -> CommentOut:
    post = get_post(session, post_id)
    text = clean_text(body.text)
    if not text:
        raise HTTPException(422, "Write a comment first")
    parent_id = None
    if body.parent_id:
        parent = session.get(PostComment, body.parent_id)
        if parent is None or parent.post_id != post.id:
            raise HTTPException(404, "No such comment on this post")
        # One level of replies: answering a reply joins the same thread.
        parent_id = parent.parent_id or parent.id
    comment = PostComment(post_id=post.id, author_id=user.id, parent_id=parent_id, text=text)
    session.add(comment)
    session.commit()
    session.refresh(comment)
    return CommentOut(
        id=comment.id,
        author=reader_out(session, user.id, user),
        text=comment.text,
        own=True,
        can_delete=True,
        created_at=comment.created_at,
        replies=[],
    )


@router.delete("/comments/{comment_id}", status_code=204)
def delete_comment(comment_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)):
    comment = session.get(PostComment, comment_id)
    if comment is None:
        raise HTTPException(404, "No such comment")
    post_author = session.exec(select(Post.author_id).where(Post.id == comment.post_id)).one()
    if user.id not in (comment.author_id, post_author):
        raise HTTPException(403, "You can only delete your comments, or comments on your posts")
    # Its replies go with it (ON DELETE CASCADE).
    session.delete(comment)
    session.commit()


# --- Following ---------------------------------------------------------------------------------


@router.get("/readers")
def readers(
    user: CurrentUser,
    q: str | None = Query(None, max_length=60),
    limit: int = Query(20, ge=1, le=50),
    session: Session = Depends(get_session),
) -> list[ReaderOut]:
    """Readers whose name or username contains `q`. Without `q`: the newest readers you don't
    follow yet, as suggestions."""
    stmt = select(User).outerjoin(UserProfile, UserProfile.user_id == User.id).where(User.id != user.id)
    if q and q.strip():
        pattern = like_pattern(q.strip().lstrip("@"))
        full_name = func.concat_ws(" ", User.first_name, User.last_name)
        stmt = stmt.where(
            or_(
                UserProfile.name.ilike(pattern, escape="\\"),
                UserProfile.username.ilike(pattern, escape="\\"),
                # The account name only counts when there's no profile name hiding it.
                (UserProfile.user_id.is_(None) | (func.trim(UserProfile.name) == "")) & full_name.ilike(pattern, escape="\\"),
            )
        )
        stmt = stmt.order_by(func.coalesce(UserProfile.name, full_name))
    else:
        followed = select(Follow.followee_id).where(Follow.follower_id == user.id)
        stmt = stmt.where(User.id.not_in(followed)).order_by(User.created_at.desc())
    users = session.exec(stmt.limit(limit)).all()
    return readers_out(session, user.id, list(users))


@router.get("/following")
def following(user: CurrentUser, session: Session = Depends(get_session)) -> list[ReaderOut]:
    users = session.exec(
        select(User).join(Follow, Follow.followee_id == User.id).where(Follow.follower_id == user.id).order_by(Follow.created_at.desc())
    ).all()
    return readers_out(session, user.id, list(users))


@router.get("/friends")
def friends(user: CurrentUser, session: Session = Depends(get_session)) -> list[FriendOut]:
    """Readers you follow who follow you back, with the book each started most recently and
    hasn't finished, for those who chose to share it."""
    follows_me = select(Follow.follower_id).where(Follow.followee_id == user.id)
    users = session.exec(
        select(User)
        .join(Follow, Follow.followee_id == User.id)
        .where(Follow.follower_id == user.id, User.id.in_(follows_me))
        .order_by(Follow.created_at.desc())
    ).all()
    if not users:
        return []
    # Only friends who turned on sharing in their profile have their reading looked up at all.
    sharing = set(
        session.exec(select(UserProfile.user_id).where(UserProfile.user_id.in_([u.id for u in users]), UserProfile.share_reading)).all()
    )
    entries = session.exec(
        select(BookshelfEntry)
        .where(BookshelfEntry.owner_id.in_(sharing), BookshelfEntry.reading_progress.in_(READING))
        .ext(distinct_on(BookshelfEntry.owner_id))
        .order_by(BookshelfEntry.owner_id, BookshelfEntry.created_at.desc())
    ).all() if sharing else []
    owner_of = {e.id: e.owner_id for e in entries}
    items = {owner_of[i.id]: i for i in to_items(session, list(entries))} if entries else {}
    out = []
    for reader in readers_out(session, user.id, list(users)):
        item = items.get(reader.id)
        out.append(
            FriendOut(
                **reader.model_dump(),
                reading_shared=reader.id in sharing,
                reading=ReadingOut(
                    book_name=item.book_name,
                    authors=item.authors,
                    cover_url=item.cover_url,
                    open_library_key=item.open_library_key,
                    reading_progress=item.reading_progress,
                    progress_percent=item.progress_percent,
                )
                if item
                else None,
            )
        )
    return out


@router.put("/follows/{user_id}")
def follow(user_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)) -> ReaderOut:
    if user_id == user.id:
        raise HTTPException(422, "You can't follow yourself")
    other = get_user(session, user_id)
    session.exec(insert(Follow).values(follower_id=user.id, followee_id=other.id, created_at=utcnow()).on_conflict_do_nothing())
    session.commit()
    return reader_out(session, user.id, other)


@router.delete("/follows/{user_id}")
def unfollow(user_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)) -> ReaderOut:
    other = get_user(session, user_id)
    session.exec(delete(Follow).where(Follow.follower_id == user.id, Follow.followee_id == other.id))
    session.commit()
    return reader_out(session, user.id, other)


# --- Profiles ------------------------------------------------------------------------------------


class GoalOut(BaseModel):
    year: int
    # Books they mean to finish this year; null when they haven't set a goal this year.
    target: int | None
    # Books finished this year so far.
    finished: int


class ReaderProfileOut(BaseModel):
    reader: ReaderOut
    bio: str
    title: str
    banner: str
    is_me: bool
    # The book they started most recently and haven't finished. Shown to the reader themselves,
    # and to friends when the reader shares it (their profile setting), as on /friends.
    reading: ReadingOut | None
    goal: GoalOut
    # Pinned first, most recently pinned on top; then the newest of the rest.
    pinned: list[PostOut]
    posts: list[PostOut]
    post_count: int


def current_book(session: Session, user_id: uuid.UUID) -> ReadingOut | None:
    entry = session.exec(
        select(BookshelfEntry)
        .where(BookshelfEntry.owner_id == user_id, BookshelfEntry.reading_progress.in_(READING))
        .order_by(BookshelfEntry.created_at.desc())
        .limit(1)
    ).first()
    if entry is None:
        return None
    item = to_items(session, [entry])[0]
    return ReadingOut(
        book_name=item.book_name,
        authors=item.authors,
        cover_url=item.cover_url,
        open_library_key=item.open_library_key,
        reading_progress=item.reading_progress,
        progress_percent=item.progress_percent,
    )


def goal_of(session: Session, user_id: uuid.UUID, profile: UserProfile | None) -> GoalOut:
    year = utcnow().year
    start = datetime(year, 1, 1, tzinfo=timezone.utc)
    finished = session.exec(
        select(func.count()).select_from(BookshelfEntry).where(
            BookshelfEntry.owner_id == user_id,
            BookshelfEntry.finished_at >= start,
            BookshelfEntry.finished_at < start.replace(year=year + 1),
        )
    ).one()
    target = profile.reading_goal if profile and profile.reading_goal_year == year else None
    return GoalOut(year=year, target=target, finished=finished)


def profile_posts(session: Session, user_id: uuid.UUID, before: uuid.UUID | None, limit: int):
    stmt = select(Post).where(Post.author_id == user_id, Post.pinned_at.is_(None))
    if before:
        stmt = stmt.where(Post.id < before)
    return list(session.exec(stmt.order_by(Post.id.desc()).limit(limit)).all())


def reader_profile(session: Session, me: User, user: User) -> ReaderProfileOut:
    profile = session.get(UserProfile, user.id)
    reader = reader_out(session, me.id, user)
    is_me = user.id == me.id
    friends = reader.following and reader.follows_you
    show_reading = is_me or (friends and bool(profile and profile.share_reading))
    pinned = session.exec(select(Post).where(Post.author_id == user.id, Post.pinned_at.is_not(None)).order_by(Post.pinned_at.desc())).all()
    recent = profile_posts(session, user.id, None, PROFILE_POSTS)
    shown = posts_out(session, me.id, list(pinned) + recent)
    return ReaderProfileOut(
        reader=reader,
        bio=profile.bio if profile else "",
        title=profile.title if profile else "",
        banner=profile.banner if profile else "#4A6530",
        is_me=is_me,
        reading=current_book(session, user.id) if show_reading else None,
        goal=goal_of(session, user.id, profile),
        pinned=shown[: len(pinned)],
        posts=shown[len(pinned):],
        post_count=session.exec(select(func.count()).select_from(Post).where(Post.author_id == user.id)).one(),
    )


@router.get("/profiles/me")
def my_profile(user: CurrentUser, session: Session = Depends(get_session)) -> ReaderProfileOut:
    return reader_profile(session, user, user)


@router.get("/profiles/{user_id}")
def profile_of(user_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)) -> ReaderProfileOut:
    return reader_profile(session, user, get_user(session, user_id))


@router.get("/profiles/{user_id}/posts")
def posts_of(
    user_id: uuid.UUID,
    user: CurrentUser,
    before: uuid.UUID | None = None,
    limit: int = Query(FEED_PAGE, ge=1, le=50),
    session: Session = Depends(get_session),
) -> list[PostOut]:
    """More of a reader's posts, newest first; pinned ones are on the profile already."""
    other = get_user(session, user_id)
    return posts_out(session, user.id, profile_posts(session, other.id, before, limit))


@router.put("/posts/{post_id}/pin")
def pin(post_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)) -> PostOut:
    post = get_post(session, post_id)
    if post.author_id != user.id:
        raise HTTPException(403, "You can only pin your own posts")
    if post.pinned_at is None:
        pinned = session.exec(select(func.count()).select_from(Post).where(Post.author_id == user.id, Post.pinned_at.is_not(None))).one()
        if pinned >= MAX_PINNED:
            raise HTTPException(409, f"You can pin up to {MAX_PINNED} posts. Unpin one first.")
        post.pinned_at = utcnow()
        session.commit()
    return post_out(session, user.id, post)


@router.delete("/posts/{post_id}/pin")
def unpin(post_id: uuid.UUID, user: CurrentUser, session: Session = Depends(get_session)) -> PostOut:
    post = get_post(session, post_id)
    if post.author_id != user.id:
        raise HTTPException(403, "You can only pin your own posts")
    post.pinned_at = None
    session.commit()
    return post_out(session, user.id, post)

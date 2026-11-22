import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from models import Book, BookshelfEntry, CustomBook, Review, User


def add(session, *rows):
    session.add_all(rows)
    session.commit()


def make_user(email="reader@example.com"):
    return User(first_name="Ada", last_name="Reader", email=email)


# The database, not the app, refuses a reference to a row that doesn't exist.
def test_references_to_rows_that_do_not_exist_are_rejected(session):
    book = Book(book_name="Dune")
    add(session, book)

    session.add(Review(book_id=book.id, user_id=uuid.uuid4(), rating=5))

    with pytest.raises(IntegrityError):
        session.commit()


# A foreign key can't point at two tables, so this check is the only thing stopping
# a shelf entry with no book or with two.
@pytest.mark.parametrize("has_book, has_custom_book", [(False, False), (True, True)])
def test_a_shelf_entry_needs_exactly_one_book(session, has_book, has_custom_book):
    user, book = make_user(), Book(book_name="Dune")
    add(session, user, book)
    custom = CustomBook(book_name="Zine", author="me", created_by_id=user.id)
    add(session, custom)

    session.add(
        BookshelfEntry(
            owner_id=user.id,
            book_id=book.id if has_book else None,
            custom_book_id=custom.id if has_custom_book else None,
        )
    )

    with pytest.raises(IntegrityError):
        session.commit()


# Averages break if a rating can be 0 or 6, even if some future code forgets to
# validate.
@pytest.mark.parametrize("rating", [0, 6])
def test_ratings_outside_one_to_five_are_rejected(session, rating):
    user, book = make_user(), Book(book_name="Dune")
    add(session, user, book)

    session.add(Review(book_id=book.id, user_id=user.id, rating=rating))

    with pytest.raises(IntegrityError):
        session.commit()


# Without this one person could rate a book repeatedly and move its average.
def test_a_user_can_review_a_book_only_once(session):
    user, book = make_user(), Book(book_name="Dune")
    add(session, user, book)
    add(session, Review(book_id=book.id, user_id=user.id, rating=5))

    session.add(Review(book_id=book.id, user_id=user.id, rating=1))

    with pytest.raises(IntegrityError):
        session.commit()


# Two accounts with the same email would make logging in ambiguous.
def test_two_users_cannot_share_an_email(session):
    add(session, make_user("same@example.com"))

    session.add(make_user("same@example.com"))

    with pytest.raises(IntegrityError):
        session.commit()

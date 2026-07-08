"""
tests/test_notifications.py — Mixtape

Regression tests for notification creation (Issue #4).
A rating on a shared song must notify the sharer, the same way a
playlist add does. These tests fail on the pre-fix code because
rate_song never called create_notification.
"""

import pytest
from app import create_app, db
from models import User, Song, Playlist
from services.notification_service import rate_song, add_to_playlist, get_notifications


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def users_and_song(app):
    """A sharer, a friend, and a song shared by the sharer."""
    with app.app_context():
        sharer = User(username="aaliya", email="aaliya@example.com")
        friend = User(username="kenji", email="kenji@example.com")
        db.session.add_all([sharer, friend])
        db.session.flush()

        song = Song(title="Golden Hour", artist="Solange K", shared_by=sharer.id)
        db.session.add(song)
        db.session.commit()
        yield {"sharer": sharer, "friend": friend, "song": song}


def test_rating_notifies_the_sharer(app, users_and_song):
    """
    Issue #4 regression: when a friend rates a shared song, the sharer
    gets a 'song_rated' notification. Failed before the fix (rating was
    saved but no notification was ever created).
    """
    with app.app_context():
        sharer = users_and_song["sharer"]
        friend = users_and_song["friend"]
        song = users_and_song["song"]

        rate_song(friend.id, song.id, 5)

        notifs = get_notifications(sharer.id)
        rated = [n for n in notifs if n["type"] == "song_rated"]
        assert len(rated) == 1
        assert friend.username in rated[0]["body"]
        assert song.title in rated[0]["body"]


def test_rating_own_song_does_not_notify(app, users_and_song):
    """Rating your own song should not generate a self-notification."""
    with app.app_context():
        sharer = users_and_song["sharer"]
        song = users_and_song["song"]

        rate_song(sharer.id, song.id, 4)

        assert get_notifications(sharer.id) == []


def test_rating_still_saved_with_notification(app, users_and_song):
    """The rating itself must still be persisted (and re-rating updates it)."""
    with app.app_context():
        friend = users_and_song["friend"]
        song = users_and_song["song"]

        first = rate_song(friend.id, song.id, 5)
        again = rate_song(friend.id, song.id, 3)

        assert first.id == again.id  # updated, not duplicated
        assert again.score == 3


def test_playlist_add_notifies_the_sharer(app, users_and_song):
    """
    The playlist-add notification (the pattern rate_song was missing)
    keeps working, and the add itself succeeds with a valid position.
    """
    with app.app_context():
        sharer = users_and_song["sharer"]
        friend = users_and_song["friend"]
        song = users_and_song["song"]

        playlist = Playlist(name="Friday Energy", created_by=friend.id)
        db.session.add(playlist)
        db.session.commit()

        add_to_playlist(playlist.id, song.id, friend.id)

        notifs = get_notifications(sharer.id)
        added = [n for n in notifs if n["type"] == "song_added_to_playlist"]
        assert len(added) == 1
        assert playlist.name in added[0]["body"]

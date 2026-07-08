"""
tests/test_feed.py — Mixtape

Regression tests for the "Friends Listening Now" feed (Issue #2).
Only friends who listened *today* (UTC) should appear. These tests fail
on the pre-fix code, which used a rolling 24-hour window and kept
yesterday-evening listens visible all the next morning.
"""

import pytest
from datetime import datetime, timedelta, timezone
from app import create_app, db
from models import User, Song, ListeningEvent, friendships
from services.feed_service import get_friends_listening_now, get_activity_feed


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def social_graph(app):
    """A user with two friends and one song to listen to."""
    with app.app_context():
        me = User(username="nova", email="nova@example.com")
        friend_a = User(username="darius", email="darius@example.com")
        friend_b = User(username="simone", email="simone@example.com")
        db.session.add_all([me, friend_a, friend_b])
        db.session.flush()

        for f in (friend_a, friend_b):
            db.session.execute(friendships.insert().values(user_id=me.id, friend_id=f.id))

        song = Song(title="Neon City", artist="Static Era", shared_by=me.id)
        db.session.add(song)
        db.session.commit()
        yield {"me": me, "friend_a": friend_a, "friend_b": friend_b, "song": song}


def _start_of_today_utc():
    now = datetime.now(timezone.utc)
    return datetime.combine(now.date(), datetime.min.time(), tzinfo=timezone.utc)


def test_yesterday_evening_listen_is_excluded(app, social_graph):
    """
    Issue #2 regression: a friend whose last listen was 23:59 yesterday
    must NOT appear in listening-now this morning. Failed before the fix
    (the rolling 24h window kept them visible).
    """
    with app.app_context():
        g = social_graph
        yesterday_evening = _start_of_today_utc() - timedelta(minutes=1)
        db.session.add(ListeningEvent(
            user_id=g["friend_a"].id, song_id=g["song"].id, listened_at=yesterday_evening
        ))
        db.session.commit()

        feed = get_friends_listening_now(g["me"].id)
        assert [f["friend"]["username"] for f in feed] == []


def test_today_listen_is_included(app, social_graph):
    """The other side of the boundary: a listen just after midnight shows up."""
    with app.app_context():
        g = social_graph
        just_after_midnight = _start_of_today_utc() + timedelta(minutes=1)
        db.session.add(ListeningEvent(
            user_id=g["friend_a"].id, song_id=g["song"].id, listened_at=just_after_midnight
        ))
        db.session.commit()

        feed = get_friends_listening_now(g["me"].id)
        assert [f["friend"]["username"] for f in feed] == ["darius"]


def test_mixed_friends_only_today_shown(app, social_graph):
    """One friend listened today, one yesterday — only today's friend appears."""
    with app.app_context():
        g = social_graph
        db.session.add(ListeningEvent(
            user_id=g["friend_a"].id, song_id=g["song"].id,
            listened_at=_start_of_today_utc() - timedelta(hours=1),
        ))
        db.session.add(ListeningEvent(
            user_id=g["friend_b"].id, song_id=g["song"].id,
            listened_at=_start_of_today_utc() + timedelta(minutes=5),
        ))
        db.session.commit()

        feed = get_friends_listening_now(g["me"].id)
        assert [f["friend"]["username"] for f in feed] == ["simone"]


def test_activity_feed_still_includes_old_events(app, social_graph):
    """
    Side-effect guard: get_activity_feed is documented as NOT
    recency-filtered, so yesterday's events must still appear there.
    """
    with app.app_context():
        g = social_graph
        db.session.add(ListeningEvent(
            user_id=g["friend_a"].id, song_id=g["song"].id,
            listened_at=datetime.now(timezone.utc) - timedelta(days=3),
        ))
        db.session.commit()

        feed = get_activity_feed(g["me"].id)
        assert [f["friend"]["username"] for f in feed] == ["darius"]

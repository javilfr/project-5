# Project 5 Submission — Mixtape Bug Hunt

## AI Usage

(writing this section at the end, after milestone 4 — see below)

---

## Codebase Map

Wrote this before opening any of the issues, after reading through the files.

**Big picture:** it's a small Flask app built with the app factory pattern. `create_app()` in `app.py` builds the app, points SQLAlchemy at `sqlite:///mixtape.db`, registers 4 blueprints, and calls `db.create_all()`. There's no frontend, it's all JSON endpoints.

**Main files and what they actually do:**

- `app.py` — Flask app factory + the shared `db` (SQLAlchemy) object that everything else imports. Blueprints get mounted under `/songs`, `/playlists`, `/users`, `/feed`.
- `models.py` — 7 SQLAlchemy models: `User`, `Tag`, `Song`, `ListeningEvent`, `Rating`, `Playlist`, `Notification`, plus 3 plain association tables (`friendships`, `song_tags`, `playlist_entries`). The important one is `playlist_entries`: it's not just a join table, it carries a `position` column (NOT NULL) plus `added_by`/`added_at`, so playlist order is an explicit position, not insertion order. Friendships are stored twice (one row per direction) so `user.friends` works symmetrically. Ratings have a unique constraint on `(user_id, song_id)` — you can't rate the same song twice, re-rating updates the row.
- `routes/songs.py` — search (`GET /songs/search?q=`), song detail, rate (`POST /songs/<id>/rate`), listen (`POST /songs/<id>/listen`).
- `routes/playlists.py` — create playlist, playlist detail, get songs (`GET /playlists/<id>/songs`), add song (`POST /playlists/<id>/songs`).
- `routes/users.py` — user profile, streak (`GET /users/<id>/streak`), notifications list, mark-notification-read.
- `routes/feed.py` — `GET /feed/<id>/listening-now` and `GET /feed/<id>/activity`.
- `services/streak_service.py` — `record_listening_event()` creates a `ListeningEvent` and calls `update_listening_streak()`, which compares calendar dates (`.date()`) between now and `user.last_listened_at` to decide: same day = no change, 1 day = increment, more = reset to 1.
- `services/feed_service.py` — `get_friends_listening_now()` filters friends' `ListeningEvent`s by a recency cutoff, newest first, then keeps only the most recent event per friend. `get_activity_feed()` is the same idea but no recency filter, just a limit.
- `services/search_service.py` — `search_songs()` does an ilike query on title/artist.
- `services/notification_service.py` — this file is doing double duty: it has `create_notification()`/`get_notifications()`/`mark_as_read()`, but it ALSO contains `add_to_playlist()` and `rate_song()` (the domain actions that are supposed to trigger notifications live here, not in a playlist/rating service).
- `services/playlist_service.py` — playlist creation and `get_playlist_songs()` which joins `playlist_entries` and orders by `position`.
- `seed_data.py` — 5 users, 13 songs (deliberately 0-tag, 1-tag, and 3-tag songs), 3 playlists with positions 1..7, listening events at various ages, one pre-made `song_added_to_playlist` notification.
- `tests/` — pytest suites for streaks, search, playlists (in-memory sqlite, one fixture app per test).

**Data flow I traced — a user rates a song:**
`POST /songs/<song_id>/rate` in `routes/songs.py` parses `user_id` + `score` out of the JSON body → calls `notification_service.rate_song(user_id, song_id, score)` → that validates score is 1–5, loads the Song and the rater User, checks if a `Rating` row already exists for (user, song) → updates it or inserts a new one → commits → returns the Rating, which the route serializes with `to_dict()` and returns as 201. Notice what's *supposed* to be there (based on the sibling function `add_to_playlist()` right above it): a `create_notification(...)` call to the song's sharer. `add_to_playlist()` ends with one, `rate_song()` just ends. That's Issue #4 basically visible from orientation.

**Second flow — listening updates a streak:**
`POST /songs/<id>/listen` → `streak_service.record_listening_event()` → inserts a `ListeningEvent` with `listened_at=now` → `update_listening_streak(user, now)` compares `now.date()` to `user.last_listened_at.date()` and bumps/resets `listening_streak` → one commit at the end. The same `ListeningEvent` rows are what `feed_service` reads later, so listen events power both streaks and the feed.

**Patterns I noticed:**
- Every route is a thin wrapper: parse input, call exactly one service function, jsonify, map `ValueError` to 400/404. All real logic is in `services/`.
- Services commit their own transactions (no unit-of-work at the route level).
- Models all have a `to_dict()` and services return plain dicts, so routes never touch model internals.
- Timestamps are stored in UTC via `datetime.now(timezone.utc)` defaults, but SQLite gives them back naive, so code that compares dates has to re-attach tzinfo (streak service does this explicitly).

---

## Root Cause Analysis

(one entry per fixed issue, added as each fix was made)

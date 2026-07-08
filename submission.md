# Project 5 Submission — Mixtape Bug Hunt

## AI Usage

Being upfront: I leaned on an AI coding assistant (Claude) heavily for this project, at every stage, not just for code generation.

**What I asked it to do:**
- Read the codebase and trace call chains for me (route → service → model) during orientation, e.g. "trace what happens when a user rates a song" — that trace is where the missing `create_notification` call in `rate_song()` first became visible, before I'd even opened Issue #4.
- Explain Python/SQLAlchemy behavior I wasn't sure about: what `weekday()` returns for Sunday (6, not 0 or 7), and why a JOIN makes the same entity come back multiple times (row fan-out).
- Write the little reproduction/verification scripts (calling `update_listening_streak()` with hand-picked Saturday/Sunday datetimes, inserting a listening event at 23:00 yesterday, probing the search query's raw row count) and the regression tests.
- Draft the fixes and the RCA entries in this doc.

**What it helped me understand:** the join fan-out mechanics behind Issue #3, why Issue #2 is a "sliding window vs calendar day" distinction rather than a wrong threshold number, and that notifications in this app are an explicit per-action convention (nothing automatic), which is the real root cause framing for Issue #4.

**Where I had to verify or where it wasn't enough:** Everything got verified by actually running code — repro scripts before touching anything, boundary checks on both sides after each fix, and the full pytest suite (21 passing). Two places verification genuinely mattered: (1) Issue #3 did *not* reproduce at the HTTP level the way the report describes on my installed SQLAlchemy version — the legacy Query API deduplicates entities — so the "3 duplicate results" claim had to be chased down to the raw row level (`query.count()` == 3) instead of taken at face value; an unverified explanation would have been wrong about what a user actually sees on this setup. (2) The POST add-song endpoint turned out to be broken (500) in a way none of the five issue reports mention, which we only caught because the repro steps were actually executed instead of assumed. The new regression tests were also run against the pre-fix code to prove they fail there, not just pass on the fixed code.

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

### Issue #1 — My listening streak keeps resetting

**How I reproduced it:** kenji's report said it only happens on Sundays, so I didn't bother with HTTP requests where I can't control the clock — I called `update_listening_streak()` directly in a script with hand-picked datetimes. Set a user up with `listening_streak=12` and `last_listened_at` on a Saturday (2026-07-04), then called the function with a Sunday morning "now" (2026-07-05 09:00 UTC). Streak went 12 → 1 instead of 13. Calling it again with Monday bumped it to 2, which matches kenji saying "listening again on Monday bumped it to 2." Also `pytest tests/test_streaks.py::test_streak_increments_on_sunday` fails on the starter code with `assert 1 == 2`.

**How I found the root cause:** README's issue table pointed at `streak_service.py`. Followed the chain from `POST /songs/<id>/listen` in `routes/songs.py` → `record_listening_event()` → `update_listening_streak()`. That function is ~20 lines and the branch structure is: `days_since_last == 0` → no-op, `days_since_last == 1` → increment, else → reset. The moment of confidence was seeing the increment branch had an extra condition tacked on: `days_since_last == 1 and today.weekday() != 6`. Python's `weekday()` returns 6 for Sunday — a Sunday-only symptom coming out of a `weekday() != 6` check is not a coincidence.

**The root cause:** In `update_listening_streak()` (services/streak_service.py, line 73), the consecutive-day branch was `elif days_since_last == 1 and today.weekday() != 6:`. `datetime.date.weekday()` returns 0 for Monday through 6 for Sunday. So when a user listened exactly one day after their last listen *and* today was a Sunday, the second half of the condition was False, the elif didn't match, and control fell into the `else` branch — which is the "you skipped a day" reset that sets the streak to 1. Consecutive-day listens on any other weekday hit the increment normally, which is why the bug only ever fired on Sundays. There's no legitimate reason for a weekday check here at all; streaks are about consecutive calendar days, not what day of the week it is.

**My fix and side-effect check:** Removed the `and today.weekday() != 6` so the branch is just `elif days_since_last == 1:`. That's the whole fix — the rest of the function is correct. Side-effect check: re-ran my script for both sides of the boundary — Saturday→Sunday now gives 13, a second listen the same Sunday stays 13 (same-day no-double-count still works), Sunday→Monday gives 14, and Friday→Sunday (skipped Saturday) still resets to 1. All 5 tests in `tests/test_streaks.py` pass, including the reset-after-skipped-day one, so I didn't break the reset logic.

### Issue #2 — Friends Listening Now shows people from yesterday

**How I reproduced it:** nova's report: darius listened at 11pm, showed up in her feed at 9am the next day. In the seed data kenji and aaliya are friends and aaliya has no recent listening events, so I scripted it: inserted a `ListeningEvent` for aaliya timestamped 23:00 *yesterday* (UTC), then called `get_friends_listening_now(kenji.id)`. aaliya came back in the feed with the yesterday timestamp — "listening now" this morning off a listen from last night. Exactly the report.

**How I found the root cause:** `GET /feed/<id>/listening-now` in `routes/feed.py` → `feed_service.get_friends_listening_now()`. The function computes `cutoff = datetime.now(timezone.utc) - RECENT_THRESHOLD` and `RECENT_THRESHOLD` is declared at the top of the file as `timedelta(hours=24)`. That was the moment — the filter isn't "today", it's "the last 24 hours", a rolling window. Those are different things and the difference is exactly the symptom nova described: an 11pm listen stays inside a rolling 24h window until 11pm the next day, so it hangs around all morning.

**The root cause:** The recency cutoff in `get_friends_listening_now()` (services/feed_service.py) was a *sliding* 24-hour window (`now - timedelta(hours=24)`) instead of a *calendar-day* boundary. Any event from yesterday evening is less than 24 hours old for most of the following day, so it passed the `listened_at >= cutoff` filter and the friend appeared as "listening now" until the clock rolled past the same time next day — which is literally what nova observed ("stuff from yesterday evening keeps hanging around in the feed until the same time the next day"). Expected behavior per the issue is that only friends who listened *today* appear.

**My fix and side-effect check:** Replaced the sliding cutoff with midnight of the current UTC day: `cutoff = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)`, and deleted the now-unused `RECENT_THRESHOLD` constant (nothing else referenced it — I grepped). Boundary check on both sides: an event at 23:59 yesterday is excluded, an event at 00:01 today is included. Re-ran my aaliya repro — she no longer appears. Side-effect check: `get_activity_feed()` in the same file is documented as deliberately *not* recency-filtered, and it doesn't use the cutoff, so it's untouched; the per-friend dedup ("most recent song per friend") logic is downstream of the filter and unchanged. Full test suite still has only the 2 known playlist failures (Issue #5, not fixed yet at this commit).

### Issue #3 — The same song keeps showing up twice in search

**How I reproduced it:** This one was the trickiest to reproduce because the duplication is conditional. The hint said to think about what triggers the second code path — it's not a code path, it turns out to be the *data*: how many tags a song has. I probed the actual query in a script: for `q=Anthem`, the SELECT that `search_songs()` builds returns **3 raw rows** (`query.count()` == 3 and `session.execute(query.statement)` gives 3 rows) for the one matching song, Crown Heights Anthem — which has exactly 3 tags. Songs with 1 tag produce 1 row, 0 tags still 1 row (outer join). One caveat I have to be honest about: on the exact SQLAlchemy version I got installed (2.0.51), the legacy `Query.all()` API silently de-duplicates identical ORM entities, so the HTTP endpoint on my machine hands back 1 result even on the buggy code. The duplication is still real at the row level (count/pagination/anything consuming rows sees 3), and on setups without that legacy dedup behavior it surfaces exactly as simone reported — same song two or three times depending on tag count.

**How I found the root cause:** `GET /songs/search` → `search_service.search_songs()`. The query stood out immediately: it does `.outerjoin(song_tags, Song.id == song_tags.c.song_id)` but then filters *only* on `Song.title` / `Song.artist`. The join contributes nothing to the WHERE clause. The confidence moment was checking the seed data comments — the multi-tag songs are literally annotated "these are the ones that expose Issue #3", and 3 tags == 3 occurrences in simone's report ("showed up three times"). Row count matching tag count nails it as join fan-out.

**The root cause:** A JOIN multiplies rows: joining `song` to `song_tags` yields one output row per matching `(song, tag)` pair. Since the query selects Song entities but joins the tag association table without using it in any filter, a song with N tag rows comes back N times (and 0-tag songs once, because it's an OUTER join). That's classic join fan-out. The join is also completely unnecessary for loading tags — `Song.tags` is a relationship with `lazy="subquery"`, so `to_dict()` gets tags on its own regardless. Songs with one or zero tags appeared once, which is why "other songs only show up once" — the duplicate count exactly tracks the tag count.

**My fix and side-effect check:** Deleted the `.outerjoin(song_tags, ...)` line (and the now-unused `Tag`/`song_tags` imports). The filter only touches Song columns so the result set is identical minus the fan-out; `distinct()` would also have worked but removing a no-op join is better than papering over it. Side-effect check: search for "Anthem" returns exactly 1 result *with all 3 tags still present* (tag loading never depended on that join), a 2-song artist query returns both songs once each, and all 5 tests in `tests/test_search.py` pass (no-tag, one-tag, multi-tag, no-match cases).

### Issue #4 — Notified on playlist add but not on rating

**How I reproduced it:** Followed aaliya's steps over HTTP against the seeded DB. `POST /songs/<song_id>/rate` with darius rating one of nova's songs → 201, the rating JSON comes back fine (so the rating itself saves, matching "it shows on the song"). Then `GET /users/<nova_id>/notifications` → only the pre-seeded `song_added_to_playlist` notification. No `song_rated` anything, no error, just silence. Rating saved, notification never created.

**How I found the root cause:** The hint said the root cause is architectural — compare the working notification's pattern line-by-line to the missing one. Both actions live in `services/notification_service.py`, conveniently right next to each other. `add_to_playlist()` ends with:
```python
if song.shared_by != added_by_user_id:
    create_notification(user_id=song.shared_by, notification_type="song_added_to_playlist", body=...)
```
`rate_song()` does the score validation, loads the song and the rater, inserts-or-updates the `Rating`, commits... and returns. The confidence moment was just putting the two functions side by side: the notification block that ends `add_to_playlist()` has no counterpart in `rate_song()`. Nothing anywhere else creates `song_rated` notifications either (grepped for `song_rated` and `create_notification` — the only callers are `add_to_playlist` and the seed script).

**The root cause:** The notification step was simply never implemented for ratings. In this codebase notifications don't happen automatically (no ORM events, no hooks) — each domain action is responsible for explicitly calling `create_notification()` after it commits, and that's a convention you only see by reading a working example. `add_to_playlist()` follows the convention; `rate_song()` was written without the final notify step, so ratings persisted but produced no notification for the song's sharer. That's why it fails for *everyone*, every time — it's not a conditional bug, the code path just doesn't exist.

**My fix and side-effect check:** Added the same guarded block to the end of `rate_song()`, mirroring the playlist one: if `song.shared_by != user_id`, `create_notification(user_id=song.shared_by, notification_type="song_rated", body=f"{rater.username} rated your song '{song.title}' {score} stars.")`. The guard means rating your own song doesn't self-notify (same rule as playlist adds). Side-effect check: verified via script that (a) a friend's rating now produces exactly one `song_rated` notification with the right body, (b) rating your own song produces zero, (c) re-rating still updates the existing Rating row (unique constraint respected) — and over HTTP, aaliya's exact steps now yield the notification in `GET /users/<id>/notifications`. Also wrote a regression test for this (see `tests/test_notifications.py`).

### Issue #5 — The last song in a playlist never shows up

**How I reproduced it:** `GET /playlists/<friday_energy_id>/songs` on the seeded DB: the playlist has 7 entries (positions 1–7 in `playlist_entries`), the endpoint returns `count: 6` and the list stops at position 6 ("Crown Heights Anthem") — position 7 ("Harlem Renaissance"), the highest position, i.e. the most recently added, is missing. Exactly darius's "says 7, shows 6, missing one is the newest." The starter's own tests also catch it: `test_playlist_returns_all_songs` fails with 4 instead of 5, and `test_playlist_returns_songs_in_order` fails missing "Track 5". I couldn't fully replay his step 2 (add another song via POST and watch the hidden one get "freed") because that endpoint 500s on the starter — that turned out to be a *separate* bug, see the bonus entry below.

**How I found the root cause:** `GET /playlists/<id>/songs` in `routes/playlists.py` → `playlist_service.get_playlist_songs()`. The query itself is fine — join `playlist_entries`, filter by playlist, `order_by(asc(position))`. The bug is on the very last line: `return [song.to_dict() for song in songs[:-1]]`. The `[:-1]` slice is Python for "everything except the last element". Confidence moment: `[:-1]` on a list ordered ascending by position drops exactly the highest-position element = the most recently added song, which is precisely the reported symptom, including the weird "freeing" behavior.

**The root cause:** The function's return line slices off the final element of the correctly-ordered result list with `songs[:-1]`. Because songs are ordered ascending by `position` and new songs get the next position, the discarded element is always the newest addition — for *every* playlist, deterministically. That also explains darius's spooky observation that adding a song "frees" the previously missing one: the new song takes over the highest position, so the slice now discards *it* instead, and the previously-last song slides back into the visible range. (Even the docstring says "This function returns all songs in the playlist" — the slice contradicts the function's own contract.)

**My fix and side-effect check:** Changed the return to iterate over `songs` with no slice. Side-effect check: all 3 tests in `tests/test_playlists.py` pass now — full list (5/5), correct position order, and the empty-playlist case still returns `[]` cleanly (worth checking because `[:-1]` on an empty list was silently fine, and I wanted to be sure removing it didn't change that). Over HTTP, Friday Energy returns `count: 7` with Harlem Renaissance last. Boundary check both sides: playlist with N songs shows N, empty playlist shows 0.

### Bonus — POST /playlists/&lt;id&gt;/songs crashed with a 500 (found while reproducing #5)

Not one of the five tracked issues, but I hit it trying to replay darius's step 2 and it blocks the documented repro steps of both #4 and #5, so I fixed it as its own commit rather than leave the add-song endpoint broken.

**How I reproduced it:** `POST /playlists/<id>/songs` with a valid song_id/added_by → HTTP 500. Traceback in the Flask log: `sqlite3.IntegrityError: NOT NULL constraint failed: playlist_entries.position`.

**How I found the root cause:** The traceback points at the INSERT into `playlist_entries` issued from `add_to_playlist()`'s `db.session.commit()`. The function adds the song with `playlist.songs.append(song)` — that goes through the plain `secondary=playlist_entries` relationship, and SQLAlchemy generates `INSERT INTO playlist_entries (playlist_id, song_id, added_at) VALUES (...)` — no `position`, no `added_by`. Both columns are `nullable=False` and have no default, so the insert dies. The seed script avoids this by inserting into `playlist_entries` directly with explicit values, which is why seeded playlists exist but new adds crash.

**The root cause:** `playlist_entries` isn't a plain join table — it carries required `position` and `added_by` columns — but `add_to_playlist()` treated it like one via the ORM relationship append, which has no way to populate those extra columns. Every runtime song-add hits the NOT NULL constraint on `position`.

**My fix and side-effect check:** Replaced the relationship append with an explicit `playlist_entries.insert()` that sets `position = max(position in this playlist) + 1` (via `coalesce(max(...), 0) + 1`, so the first song in an empty playlist gets position 1) and `added_by = added_by_user_id`. The `if song not in playlist.songs` duplicate guard stays. Side-effect check over HTTP: add → 201, playlist count goes 7 → 8, the new song appears at the end (positions stay contiguous so Issue #5's ordering is unaffected), the sharer's `song_added_to_playlist` notification fires (Issue #4's "working" path now actually works end to end), and re-adding the same song is a no-op that doesn't duplicate or renumber. Full pytest suite passes.

---

## Regression Tests

Issues #1, #3 and #5 already had tests in the starter that catch them (`test_streak_increments_on_sunday`, `test_search_no_duplicates_multi_tag_song`, `test_playlist_returns_all_songs`), so I wrote regression tests for the two issues that had **no** coverage:

- **`tests/test_feed.py`** (Issue #2) — the key one is `test_yesterday_evening_listen_is_excluded`: a friend's listening event at 23:59 yesterday must not appear in listening-now, plus the other side of the boundary (00:01 today does appear), a mixed today/yesterday case, and a guard that `get_activity_feed` still returns old events (it's deliberately unfiltered).
- **`tests/test_notifications.py`** (Issue #4) — `test_rating_notifies_the_sharer` is the test that would have caught the bug before it shipped: friend rates a shared song → sharer has exactly one `song_rated` notification naming the rater and the song. Plus: rating your own song doesn't self-notify, re-rating updates the same Rating row, and the playlist-add notification path (which also exercises the bonus position fix) works.

I checked these tests actually catch the bugs by temporarily restoring the pre-fix service files and re-running: `test_yesterday_evening_listen_is_excluded`, `test_mixed_friends_only_today_shown`, `test_rating_notifies_the_sharer`, and `test_playlist_add_notifies_the_sharer` all fail on the buggy code and pass on the fixed code.

Full suite after all fixes: **21 passed** (`pytest tests/`).

"""Overview numbers for today and the last 7 days, with fixed times.

`now` is 2026-12-16 10:00 UTC, 15:30 in Kolkata. Today there began at 2026-12-15 18:30 UTC; the
last 7 days at 2026-12-09 18:30 UTC.
"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import event
from test_views import make_draft, make_lead, make_message

from wingman_leads.core.stats import overview_numbers, period_starts

ZONE = ZoneInfo("Asia/Kolkata")
TODAY = datetime(2026, 12, 15, 18, 30, tzinfo=UTC)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def lead(session, name, created_at):
    row = make_lead(session, name, None)
    row.created_at = created_at
    return row


def numbers(session, now):
    session.commit()
    return overview_numbers(session, now=now, zone=ZONE)


def test_periods_follow_the_time_zone(now):
    starts = period_starts(now, ZONE)
    assert starts["today"] == TODAY
    assert starts["week"] == at(9, 18, 30)


def test_nothing_yet(session, now):
    n = numbers(session, now)
    for period in ("today", "week"):
        assert (n[period].new_leads, n[period].messages_in, n[period].messages_out) == (0, 0, 0)
        assert n[period].median_first_reply is None
        assert set(n[period].replies.values()) == {0}
        assert n[period].windows_missed == 0


def test_new_leads(session, now):
    lead(session, "today", at(16, 9))
    lead(session, "just-after-midnight", at(15, 18, 31))  # 00:01 today in Kolkata
    lead(session, "late-yesterday", at(15, 18, 0))  # 23:30 yesterday in Kolkata
    lead(session, "this-week", at(10, 9))
    lead(session, "too-old", at(9, 18, 0))

    n = numbers(session, now)

    assert (n["today"].new_leads, n["week"].new_leads) == (2, 4)


def test_messages_in_and_out(session, now):
    a = lead(session, "a", at(1, 0))
    make_message(session, a, "in", "Hi", at(16, 9), "lead")
    make_message(session, a, "in", "Price?", at(16, 9, 1), "lead")
    make_message(session, a, "out", "₹1500", at(16, 9, 5), "owner")
    make_message(session, a, "in", "Earlier", at(12, 9), "lead")
    make_message(session, a, "out", "Old", at(1, 9), "owner")

    n = numbers(session, now)

    assert (n["today"].messages_in, n["today"].messages_out) == (2, 1)
    assert (n["week"].messages_in, n["week"].messages_out) == (3, 1)


def test_median_time_to_first_reply_from_the_turns_first_message(session, now):
    def turn(name, wrote, replied, *more_in):
        row = lead(session, name, at(1, 0))
        make_message(session, row, "in", "?", wrote, "lead")
        for extra in more_in:
            make_message(session, row, "in", "?", extra, "lead")
        make_message(session, row, "out", "!", replied, "assistant")
        # A second reply in the same turn doesn't count again.
        make_message(session, row, "out", "!", replied + timedelta(minutes=1), "owner")

    turn("a", at(16, 9), at(16, 9, 10), at(16, 9, 2))  # 10 min, counted from the first message
    turn("b", at(16, 9, 30), at(16, 9, 31))  # 1 min
    turn("c", at(16, 9), at(16, 9, 40))  # 40 min
    turn("d", at(13, 9), at(13, 11))  # 2 h, earlier this week

    n = numbers(session, now)

    assert n["today"].median_first_reply == timedelta(minutes=10)
    assert n["week"].median_first_reply == timedelta(minutes=25)


def test_a_reply_across_midnight_counts_on_the_day_it_was_sent(session, now):
    row = lead(session, "a", at(1, 0))
    make_message(session, row, "in", "?", at(15, 18, 20), "lead")  # 23:50 yesterday
    make_message(session, row, "out", "!", at(15, 18, 40), "owner")  # 00:10 today

    n = numbers(session, now)

    assert n["today"].median_first_reply == timedelta(minutes=20)
    assert n["today"].messages_in == 0 and n["today"].messages_out == 1


def test_no_reply_in_a_period_shows_none(session, now):
    row = lead(session, "a", at(1, 0))
    make_message(session, row, "in", "?", at(12, 9), "lead")
    make_message(session, row, "out", "!", at(12, 9, 5), "owner")
    make_message(session, row, "in", "?", at(16, 9), "lead")  # not answered yet

    n = numbers(session, now)

    assert n["today"].median_first_reply is None
    assert n["week"].median_first_reply == timedelta(minutes=5)


def test_replies_by_how_they_went_out(session, now):
    row = lead(session, "a", at(1, 0))
    for status, sender, when in (
        ("sent", "owner", at(16, 9)),
        ("sent", "owner", at(12, 9)),
        ("sent_edited", "owner", at(16, 9)),
        ("auto_sent", "assistant", at(16, 9)),
        ("auto_sent", "assistant", at(11, 9)),
    ):
        draft = make_draft(session, row, when, status=status)
        make_message(session, row, "out", "!", when, sender).draft_id = draft.id
    make_message(session, row, "out", "My own words", at(16, 9), "owner")
    make_message(session, row, "out", "From another system", at(16, 9), "api")

    n = numbers(session, now)

    assert n["today"].replies == {"as_drafted": 1, "edited": 1, "by_owner": 1, "automatic": 1}
    assert n["week"].replies == {"as_drafted": 2, "edited": 1, "by_owner": 1, "automatic": 2}


def test_windows_that_closed_with_no_reply(session, now):
    def wrote(name, when, *, replied=False):
        row = lead(session, name, at(1, 0))
        row.last_inbound_at = when
        make_message(session, row, "in", "?", when, "lead")
        if replied:
            make_message(session, row, "out", "!", when + timedelta(hours=1), "owner")

    wrote("closed-today", now - timedelta(hours=30))
    wrote("closed-this-week", now - timedelta(days=3))
    wrote("closed-long-ago", now - timedelta(days=9))
    wrote("answered", now - timedelta(hours=30), replied=True)
    wrote("still-open", now - timedelta(hours=10))

    n = numbers(session, now)

    assert (n["today"].windows_missed, n["week"].windows_missed) == (1, 2)


def test_a_handful_of_queries(session, now):
    for i in range(20):
        row = lead(session, f"lead-{i}", at(16, 9))
        make_message(session, row, "in", "?", at(16, 9), "lead")
        make_message(session, row, "out", "!", at(16, 9, 3), "owner")
    session.commit()

    statements = []
    engine = session.get_bind()

    def count(*args):
        statements.append(args[2])

    event.listen(engine, "before_cursor_execute", count)
    try:
        n = overview_numbers(session, now=now, zone=ZONE)
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert n["today"].median_first_reply == timedelta(minutes=3)
    assert len(statements) <= 5

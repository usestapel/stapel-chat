"""What the conversation list computes, and for how many rows.

The list is cut to a page by one query; the unread count and the last line are
read by a second one, over that page's ids. Neither cost may follow the number
of conversations the reader has, or the number of messages in the table.
"""
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from stapel_chat import services

pytestmark = pytest.mark.django_db

URL = "/chat/api/v1/conversations"


def _fill(user, count):
    for i in range(count):
        conv = services.create_group(owner=user, participant_ids=[])
        services.post_message(conversation=conv, sender=user, body=f"line {i}")
    empty = services.create_group(owner=user, participant_ids=[])
    services.post_system_message(empty.id, "host.opened")


def _sql(client, params):
    with CaptureQueriesContext(connection) as ctx:
        response = client.get(URL, params)
    assert response.status_code == 200
    return response.json(), [q["sql"] for q in ctx.captured_queries]


def _ordering_queries(queries):
    return [
        q for q in queries
        if q.startswith('SELECT DISTINCT "chat_conversation"."id", "chat_conversation"."kind"')
        and "ORDER BY" in q
    ]


@pytest.mark.parametrize("params", [{}, {"left": "true"}])
def test_rows_are_drawn_for_the_page_only(auth_client, user, params):
    _fill(user, 6)
    if params:
        for conv in services.inbox_of(services.Conversation.objects.all(), viewer=user):
            services.leave_conversation(conversation=conv, user=user)

    body, queries = _sql(auth_client, {**params, "limit": 2})

    assert len(body["items"]) == 2
    assert all(row["last_message"] is not None for row in body["items"])
    (ordering,) = _ordering_queries(queries)
    assert "last_message_" not in ordering
    assert "viewer_unread" not in ordering
    (rows,) = [q for q in queries if "last_message_body" in q]
    ids = [row["id"].replace("-", "") for row in body["items"]]
    flat = rows.replace("-", "")
    where = flat[flat.rindex('"chat_conversation"."id" IN ('):]
    assert "ORDER BY" not in where
    assert where.count(",") == len(ids) - 1
    assert all(i in where for i in ids)


def test_the_empty_direct_rule_is_asked_per_conversation(auth_client, user):
    """An ``EXISTS`` under an ``OR`` may be answered by PostgreSQL from a hash
    of the whole message table; a scalar subquery is asked row by row."""
    _fill(user, 2)

    _, queries = _sql(auth_client, {})

    (ordering,) = _ordering_queries(queries)
    where = ordering[ordering.index(" WHERE "):]
    assert '"chat_message"' in where
    assert "EXISTS(SELECT" not in where.replace("EXISTS (", "EXISTS(")

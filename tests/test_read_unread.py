"""Read markers + unread counting."""
import pytest

from stapel_chat import services
from stapel_chat.models import ConversationParticipant


@pytest.mark.django_db
class TestReadUnread:
    def _pair(self, user, other_user):
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        return conv

    def _participant(self, conv, u):
        return ConversationParticipant.objects.get(conversation=conv, user=u)

    def test_unread_counts_only_others_messages(self, user, other_user):
        conv = self._pair(user, other_user)
        services.post_message(conversation=conv, sender=other_user, body="1")
        services.post_message(conversation=conv, sender=other_user, body="2")
        services.post_message(conversation=conv, sender=user, body="mine")
        # `user`'s unread = 2 (own message doesn't count).
        assert services.unread_count(
            conversation=conv, participant=self._participant(conv, user)
        ) == 2

    def test_system_messages_do_not_raise_unread(self, user, other_user):
        conv = self._pair(user, other_user)
        from stapel_chat.models import MessageKind

        services.post_message(
            conversation=conv, sender=None, kind=MessageKind.SYSTEM, body="sys"
        )
        assert services.unread_count(
            conversation=conv, participant=self._participant(conv, user)
        ) == 0

    def test_mark_read_advances_and_never_regresses(self, auth_client, user, other_user):
        conv = self._pair(user, other_user)
        for _ in range(3):
            services.post_message(conversation=conv, sender=other_user, body="x")
        # Mark read up to seq 2.
        r = auth_client.post(
            f"/chat/api/v1/conversations/{conv.id}/read", {"upto_seq": 2}, format="json"
        )
        assert r.status_code == 200 and r.json()["updated"] is True
        assert services.unread_count(
            conversation=conv, participant=self._participant(conv, user)
        ) == 1
        # A lower mark is a no-op (never regresses).
        r = auth_client.post(
            f"/chat/api/v1/conversations/{conv.id}/read", {"upto_seq": 1}, format="json"
        )
        assert r.json()["updated"] is False
        p = self._participant(conv, user)
        assert p.last_read_seq == 2

    def test_mark_read_requires_participation(self, api_client, user, other_user):
        conv = services.create_group(owner=other_user)
        api_client.force_authenticate(user=user)
        r = api_client.post(
            f"/chat/api/v1/conversations/{conv.id}/read", {"upto_seq": 1}, format="json"
        )
        assert r.status_code == 403

    @pytest.mark.parametrize("upto", [2**31 - 1, 2**80])
    def test_a_marker_never_passes_the_end_of_the_thread(
        self, auth_client, user, other_user, monkeypatch, upto
    ):
        out = []
        for name in ("read", "delivered"):
            monkeypatch.setattr(
                f"stapel_chat.realtime.broadcast_{name}",
                lambda conv, user_id, seq: out.append(seq),
            )
        conv = self._pair(user, other_user)
        services.post_message(conversation=conv, sender=other_user, body="1")
        # `conv` predates the message: the end is read from the row, not from it.
        services.mark_read(conversation=conv, user=user, upto_seq=upto)
        services.mark_delivered(conversation=conv, user=user, upto_seq=upto)
        p = self._participant(conv, user)
        assert (p.last_read_seq, p.last_delivered_seq) == (1, 1)
        assert out == [1, 1]
        services.post_message(conversation=conv, sender=other_user, body="2")
        assert services.unread_count(conversation=conv, participant=p) == 1

    def test_an_overshoot_in_an_empty_thread_moves_nothing(self, user, other_user):
        conv = self._pair(user, other_user)
        assert services.mark_read(conversation=conv, user=user, upto_seq=9) is False
        assert self._participant(conv, user).last_read_seq == 0

    @pytest.mark.parametrize("raw", [float("inf"), float("nan"), "soon"])
    def test_a_socket_marker_that_is_no_number_is_a_bad_field(
        self, user, other_user, raw
    ):
        from stapel_chat.consumers import _do_marker

        conv = self._pair(user, other_user)
        refusal = _do_marker(conv.pk, user.pk, {"upto_seq": raw}, read=True)
        assert refusal["code"] == "bad_envelope"

    def test_the_next_mark_repairs_a_stored_marker_past_the_end(
        self, auth_client, user, other_user, monkeypatch
    ):
        out = []
        monkeypatch.setattr(
            "stapel_chat.realtime.broadcast_read",
            lambda conv, user_id, seq: out.append(seq),
        )
        conv = self._pair(user, other_user)
        for n in range(3):
            services.post_message(conversation=conv, sender=other_user, body=str(n))
        ConversationParticipant.objects.filter(conversation=conv, user=user).update(
            last_read_seq=2**31 - 1
        )
        shown = auth_client.get(f"/chat/api/v1/conversations/{conv.pk}").json()
        assert {p["last_read_seq"] for p in shown["participants"]} == {0, 3}

        assert services.mark_read(conversation=conv, user=user, upto_seq=2)
        p = self._participant(conv, user)
        assert p.last_read_seq == 2
        assert services.unread_count(conversation=conv, participant=p) == 1
        assert out == []  # nothing moved forward

from datetime import UTC, datetime
from types import SimpleNamespace

from app.worker import deliver_reminders


def reminder(user_id: int, text: str = "test"):
    return SimpleNamespace(
        user_id=user_id,
        text=text,
        due_at=datetime(2026, 12, 7, 10, 0, tzinfo=UTC),
        repeat_days=None,
        sent_at=None,
    )


class FakeBot:
    def __init__(self, fail_on: int | None = None):
        self.fail_on = fail_on
        self.sent: list[int] = []

    async def send_message(self, user_id: int, text: str) -> None:
        if user_id == self.fail_on:
            raise RuntimeError("telegram failed")
        self.sent.append(user_id)


async def test_deliver_reminders_isolates_failures():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    rows = [reminder(1), reminder(2), reminder(3)]
    bot = FakeBot(fail_on=2)
    commits = 0

    async def commit() -> None:
        nonlocal commits
        commits += 1

    await deliver_reminders(bot, rows, now, commit)

    assert bot.sent == [1, 3]
    assert rows[0].sent_at == now
    assert rows[1].sent_at is None
    assert rows[2].sent_at == now
    assert commits == 2

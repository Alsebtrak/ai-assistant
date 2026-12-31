from datetime import date, timedelta

from app import health
from app.models import SkinLog


def make_log(day: date, itch=None, flaking=None, redness=None, triggers=None) -> SkinLog:
    return SkinLog(
        user_id=1,
        date=day,
        itch=itch,
        flaking=flaking,
        redness=redness,
        triggers=triggers or [],
    )


def test_skin_text_and_keyboard():
    log = make_log(date(2026, 11, 29), itch=3, triggers=["sugar"])
    text = health.skin_text(log)
    assert "Дневник кожи" in text
    assert "Зуд: 3 / 5" in text
    assert "Шелушение: — / 5" in text
    assert "Сахар" in text
    callbacks = [
        button.callback_data
        for row in health.skin_keyboard(log).inline_keyboard
        for button in row
    ]
    assert "skin:itch:3" in callbacks
    assert "skin:tr:alcohol" in callbacks
    assert "skin:done" in callbacks


def test_digest_summarises_week():
    today = date(2026, 11, 29)
    rows = [
        make_log(today - timedelta(days=offset), itch=3, flaking=4, redness=2, triggers=["sugar"])
        for offset in range(4)
    ]
    text = health.digest(rows, today)
    assert "Неделя кожи" in text
    assert "Средний балл" in text
    assert "Сахар (4)" in text
    assert "Записей: 4/7" in text


def test_digest_empty():
    assert "нет записей" in health.digest([], date(2026, 11, 29))


def test_skin_csv():
    rows = [make_log(date(2026, 11, 29), itch=2, triggers=["alcohol", "stress"])]
    data = health.skin_csv(rows)
    assert data.splitlines()[0] == "date,itch,flaking,redness,stress,triggers,notes,photo_key"
    assert "Алкоголь;Стресс" in data


def test_enforce_status():
    assert health.enforce_status("yellow", "жарка на масле") == "red"
    assert health.enforce_status("yellow", "много картофеля") == "yellow"
    assert health.enforce_status("green", "запекание") == "green"


def test_format_food():
    text = health.format_food(
        "Жареная картошка",
        {
            "stol5": {"status": "red", "reason": "жарка, паслёновые", "advice": "запечь"},
            "psoriasis": {"status": "yellow", "reason": "паслёновые", "advice": "меньше"},
        },
    )
    assert "🔴 Запрещено · Стол №5" in text
    assert "🟡 С осторожностью · Псориаз" in text
    assert "Почему: жарка, паслёновые" in text
    assert "Как поправить: меньше" in text


def test_parse_verdicts_fallback_and_enforce():
    old = health.parse_verdicts({"status": "green", "reason": "гречка", "advice": "-"})
    assert old["stol5"]["status"] == "green"
    assert old["psoriasis"]["status"] == "green"
    new = health.parse_verdicts(
        {"stol5": {"status": "yellow", "reason": "жарка"}, "psoriasis": {"status": "green"}}
    )
    assert new["stol5"]["status"] == "red"
    assert new["psoriasis"]["status"] == "green"


def test_combined_worst():
    verdict = health.combined(
        {
            "stol5": {"status": "green", "reason": "A", "advice": ""},
            "psoriasis": {"status": "red", "reason": "B", "advice": ""},
        }
    )
    assert verdict["status"] == "red"
    assert "Стол №5: A" in verdict["reason"]

from datetime import date

from app import plants
from app.models import PlantState


def states() -> dict[str, PlantState]:
    return {plant["id"]: plants._new_state(1, plant["id"]) for plant in plants.PLAN["plants"]}


def card(cards: list[dict], plant_id: str) -> dict:
    return next(item for item in cards if item["plant_id"] == plant_id)


def test_parse_water_several():
    parsed = plants.parse_reply("полил P01 P22")
    assert parsed == {"action": "water", "codes": ["P01", "P22"], "until": None}


def test_parse_other_actions():
    assert plants.parse_reply("влажно P15")["action"] == "wet"
    assert plants.parse_reply("покормил P02")["action"] == "feed"
    assert plants.parse_reply("болеет P04")["action"] == "sick"
    assert plants.parse_reply("пересадил P05")["action"] == "repot"
    snooze = plants.parse_reply("не трогай P07 до 2026-12-01")
    assert snooze["action"] == "snooze"
    assert snooze["until"] == date(2026, 12, 1)
    assert plants.parse_reply("тест") is None
    assert plants.parse_reply("полил цветы") is None


def test_interval_winter_and_reminder_limit():
    state = states()["P01"]
    state.last_watered = date(2026, 11, 20)
    assert not plants.is_due(plants.PLANTS["P01"], state, date(2026, 11, 28))
    assert plants.is_due(plants.PLANTS["P01"], state, date(2026, 11, 29))
    state.reminded_at = date(2026, 11, 29)
    assert not plants.is_due(plants.PLANTS["P01"], state, date(2026, 11, 29))
    state.reminded_at = None
    state.repeats = plants.MAX_SENDS
    assert not plants.is_due(plants.PLANTS["P01"], state, date(2026, 11, 29))


def test_lithops_only_in_allowed_months():
    lithops = plants.PLANTS["P15b"]
    assert not plants.is_due(lithops, states()["P15b"], date(2026, 11, 25))
    assert plants.is_due(lithops, states()["P15b"], date(2026, 9, 10))


def test_cactus_follows_lithops_in_shared_pot():
    cactus = plants.PLANTS["P14"]
    assert not plants.is_due(cactus, states()["P14"], date(2026, 11, 25))
    assert plants.is_due(cactus, states()["P14"], date(2026, 3, 10))


def test_feed_only_in_month_and_after_pause():
    cactus = plants.PLANTS["P14"]
    assert not plants.feed_due(cactus, states()["P14"], date(2026, 11, 25))
    assert plants.feed_due(cactus, states()["P14"], date(2026, 5, 1))
    state = states()["P14"]
    state.repotted_at = date(2026, 4, 20)
    assert not plants.feed_due(cactus, state, date(2026, 5, 1))


def test_daily_cards_and_marks():
    state = states()
    cards, summary = plants.build_day(state, date(2026, 11, 25))
    ids = [item["plant_id"] for item in cards]
    assert "P01" not in ids  # полит 20.11, зимний интервал 9 дней
    assert "P15b" not in ids  # литопс зимой не поливают
    assert "P08 · Fittonia albivenis (розовая + белая)" in card(cards, "P08")["text"]
    assert "Проверь: сухо на 0,5 см?" in card(cards, "P08")["text"]
    assert "Просушить полностью." in card(cards, "P19")["text"]
    assert "обильно, слить поддон" in card(cards, "P02")["text"]
    assert "💡 Свет яркий рассеянный или лёгкая полутень" in card(cards, "P02")["text"]
    assert state["P02"].repeats == 1
    assert state["P02"].reminded_at == date(2026, 11, 25)
    assert state["P01"].reminded_at is None
    assert "полил P01 P22" in summary


def test_monday_summary_has_inspection():
    cards, summary = plants.build_day(states(), date(2026, 11, 23))
    assert cards
    assert "Осмотреть нижнюю сторону листьев" in summary


def test_daily_cards_empty_when_nothing_due():
    state = states()
    today = date(2026, 11, 25)
    for plant in plants.PLAN["plants"]:
        state[plant["id"]].snooze_until = today
    cards, summary = plants.build_day(state, today)
    assert cards == []
    assert summary == ""


def test_keyboard_actions():
    keyboard = plants.action_keyboard("P02", feed=True)
    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert callbacks == [
        "plant:water:P02",
        "plant:wet:P02",
        "plant:snooze:P02",
        "plant:feed:P02",
    ]
    assert len(plants.action_keyboard("P02", feed=False).inline_keyboard[1]) == 1


def test_photo_paths():
    assert plants.photo_path(plants.PLANTS["P01"]).name == "P01.jpg"
    assert plants.photo_path(plants.PLANTS["P14"]).name == "P14.jpg"
    assert plants.photo_path(plants.PLANTS["P15b"]).name == "P14.jpg"


def test_custom_plant_uses_own_rules_and_enters_day():
    custom = {
        "id": "P25",
        "name": "Monstera deliciosa",
        "profile": "custom",
        "confidence": "high",
        "care": "Яркий свет",
        "rules": {
            "dry_depth_cm": 3,
            "interval": {"summer": 7, "winter": 12},
            "water": "обильно",
            "never": "залив",
            "feed": {"dose": 0.5, "every_days": 30, "months": [5]},
        },
    }
    state = PlantState(user_id=1, plant_id="P25", last_watered=date(2026, 11, 1))
    assert plants.is_due(custom, state, date(2026, 11, 20))
    assert plants.feed_due(custom, state, date(2026, 5, 1))
    cards, _ = plants.build_day({"P25": state}, date(2026, 11, 20), [custom])
    assert cards[0]["plant_id"] == "P25"
    assert "сухо на 3 см" in cards[0]["text"]
    assert "P25" in plants.care_card(custom)


def test_next_code():
    assert plants.next_code(["P01", "P15b", "P24"]) == "P25"
    assert plants.next_code([]) == "P01"


def test_photo_request_batch_rotates_and_respects_interval():
    plants_list = plants.PLAN["plants"][:5]
    state = {plant["id"]: plants._new_state(1, plant["id"]) for plant in plants_list}
    today = date(2026, 11, 29)
    first = plants.photo_request_batch(plants_list, state, today)
    assert len(first) == plants.PHOTO_CHECK_BATCH
    for plant in first:
        state[plant["id"]].photo_requested_at = today
    second = plants.photo_request_batch(plants_list, state, today)
    assert {plant["id"] for plant in first}.isdisjoint({plant["id"] for plant in second})
    for plant in plants_list:
        state[plant["id"]].last_check_at = today
    assert plants.photo_request_batch(plants_list, state, today) == []


def test_format_assessment_and_candidate():
    data = {
        "trend": "worse",
        "assessment": "листья вянут",
        "issues": ["перелив"],
        "recommendations": "просушить",
        "name": "Ficus",
        "care": "свет",
    }
    text = plants.format_candidate(data, "P25")
    assert "P25" in text
    assert "Стало хуже" in text
    assert "просушить" in text

from datetime import date

from app import nutrition
from app.models import HealthProfile

PROFILE = HealthProfile(
    user_id=1,
    sex="m",
    age=34,
    height_cm=178,
    weight_kg=110,
    activity="moderate",
    goal="maintain",
    target_kcal=3174,
)


def test_bmi():
    assert round(nutrition.bmi(110, 178), 1) == 34.7
    assert nutrition.bmi_label(17) == "недостаточный вес"
    assert nutrition.bmi_label(22) == "норма"
    assert nutrition.bmi_label(27) == "избыточный вес"
    assert nutrition.bmi_label(34.7) == "ожирение I степени"
    assert nutrition.bmi_label(40.1) == "ожирение III степени"


def test_bmr_and_tdee():
    assert round(nutrition.bmr("m", 110, 178, 34)) == 2048
    assert round(nutrition.tdee("m", 110, 178, 34, "moderate")) == 3174


def test_target_kcal_goals():
    assert round(nutrition.target_kcal(PROFILE)) == 3174
    PROFILE.goal = "lose"
    assert round(nutrition.target_kcal(PROFILE)) == 2674
    PROFILE.goal = "maintain"


def test_target_falls_with_weight():
    PROFILE.weight_kg = 100
    lower = nutrition.target_kcal(PROFILE)
    PROFILE.weight_kg = 110
    assert lower < nutrition.target_kcal(PROFILE)


def test_format_day():
    text = nutrition.format_day(date(2026, 12, 4), (1840, 110, 60, 180, 4), 3174, (110, date(2026, 12, 1)))
    assert "съедено 1840 / 3174 ккал" in text
    assert "Осталось: 1334 ккал" in text
    assert "Б: 110 / 198 г" in text
    assert "Вес: 110 кг (01.12)" in text
    over = nutrition.format_day(date(2026, 12, 4), (3500, 0, 0, 0, 3), 3174, None)
    assert "Перебор: 326 ккал" in over
    assert "не записано" in nutrition.format_day(date(2026, 12, 4), (0, 0, 0, 0, 0), 3174, None)


def test_macro_targets():
    targets = nutrition.macro_targets(3174)
    assert targets == {"protein": 198, "fat": 106, "carbs": 357}


def test_bmi_card_goal_weight():
    PROFILE.goal_weight_kg = 95
    text = nutrition.bmi_card(PROFILE)
    assert "ИМТ 34.7" in text
    assert "Цель: 95 кг (−15 кг)" in text
    PROFILE.goal_weight_kg = None


async def test_estimate_meal_handles_bad_json(monkeypatch):
    async def fake_chat(*args, **kwargs):
        return "Извините, не могу оценить это блюдо."

    monkeypatch.setattr(nutrition.llm, "chat", fake_chat)
    assert await nutrition.estimate_meal("тарелка супа") is None


async def test_estimate_meal_parses_diet_blocks(monkeypatch):
    async def fake_chat(*args, **kwargs):
        return (
            '{"description":"жареная картошка","kcal":300,"protein":5,"fat":10,"carbs":40,'
            '"confidence":"high","stol5":{"status":"yellow","reason":"жарка"},'
            '"psoriasis":{"status":"green","reason":"триггеров нет"}}'
        )

    monkeypatch.setattr(nutrition.llm, "chat", fake_chat)
    estimate = await nutrition.estimate_meal("жареная картошка")
    assert estimate is not None
    assert estimate["stol5"]["status"] == "red"
    assert estimate["psoriasis"]["status"] == "green"


def test_format_meal():
    text = nutrition.format_meal(
        {
            "description": "борщ и хлеб",
            "kcal": 420,
            "protein": 12,
            "fat": 18,
            "carbs": 52,
            "confidence": "medium",
            "stol5": {"status": "yellow", "reason": "бульон"},
            "psoriasis": {"status": "green", "reason": "триггеров нет"},
        }
    )
    assert "≈ 420 ккал" in text
    assert "Б 12" in text
    assert "🟡 осторожно · Стол №5: бульон" in text
    assert "🟢 можно · Псориаз: триггеров нет" in text
    assert "/fix" in text

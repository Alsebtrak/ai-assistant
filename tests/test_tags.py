from app import tags


def test_tag_appended():
    tags.set_tag("растения")
    assert tags.tag_text("Проверь грунт") == "Проверь грунт\n\n#растения"


def test_tag_not_duplicated():
    tags.set_tag("кожа")
    text = "Дневник кожи\n\n#кожа"
    assert tags.tag_text(text) == text


def test_existing_tag_line_kept():
    tags.set_tag("калории")
    text = "Итог дня\n\n#хостинг"
    assert tags.tag_text(text) == text

from app import browser


def test_task_with_url():
    assert browser.task_for("открой https://example.com/prices и найди цены на доставку") == (
        "https://example.com/prices",
        "открой и найди цены на доставку",
    )


def test_bare_url_is_not_a_task():
    assert browser.task_for("https://example.com/prices") is None
    assert browser.task_for("смотри https://example.com") is None


def test_short_instruction_ignored():
    assert browser.task_for("https://example.com открой") is None

import pytest

from app.router import classify, extract_number, is_safe_url, memory_text
from app.text import extract_url


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    monkeypatch.setattr(
        "app.router.socket.getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )


def test_classify_question():
    assert classify("Что ты знаешь про мой витамин D?") == "question"


def test_classify_link():
    assert classify("Посмотри https://kdl.ru/profile и сохрани") == "link"


def test_classify_remember():
    assert classify("Запомни: у меня аллергия на пенициллин") == "remember"
    assert classify("запиши, что лук 42 lb") == "remember"


def test_classify_query():
    assert classify("Покажи динамику АЛТ за год") == "chart"
    assert classify("Сколько раз я сдавал кровь?") == "query"


def test_classify_chart():
    assert classify("Построй график АЛТ") == "chart"
    assert classify("Покажи тренд витамина D") == "chart"


def test_extract_number():
    assert extract_number("вес 109") == 109
    assert extract_number("давление 120/80") == 120
    assert extract_number("вес 80,5 кг") == 80.5
    assert extract_number("без числа") is None


def test_classify_metric():
    assert classify("вес 80") == "metric"
    assert classify("давление 120/80") == "metric"
    assert classify("пульс 62") == "metric"
    assert classify("Какой у меня вес?") != "metric"


def test_classify_shot():
    assert classify("серия 108, 18 м, 12 стрел") == "shot"
    assert classify("108 очков на 18 м") == "shot"


def test_classify_shot_stats():
    assert classify("статистика стрельбы") == "shot_stats"
    assert classify("покажи лучшие серии") == "shot_stats"


def test_classify_remind():
    assert classify("напомни завтра в 10:00 поздравить Юлю") == "remind"
    assert classify("напомнить 2027-04-01") == "remind"
    assert classify("Не забудь про полив") == "remind"


def test_classify_search():
    assert classify("Найди сколько нужно на 1-й разряд по 3D стрельбе") == "search"
    assert classify("Узнай нормативы ГТО") == "search"


def test_memory_commands():
    assert memory_text("запомнить купить лампочки") == "купить лампочки"
    assert memory_text("Запомни: аллергия на пенициллин") == "аллергия на пенициллин"
    assert memory_text("память: код домофона 1234") == "код домофона 1234"
    assert memory_text("память") == ""
    assert memory_text("тест") is None
    assert classify("память") == "remember"
    assert classify("запомнить купить лампочки") == "remember"
    assert classify("записал вес 80") == "metric"


def test_extract_url_strips_trailing_punctuation():
    assert extract_url("смотри https://example.com/page).") == "https://example.com/page"
    assert extract_url("нет ссылки") is None


def test_is_safe_url_allows_https():
    assert is_safe_url("https://kdl.ru")
    assert is_safe_url("http://example.com/path")


def test_is_safe_url_blocks_hostname_to_private(monkeypatch):
    monkeypatch.setattr(
        "app.router.socket.getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("127.0.0.1", 0))],
    )
    assert not is_safe_url("http://evil.example/")


def test_is_safe_url_blocks_local():
    assert not is_safe_url("http://localhost:8000")
    assert not is_safe_url("http://127.0.0.1")
    assert not is_safe_url("http://10.0.0.5/admin")
    assert not is_safe_url("http://192.168.1.1")
    assert not is_safe_url("ftp://example.com")
    assert not is_safe_url("http://metadata.google.internal")

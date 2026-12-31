from app import web


def test_is_personal():
    assert web.is_personal("какой у меня вес?")
    assert web.is_personal("что я запоминал про домофон")
    assert web.is_personal("покажи мои анализы")
    assert not web.is_personal("что такое whois")
    assert not web.is_personal("сколько очков нужно на первый разряд")


def test_looks_general():
    assert web.looks_general("Кто президент федерации стрельбы из лука?")
    assert web.looks_general("Какие нормативы ГТО для мужчин 40 лет?")
    assert not web.looks_general("Какой у меня вес?")
    assert not web.looks_general("Покажи мои анализы")
    assert not web.looks_general("Что с моими растениями?")
    assert not web.looks_general("привет")

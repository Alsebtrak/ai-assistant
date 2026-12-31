from datetime import date

from app import hosting


def test_format_report():
    text = hosting.format_report(
        date(2026, 12, 7), 6.5, 9.1, 2.6, 3915, 2866, "0.5, 0.4, 0.3", "18 дн 23 ч"
    )
    assert "Хостинг, 07.12" in text
    assert "Диск: 6.5 / 9.1 ГБ (71%), свободно 2.6 ГБ" in text
    assert "Память: свободно 2866 МБ из 3915 МБ" in text
    assert "Аптайм: 18 дн 23 ч" in text
    assert "Баланс" not in text


def test_format_report_with_balance():
    text = hosting.format_report(
        date(2026, 12, 7), 6.5, 9.1, 2.6, 3915, 2866, "0", "1 ч", "1 000 ₽"
    )
    assert "Баланс: 1 000 ₽" in text

from app.bot import send_plant_check


class FakeMessage:
    def __init__(self):
        self.photos: list[str | None] = []
        self.texts: list[str] = []

    async def answer_photo(self, photo, caption: str | None = None) -> None:
        self.photos.append(caption)

    async def answer(self, text: str) -> None:
        self.texts.append(text)


async def test_send_plant_check_attaches_previous_photo():
    message = FakeMessage()
    await send_plant_check(message, "Короткий анализ", b"jpeg")
    assert message.photos == ["Короткий анализ"]
    assert message.texts == []


async def test_send_plant_check_splits_long_caption():
    message = FakeMessage()
    await send_plant_check(message, "а" * 1500, b"jpeg")
    assert len(message.photos) == 1
    assert len(message.photos[0] or "") <= 1024
    assert "".join(message.texts) == "а" * 1500

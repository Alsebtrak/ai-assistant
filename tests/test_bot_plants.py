from app.bot import plant_check_keyboard, plant_choice_keyboard, send_plant_check


class FakeMessage:
    def __init__(self):
        self.photos: list[str | None] = []
        self.texts: list[str] = []
        self.markups: list[object] = []

    async def answer_photo(
        self, photo, caption: str | None = None, reply_markup=None
    ) -> None:
        self.photos.append(caption)
        self.markups.append(reply_markup)

    async def answer(self, text: str, reply_markup=None) -> None:
        self.texts.append(text)
        self.markups.append(reply_markup)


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


def test_plant_choice_keyboard_offers_candidates_and_new():
    keyboard = plant_choice_keyboard(
        "pid",
        "P01",
        ["P01", "P16"],
        {"P01": "Alocasia reginula 'Black Velvet'", "P16": "Alocasia baginda 'Silver Dragon'"},
        "P25",
    )
    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert callbacks == [
        "plantpick:pid:P01",
        "plantpick:pid:P16",
        "plantadd:yes:pid",
        "plantadd:no:pid",
        "plantall:pid",
    ]
    labels = [button.text for row in keyboard.inline_keyboard for button in row]
    assert labels[0].startswith("✅ Alocasia reginula")
    assert labels[1].startswith("Alocasia baginda")
    assert all("P01" not in label and "P16" not in label for label in labels)


def test_plant_check_keyboard_actions():
    keyboard = plant_check_keyboard("cid")
    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert callbacks == ["plantcur:cid", "plantskip:cid"]
    labels = [button.text for row in keyboard.inline_keyboard for button in row]
    assert labels == ["📌 Добавить как актуальное фото", "Пропустить"]

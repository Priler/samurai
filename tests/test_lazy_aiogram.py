import subprocess
import sys
import unittest
from pathlib import Path

# A separate process, because other tests have already imported aiogram
SCRIPT = """
import libs.lazy_aiogram
from pydantic_core import SchemaValidator
from aiogram.methods import GetChatMember, SendMessage
from aiogram.methods.base import Response
from aiogram.types import Game, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update

assert not isinstance(Game.__pydantic_validator__, SchemaValidator), "types were built at import"
message = {"message_id": 2, "date": 1, "chat": {"id": -1, "type": "supergroup"}, "text": "hi",
           "from": {"id": 7, "is_bot": False, "first_name": "A"},
           "reply_to_message": {"message_id": 1, "date": 1, "chat": {"id": -1, "type": "supergroup"}}}
update = Update.model_validate({"update_id": 1, "message": message})
assert update.event_type == "message" and update.message.reply_to_message.message_id == 1
assert update.message.from_user.model_dump(exclude_none=True)["first_name"] == "A"
markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="a", callback_data="b")]])
assert SendMessage(chat_id=1, text="x", reply_markup=markup).reply_markup.inline_keyboard[0][0].text == "a"
assert isinstance(Response[SendMessage.__returning__].model_validate({"ok": True, "result": message}).result, Message)
member = {"status": "left", "user": {"id": 7, "is_bot": False, "first_name": "A"}}
assert Response[GetChatMember.__returning__].model_validate({"ok": True, "result": member}).result.status == "left"
"""


class LazyAiogramTests(unittest.TestCase):
    def test_types_are_built_on_first_use(self):
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run([sys.executable, "-W", "ignore", "-c", SCRIPT], cwd=root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bot_imports_it_before_aiogram(self):
        source = (Path(__file__).resolve().parent.parent / "bot.py").read_text(encoding="utf-8")
        self.assertLess(source.index("import libs.lazy_aiogram"), source.index("from aiogram"))


if __name__ == "__main__":
    unittest.main()

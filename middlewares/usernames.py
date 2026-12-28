"""Collect usernames for commands that accept @username."""
from aiogram import BaseMiddleware
from aiogram.types import ChatMemberUpdated, Message

from config import config
from services import usernames


class UsernamesMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        try:
            return await handler(event, data)
        finally:
            # After the handler, so moderation never waits for it
            user = None
            if isinstance(event, ChatMemberUpdated):
                user = event.new_chat_member.user
            elif isinstance(event, Message) and event.sender_chat is None:
                user = event.from_user
            if user is not None and (
                    event.chat.type == "private" or config.groups.is_main_group(event.chat.id)):
                await usernames.remember(user)

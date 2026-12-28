"""Usernames seen by the bot: the Bot API cannot look a user up by @username."""
import ormar

from db.database import ormar_config


class KnownUsername(ormar.Model):
    ormar_config = ormar_config.copy(tablename="known_usernames")

    id: int = ormar.Integer(primary_key=True, autoincrement=True)
    username: str = ormar.String(max_length=64, unique=True)  # lowercase, without "@"
    user_id: int = ormar.BigInteger()

"""Fingerprints of avatars whose owners a moderator banned."""
import ormar

from db.database import ormar_config


class KnownAvatar(ormar.Model):
    ormar_config = ormar_config.copy(tablename="known_avatars")

    id: int = ormar.Integer(primary_key=True, autoincrement=True)
    fingerprint: str = ormar.String(max_length=64, unique=True)  # hex
    user_id: int = ormar.BigInteger(index=True)

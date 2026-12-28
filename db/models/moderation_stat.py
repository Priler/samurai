"""Daily counters behind !stats. No user data is stored."""
import ormar

from db.database import ormar_config


class ModerationStat(ormar.Model):
    ormar_config = ormar_config.copy(
        tablename="moderation_stats",
        constraints=[ormar.UniqueColumns("day", "kind")],
    )

    id: int = ormar.Integer(primary_key=True, autoincrement=True)
    day: str = ormar.String(max_length=10)  # YYYY-MM-DD, sorts and compares as text
    kind: str = ormar.String(max_length=64)
    count: int = ormar.Integer(default=0)

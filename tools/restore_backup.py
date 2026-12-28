"""
Load a backup made by services/backup.py into the database from .env / config.toml.

Stop the bot first, then run from the project folder:

    python tools/restore_backup.py data/backups/samurai-YYYYMMDD-HHMMSS.zip

Missing tables are created. Tables that already hold rows are never touched:
the script stops instead, so restore into an empty database. Learned names are
not copied automatically; learned_bot_names.json is inside the zip.
"""
import asyncio
import io
import json
import sys
import zipfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import DateTime  # noqa: E402

from db.database import ormar_config  # noqa: E402
from services.backup import MODELS  # noqa: E402


async def restore(path: Path) -> dict[str, int]:
    database = ormar_config.database
    async with ormar_config.engine.begin() as connection:
        for model in MODELS:
            await connection.run_sync(model.ormar_config.table.create, checkfirst=True)
    counts = {}
    with zipfile.ZipFile(path) as archive:
        tables = [model.ormar_config.table for model in MODELS
                  if f"{model.ormar_config.table.name}.jsonl" in archive.namelist()]
        for table in tables:
            if await database.fetch_one(table.select().limit(1)) is not None:
                raise SystemExit(f"Table {table.name} is not empty, nothing was restored.")
        async with database.transaction():
            for table in tables:
                dates = [column.name for column in table.columns if isinstance(column.type, DateTime)]
                counts[table.name] = 0
                with io.TextIOWrapper(archive.open(f"{table.name}.jsonl"), encoding="utf-8", newline="\n") as lines:
                    for line in lines:
                        row = json.loads(line)
                        for name in dates:
                            if row[name] is not None:
                                row[name] = datetime.fromisoformat(row[name])
                        await database.execute(table.insert().values(row))
                        counts[table.name] += 1
    return counts


async def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    await ormar_config.database.connect()
    try:
        for name, count in (await restore(Path(sys.argv[1]))).items():
            print(f"{name}: {count}")
    finally:
        await ormar_config.database.disconnect()
        await ormar_config.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

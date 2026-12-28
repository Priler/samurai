"""
Main bot entry point.
Handles startup and shutdown procedures, including database connections,
scheduling tasks, and health checks.

Author: Abraham (Priler)
Github repo: https://github.com/Priler/samurai
"""

import asyncio
import logging
import sys
from contextlib import suppress

import libs.lazy_aiogram  # noqa: F401  must stay above every aiogram import, saves ~340 MB

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from config import config
from db import init_db, close_db
from handlers import register_all_handlers
from middlewares import register_all_middlewares
from services.announcements import set_bot as set_announcements_bot, run_scheduler
from services.healthcheck import start_health_server, stop_health_server, get_health_server
from services.cache import start_batch_flush_task, stop_batch_flush_task, flush_member_updates
from services import ml_manager
from services import avatars, backup, reactions, stats, usernames

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# Global reference to scheduler task for cleanup
_scheduler_task: asyncio.Task | None = None
_preload_task: asyncio.Task | None = None


async def on_startup(bot: Bot) -> None:
    """Startup hook."""
    global _scheduler_task, _preload_task
    
    logger.info("Bot starting up...")

    # Initialize database
    await init_db()
    logger.info("Database connected")
    await usernames.start()
    await avatars.start()
    await stats.start()
    await reactions.start(bot)

    # Start batch member update flush task (interval from config)
    start_batch_flush_task()
    logger.info("Batch flush task started")

    backup.start(bot)

    # Setup announcements
    set_announcements_bot(bot)
    
    # Start scheduler task
    _scheduler_task = asyncio.create_task(run_scheduler())
    logger.info("Announcements scheduled")

    # Start ML model auto-unload monitor
    ml_manager.start_monitor()
    _preload_task = asyncio.create_task(ml_manager.preload_models())

    # Set health check to ready
    if config.healthcheck.enabled:
        get_health_server().set_ready(True)

    logger.info(f"Bot version: {config.bot.version} ({config.bot.version_codename})")


async def on_shutdown(bot: Bot) -> None:
    """Shutdown hook."""
    global _scheduler_task
    
    logger.info("Bot shutting down...")

    # Set health check to not ready
    if config.healthcheck.enabled:
        get_health_server().set_ready(False)

    # Stop ML model monitor
    await ml_manager.stop_monitor()

    # Cancel scheduler task
    if _scheduler_task and not _scheduler_task.done():
        _scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await _scheduler_task
        logger.info("Scheduler stopped")

    await reactions.stop()
    await backup.stop()
    await stats.stop()

    # Stop batch flush task and flush remaining updates
    await stop_batch_flush_task()
    flushed = await flush_member_updates()
    logger.info(f"Flushed {flushed} pending member updates")

    # Close database
    await close_db()
    logger.info("Database disconnected")
    
    # Stop health check server
    if config.healthcheck.enabled:
        await stop_health_server()
        logger.info("Health check server stopped")


async def main() -> None:
    """Main function."""
    # Check token
    if not config.bot.token.get_secret_value():
        logger.error("No bot token provided")
        sys.exit(1)

    # Start health check server
    if config.healthcheck.enabled:
        await start_health_server(
            host=config.healthcheck.host,
            port=config.healthcheck.port
        )

    # Initialize bot and dispatcher
    bot = Bot(
        token=config.bot.token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    dp = Dispatcher()

    # Register handlers
    register_all_handlers(dp)

    # Register middlewares
    register_all_middlewares(
        dp,
        default_locale=config.locale.default,
        enable_throttling=config.throttling.enabled,
        throttle_rate=config.throttling.rate_limit,
        throttle_max_messages=config.throttling.max_messages,
        throttle_time_window=config.throttling.time_window
    )

    # Setup startup/shutdown hooks
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    logger.info("Bot started")

    try:
        # Start polling (aiogram handles SIGINT/SIGTERM internally)
        await dp.start_polling(bot, skip_updates=True, allowed_updates=dp.resolve_used_update_types())
    finally:
        # Close bot session
        await bot.session.close()


def run() -> None:
    """Synchronous console-script entry point."""
    asyncio.run(main())


if __name__ == "__main__":
    run()

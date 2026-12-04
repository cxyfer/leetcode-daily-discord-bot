# cogs/schedule_manager_cog.py
import asyncio
import math
import random
from datetime import datetime

import pytz
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from discord.ext import commands

from bot.api_client import ApiDailyNotFoundError, ApiIngestionRequiredError, ApiProcessingError, ApiRateLimitError
from bot.utils.config import DEFAULT_POST_TIME, DEFAULT_TIMEZONE, parse_timezone
from bot.utils.daily_sources import DAILY_PUSH_SOURCE_LABELS, validate_daily_push_source
from bot.utils.database import SettingsDatabaseManager
from bot.utils.logger import get_scheduler_logger
from bot.utils.ui_helpers import send_daily_challenge


class ScheduleManagerCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.logger = get_scheduler_logger()
        self.scheduled_delivery_lock = asyncio.Lock()
        self.scheduled_deliveries_in_progress = set()
        self._active_source_tasks: dict[tuple[int, str], set[asyncio.Task]] = {}
        self._scheduled_timings: dict[tuple[int, str], tuple[str, str]] = {}

        # Setup APScheduler (uses MemoryJobStore by default, avoiding Discord object serialization issues)
        job_defaults = {
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 300,  # 5 minutes grace time
        }

        self.scheduler = AsyncIOScheduler(job_defaults=job_defaults, timezone=pytz.UTC)

    @staticmethod
    def _job_id(server_id: int, source: str) -> str:
        return f"daily_challenge:{server_id}:{source}"

    def _get_scheduled_timings(self) -> dict[tuple[int, str], tuple[str, str]]:
        timings = getattr(self, "_scheduled_timings", None)
        if timings is None:
            timings = {}
            self._scheduled_timings = timings
        return timings

    async def initialize_schedules(self):
        """
        Initialize daily LeetCode challenge schedules for all servers.

        Note: Uses MemoryJobStore which means:
        - Jobs are lost on bot restart (but will be recreated from database settings)
        - No persistence issues with Discord object serialization
        - Lightweight and fast for simple recurring tasks
        """
        self.logger.info("Initializing APScheduler-based daily challenge schedules...")

        # Start the scheduler once; whole-runtime reschedules reuse the same instance.
        if not self.scheduler.running:
            self.scheduler.start()
            self.logger.info("APScheduler started successfully")

        # Clear any existing jobs to avoid duplicates
        self.scheduler.remove_all_jobs()

        # Get all source-specific push settings (with atomic version snapshot when backed by SettingsDatabaseManager).
        db = getattr(self.bot, "db", None)
        if isinstance(db, SettingsDatabaseManager):
            pushes = db.get_all_daily_pushes_with_version()
        else:
            pushes = db.get_all_daily_pushes()
        count = 0

        for push_settings in pushes:
            server_id = push_settings.get("server_id")
            if not server_id:
                self.logger.warning(f"Daily push settings found with no server_id: {push_settings}")
                continue

            if not push_settings.get("channel_id"):
                self.logger.info(f"Server {server_id} push has no channel_id set, skipping schedule.")
                continue

            if await self.add_server_schedule(push_settings):
                count += 1

        self.logger.info(f"Total {count} source-specific schedules created with APScheduler.")

    async def add_server_schedule(self, server_settings):
        """Add one server/source schedule using APScheduler."""
        server_id = server_settings.get("server_id")
        source = server_settings.get("source")
        channel_id = server_settings.get("channel_id")

        if not channel_id:
            self.logger.error(f"Attempted to schedule for server {server_id} but no channel_id was provided.")
            return False

        post_time_str = server_settings.get("post_time", DEFAULT_POST_TIME)
        timezone_str = server_settings.get("timezone", DEFAULT_TIMEZONE)
        role_id = server_settings.get("role_id")

        try:
            validate_daily_push_source(source)
            expected_version = server_settings.get("version")
            db = getattr(self.bot, "db", None)
            if not isinstance(expected_version, str) or not expected_version:
                if isinstance(db, SettingsDatabaseManager):
                    live_push, live_version = db.get_daily_push_with_version(server_id, source)
                    if not live_push or not live_push.get("channel_id"):
                        return False
                    channel_id = live_push["channel_id"]
                    post_time_str = live_push.get("post_time", DEFAULT_POST_TIME)
                    timezone_str = live_push.get("timezone", DEFAULT_TIMEZONE)
                    role_id = live_push.get("role_id")
                    expected_version = live_version
                else:
                    get_version = getattr(db, "get_daily_push_version", None)
                    if callable(get_version):
                        candidate = get_version(server_id, source)
                        if isinstance(candidate, str) and candidate:
                            expected_version = candidate

            hour, minute = map(int, post_time_str.split(":"))
            target_timezone = parse_timezone(timezone_str)

            # Create cron trigger for daily execution
            trigger = CronTrigger(hour=hour, minute=minute, timezone=target_timezone)

            job_id = self._job_id(server_id, source)

            # Remove existing job if it exists
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)

            job_kwargs: dict[str, str] = {}
            if isinstance(expected_version, str) and expected_version:
                job_kwargs["expected_version"] = expected_version

            # Add new job
            self.scheduler.add_job(
                func=self.send_daily_challenge_job,
                trigger=trigger,
                id=job_id,
                args=[server_id, source, channel_id, role_id, timezone_str],
                kwargs=job_kwargs,
                replace_existing=True,
                misfire_grace_time=300,  # 5 minutes grace time
                name=f"Daily Challenge for Server {server_id} ({source})",
            )
            self._get_scheduled_timings()[(server_id, source)] = (post_time_str, timezone_str)

            self.logger.info(
                "Scheduled daily challenge for server %s, source %s at %s %s",
                server_id,
                source,
                post_time_str,
                timezone_str,
            )
            return True

        except ValueError as e:
            self.logger.error(
                f"Server {server_id}, source {source}: Invalid schedule config "
                f"(time={post_time_str}, tz={timezone_str}): {e}"
            )
        except Exception as e:
            self.logger.error(f"Server {server_id}, source {source}: Error adding schedule: {e}", exc_info=True)
        return False

    async def _mark_scheduled_delivery_started(self, delivery_key: tuple[int, int, str, str]) -> bool:
        async with self.scheduled_delivery_lock:
            if delivery_key in self.scheduled_deliveries_in_progress:
                return False
            self.scheduled_deliveries_in_progress.add(delivery_key)
            return True

    async def _cleanup_scheduled_delivery(self, delivery_key: tuple[int, int, str, str]) -> None:
        async with self.scheduled_delivery_lock:
            self.scheduled_deliveries_in_progress.discard(delivery_key)

    async def send_daily_challenge_job(
        self,
        server_id: int,
        source: str,
        channel_id: int,
        role_id: int = None,
        timezone_str: str = DEFAULT_TIMEZONE,
        *,
        expected_version: str | None = None,
    ):
        """Job function called by APScheduler to send daily challenges"""
        self.logger.info(
            "APScheduler triggered: Sending daily challenge for server %s, source %s",
            server_id,
            source,
        )

        if expected_version is not None:
            get_version = getattr(getattr(self.bot, "db", None), "get_daily_push_version", None)
            if callable(get_version):
                live_version = get_version(server_id, source)
                if live_version is None or (isinstance(live_version, str) and live_version != expected_version):
                    self.logger.info(
                        "Skipping stale scheduled job for server %s, source %s (version changed before start)",
                        server_id,
                        source,
                    )
                    return

        # Resolve guild locale: DB setting → config default → zh-TW
        guild_locale = self.bot.i18n.resolve_locale(
            guild_id=server_id,
            config_default=self.bot.config.default_locale,
        )

        delays = [2, 4, 8]

        scheduled_timezone = parse_timezone(timezone_str)
        daily_date = datetime.now(scheduled_timezone).strftime("%Y-%m-%d")
        expected_schedule = self._get_scheduled_timings().get((server_id, source))
        source_tz = pytz.UTC if source in {"leetcode.com", "leetcode.cn"} else pytz.timezone("Asia/Taipei")
        source_date = datetime.now(source_tz).strftime("%Y-%m-%d")
        delivery_key = (server_id, channel_id, source, daily_date)
        if not await self._mark_scheduled_delivery_started(delivery_key):
            self.logger.info(
                "Scheduled daily delivery already in progress for server %s, channel %s, source %s, "
                "date %s; skipping duplicate",
                server_id,
                channel_id,
                source,
                daily_date,
            )
            return

        task_key = (server_id, source)
        current_task = asyncio.current_task()
        if current_task is not None:
            self._active_source_tasks.setdefault(task_key, set()).add(current_task)

        try:
            for attempt in range(len(delays) + 1):
                try:
                    send_kwargs: dict = {
                        "bot": self.bot,
                        "channel_id": channel_id,
                        "role_id": role_id,
                        "guild_locale": guild_locale,
                        "daily_source": source,
                    }
                    if attempt > 0:
                        send_kwargs["date_str"] = source_date
                    if expected_version is not None:
                        send_kwargs["expected_push_version"] = expected_version
                    if expected_schedule is not None:
                        send_kwargs["expected_schedule"] = expected_schedule
                    result = await send_daily_challenge(**send_kwargs)
                    if result:
                        self.logger.info(
                            "Sent daily challenge for server %s, source %s: %s",
                            server_id,
                            source,
                            result.get("title"),
                        )
                    else:
                        self.logger.warning(f"Failed to send daily challenge for server {server_id}, source {source}")
                    return
                except ApiDailyNotFoundError:
                    self.logger.info("Server %s, source %s: no daily challenge available", server_id, source)
                    return
                except ApiIngestionRequiredError as e:
                    self.logger.warning(
                        "Server %s, source %s: upstream requires ingestion/token configuration (%s), skipping",
                        server_id,
                        source,
                        e,
                    )
                    return
                except ApiProcessingError as e:
                    if attempt < len(delays):
                        retry_after = getattr(e, "retry_after", None)
                        if isinstance(retry_after, (int, float)) and math.isfinite(retry_after) and retry_after > 0:
                            delay = min(float(retry_after), 120.0) + random.uniform(0.0, 0.5)
                        else:
                            delay = delays[attempt] + random.uniform(-0.5, 0.5)
                        self.logger.warning(
                            f"Server {server_id}, source {source}: API processing "
                            f"(attempt {attempt + 1}/{len(delays) + 1}), "
                            f"retry in {delay:.1f}s"
                        )
                        await asyncio.sleep(delay)
                        continue
                except ApiRateLimitError:
                    self.logger.warning(f"Server {server_id}, source {source}: rate limited, skipping daily challenge")
                    return
                except asyncio.CancelledError:
                    self.logger.info("Cancelled in-flight daily delivery for server %s, source %s", server_id, source)
                    raise
                except Exception as e:
                    self.logger.error(
                        f"Error in send_daily_challenge_job for server {server_id}, source {source}: {e}",
                        exc_info=True,
                    )
                    return

            self.logger.warning(
                f"Server {server_id}, source {source}: API still processing after {len(delays) + 1} attempts, skipping"
            )
        finally:
            if current_task is not None:
                tasks = self._active_source_tasks.get(task_key)
                if tasks is not None:
                    tasks.discard(current_task)
                    if not tasks:
                        self._active_source_tasks.pop(task_key, None)
            await self._cleanup_scheduled_delivery(delivery_key)

    def _cancel_active_source_tasks(self, server_id: int, source: str) -> None:
        current_task = asyncio.current_task()
        for task in list(self._active_source_tasks.get((server_id, source), ())):
            if task is not current_task and not task.done():
                task.cancel()

    def _remove_source_job(self, server_id: int, source: str, *, cancel_active: bool = True) -> None:
        if cancel_active:
            self._cancel_active_source_tasks(server_id, source)
            self._get_scheduled_timings().pop((server_id, source), None)
        job_id = self._job_id(server_id, source)
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)
            self.logger.info("Removed schedule for server %s, source %s", server_id, source)

    async def reschedule_daily_challenge(self, server_id: int = None, source: str = None):
        """Reschedule one source, every source for a server, or every push."""
        if server_id is not None:
            db = getattr(self.bot, "db", None)
            timings = self._get_scheduled_timings()
            if source is not None:
                validate_daily_push_source(source)
                self.logger.info("Rescheduling daily challenge for server %s, source %s", server_id, source)
                if isinstance(db, SettingsDatabaseManager):
                    push_settings, version = db.get_daily_push_with_version(server_id, source)
                    if push_settings:
                        push_settings["version"] = version
                else:
                    push_settings = db.get_daily_push(server_id, source)
                prev_timing = timings.get((server_id, source))
                new_timing = (
                    (
                        push_settings.get("post_time", DEFAULT_POST_TIME),
                        push_settings.get("timezone", DEFAULT_TIMEZONE),
                    )
                    if (push_settings and push_settings.get("channel_id"))
                    else None
                )
                timing_unchanged = prev_timing is not None and new_timing == prev_timing
                self._remove_source_job(server_id, source, cancel_active=not timing_unchanged)
                if push_settings and push_settings.get("channel_id"):
                    await self.add_server_schedule(push_settings)
                    self.logger.info("Server %s, source %s has been rescheduled", server_id, source)
                else:
                    self.logger.info("Server %s, source %s has no settings; schedule removed", server_id, source)
            else:
                self.logger.info("Rescheduling every daily source for server %s", server_id)
                pushes = (
                    db.get_daily_pushes_with_version(server_id)
                    if isinstance(db, SettingsDatabaseManager)
                    else db.get_daily_pushes(server_id)
                )
                new_by_source = {p["source"]: p for p in pushes if p.get("channel_id")}
                for daily_source in DAILY_PUSH_SOURCE_LABELS:
                    prev_timing = timings.get((server_id, daily_source))
                    candidate = new_by_source.get(daily_source)
                    new_timing = (
                        (
                            candidate.get("post_time", DEFAULT_POST_TIME),
                            candidate.get("timezone", DEFAULT_TIMEZONE),
                        )
                        if candidate
                        else None
                    )
                    timing_unchanged = prev_timing is not None and new_timing == prev_timing
                    self._remove_source_job(server_id, daily_source, cancel_active=not timing_unchanged)
                for push_settings in pushes:
                    if push_settings.get("channel_id"):
                        await self.add_server_schedule(push_settings)
                self.logger.info("Every daily source for server %s has been rescheduled", server_id)
        else:
            if source is not None:
                raise ValueError("source requires server_id for targeted rescheduling")
            self.logger.info("Rescheduling daily challenges for ALL servers...")
            # Remove all existing jobs
            self.scheduler.remove_all_jobs()
            # Re-initialize all schedules
            await self.initialize_schedules()
            self.logger.info("All server daily challenges have been rescheduled")

    def get_scheduled_jobs(self):
        """Get information about all scheduled jobs"""
        jobs = []
        for job in self.scheduler.get_jobs():
            jobs.append(
                {
                    "id": job.id,
                    "name": job.name,
                    "next_run_time": job.next_run_time,
                    "trigger": str(job.trigger),
                }
            )
        return jobs

    async def shutdown(self):
        """Shutdown the scheduler gracefully"""
        if hasattr(self, "scheduler") and self.scheduler.running:
            self.scheduler.shutdown(wait=True)
            self.logger.info("APScheduler shutdown complete")


async def setup(bot: commands.Bot):
    await bot.add_cog(ScheduleManagerCog(bot))

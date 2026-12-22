"""APScheduler weekday heartbeat manager for Kaupklo (Europe/Oslo CET/CEST)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

OSLO_TZ = ZoneInfo("Europe/Oslo")
JobHandler = Callable[[], Awaitable[dict[str, Any]]]


async def _default_eod_scan_handler() -> dict[str, Any]:
    return {"status": "idle", "detail": "Default EOD scan hook (wire live ingest in Phase 5)."}


async def _default_open_pricing_handler() -> dict[str, Any]:
    return {
        "status": "idle",
        "detail": "Default open-pricing hook (wire live broker cycle in Phase 5).",
    }


@dataclass
class JobState:
    job_id: str
    schedule_label: str
    description: str
    paused: bool = False
    last_run_at: str | None = None
    last_status: str | None = None
    last_summary: dict[str, Any] | None = None
    last_error: str | None = None
    handler: JobHandler = field(repr=False, default=_default_eod_scan_handler)


class HeartbeatManager:
    """Manages weekday 17:00 CET scan and 09:05 CET open-pricing cron jobs."""

    def __init__(
        self,
        *,
        eod_scan_handler: JobHandler | None = None,
        open_pricing_handler: JobHandler | None = None,
    ) -> None:
        self._scheduler = AsyncIOScheduler(timezone=OSLO_TZ)
        self._jobs: dict[str, JobState] = {
            "daily_eod_scan": JobState(
                job_id="daily_eod_scan",
                schedule_label="Mon-Fri 17:00 Europe/Oslo",
                description="Daily OHLCV/NewsWeb ingest, quant screen, and Market Scout veto.",
                handler=eod_scan_handler or _default_eod_scan_handler,
            ),
            "morning_open_pricing": JobState(
                job_id="morning_open_pricing",
                schedule_label="Mon-Fri 09:05 Europe/Oslo",
                description="Post-open spread/gap check and Trade Manager order submission.",
                handler=open_pricing_handler or _default_open_pricing_handler,
            ),
        }
        self._register_jobs()

    def _register_jobs(self) -> None:
        self._scheduler.add_job(
            self._run_job_safe,
            trigger=CronTrigger(day_of_week="mon-fri", hour=17, minute=0, timezone=OSLO_TZ),
            args=["daily_eod_scan"],
            id="daily_eod_scan",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self._run_job_safe,
            trigger=CronTrigger(day_of_week="mon-fri", hour=9, minute=5, timezone=OSLO_TZ),
            args=["morning_open_pricing"],
            id="morning_open_pricing",
            replace_existing=True,
        )

    @property
    def is_running(self) -> bool:
        return bool(self._scheduler.running)

    def start(self) -> None:
        if not self._scheduler.running:
            self._scheduler.start()

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    async def _run_job_safe(self, job_id: str) -> dict[str, Any]:
        meta = self._jobs[job_id]
        meta.last_run_at = datetime.now(UTC).isoformat()
        try:
            summary = await meta.handler()
            meta.last_status = "ok"
            meta.last_summary = summary
            meta.last_error = None
        except Exception as exc:  # noqa: BLE001 - record scheduler failures without crashing loop
            meta.last_status = "error"
            meta.last_summary = None
            meta.last_error = f"{type(exc).__name__}: {exc}"
        return self._serialize_job(job_id)

    def _serialize_job(self, job_id: str) -> dict[str, Any]:
        meta = self._jobs[job_id]
        sched_job = self._scheduler.get_job(job_id)
        next_run = (
            sched_job.next_run_time.isoformat()
            if sched_job is not None and sched_job.next_run_time is not None
            else None
        )
        return {
            "job_id": meta.job_id,
            "schedule_label": meta.schedule_label,
            "description": meta.description,
            "paused": meta.paused,
            "next_run_time": next_run,
            "last_run_at": meta.last_run_at,
            "last_status": meta.last_status,
            "last_summary": meta.last_summary,
            "last_error": meta.last_error,
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        return [self._serialize_job(job_id) for job_id in ("daily_eod_scan", "morning_open_pricing")]

    def pause_job(self, job_id: str) -> dict[str, Any]:
        if job_id not in self._jobs:
            raise KeyError(f"Unknown heartbeat job: {job_id}")
        self._scheduler.pause_job(job_id)
        self._jobs[job_id].paused = True
        return self._serialize_job(job_id)

    def resume_job(self, job_id: str) -> dict[str, Any]:
        if job_id not in self._jobs:
            raise KeyError(f"Unknown heartbeat job: {job_id}")
        self._scheduler.resume_job(job_id)
        self._jobs[job_id].paused = False
        return self._serialize_job(job_id)

    async def trigger_job(self, job_id: str) -> dict[str, Any]:
        if job_id not in self._jobs:
            raise KeyError(f"Unknown heartbeat job: {job_id}")
        return await self._run_job_safe(job_id)

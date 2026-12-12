"""
Scheduled Report Generation
============================

Uses APScheduler to trigger periodic health report generation.
Reports are generated for all users who have had recent activity.
After generation, FCM push notifications are sent to linked caregivers.

Schedule (Africa/Cairo time since v5, E1; before, the server's local zone):
  - Daily reports:   Every day at 23:00
  - Weekly reports:  Every Sunday at 23:00
  - Monthly reports: 1st of each month at 23:00

Usage:
  from app.scheduler import setup_scheduler
  setup_scheduler()  # Call once at app startup
"""

import asyncio
import logging
import uuid
from datetime import datetime

logger = logging.getLogger("seniocare.scheduler")

# The users are in Egypt; a server in another zone (Colab, a cloud VM on UTC)
# used to send the "23:00" reports at the wrong local time (E1, v5).
SCHEDULER_TIMEZONE = "Africa/Cairo"


def _user_tag(user_id: str) -> str:
    """Pseudonymous id for log lines (P11): never log the raw user id."""
    from seniocare.observability import hash_user_id

    return hash_user_id(user_id) or "-"


# ---------------------------------------------------------------------------
# Active user discovery
# ---------------------------------------------------------------------------

def _get_active_user_ids() -> list[str]:
    """Get user IDs that have had activity (for scheduled reports).

    Queries the medical_reports table for distinct users, and also
    checks health_reports for users who have received reports before.
    Only users with actual AI interaction data get scheduled reports.
    """
    from seniocare.data.database import get_connection

    user_ids = set()
    try:
        conn = get_connection()
        cursor = conn.cursor()

        # Users with medical reports
        cursor.execute("SELECT DISTINCT user_id FROM medical_reports")
        for row in cursor.fetchall():
            user_ids.add(row["user_id"])

        # Users who already have health reports
        try:
            cursor.execute("SELECT DISTINCT user_id FROM health_reports")
            for row in cursor.fetchall():
                user_ids.add(row["user_id"])
        except Exception:
            pass  # Table may not exist yet

        conn.close()
    except Exception as e:
        logger.warning(f"Could not query active users: {e}")

    return list(user_ids)


# ---------------------------------------------------------------------------
# Caregiver lookup from session state
# ---------------------------------------------------------------------------

async def _get_user_caregivers(user_id: str) -> tuple[str, list[dict]]:
    """Read caregivers and elder name from ADK session state.

    Args:
        user_id: The elder's user_id.

    Returns:
        Tuple of (elder_name, caregivers_list).
    """
    try:
        from app.config import session_service

        temp_session_id = f"_sched_read_{uuid.uuid4().hex[:8]}"
        session = await session_service.create_session(
            app_name="seniocare",
            user_id=user_id,
            session_id=temp_session_id,
        )

        caregivers = session.state.get("user:caregivers", []) or []
        elder_name = session.state.get("user:user_name", "المستخدم")

        await session_service.delete_session(
            app_name="seniocare",
            user_id=user_id,
            session_id=temp_session_id,
        )

        return elder_name, caregivers

    except Exception as e:
        logger.warning(f"Could not read caregivers for user {_user_tag(user_id)}: {e}")
        return "المستخدم", []


def _data_processing_allowed(user_id: str) -> bool:
    from app.privacy import data_processing_allowed

    return data_processing_allowed(user_id)


# ---------------------------------------------------------------------------
# Scheduled job
# ---------------------------------------------------------------------------

async def _generate_scheduled_reports(report_type: str) -> None:
    """Generate reports for all active users and notify caregivers.

    Called by APScheduler on the configured schedule.
    """
    from seniocare.tools.reports import generate_report

    user_ids = _get_active_user_ids()
    if not user_ids:
        logger.info(f"[Scheduler] No active users for {report_type} reports")
        return

    logger.info(
        f"[Scheduler] Generating {report_type} reports for {len(user_ids)} users"
    )

    for user_id in user_ids:
        # A user who withdrew data_processing consent gets no scheduled report (P6, v5)
        if not await asyncio.to_thread(_data_processing_allowed, user_id):
            logger.info(f"[Scheduler] data_processing withdrawn; skipping {report_type} report")
            continue
        try:
            # Step 1: Generate the report
            result = await generate_report(
                user_id=user_id,
                report_type=report_type,
            )
            report_id = result.get("report_id", "unknown")
            logger.info(
                f"[Scheduler] {report_type} report generated for user {_user_tag(user_id)}: "
                f"{report_id}"
            )

            # Step 2: Notify caregivers via FCM
            try:
                elder_name, caregivers = await _get_user_caregivers(user_id)

                if caregivers:
                    from app.notifications import notify_caregivers

                    notif_result = await notify_caregivers(
                        caregivers=caregivers,
                        elder_name=elder_name,
                        report_type=report_type,
                        report_id=report_id,
                        elder_user_id=user_id,
                    )
                    logger.info(
                        f"[Scheduler] Notifications for user {_user_tag(user_id)}: "
                        f"{notif_result.get('sent', 0)} sent, "
                        f"{notif_result.get('failed', 0)} failed"
                    )
                else:
                    logger.info(
                        f"[Scheduler] No caregivers for user {_user_tag(user_id)} — skipping notification"
                    )

            except Exception as ne:
                logger.warning(
                    f"[Scheduler] Notification failed for user {_user_tag(user_id)}: {ne}"
                )

        except Exception as e:
            logger.error(
                f"[Scheduler] Failed to generate {report_type} report "
                f"for user {_user_tag(user_id)}: {e}"
            )


# ---------------------------------------------------------------------------
# Scheduler setup
# ---------------------------------------------------------------------------

_scheduler = None


def build_scheduler():
    """The configured, not yet started, scheduler (APScheduler 3.x API; pinned <4).

    The timezone is set on the scheduler AND on every trigger: a CronTrigger
    built on its own uses the machine's local zone, whatever the scheduler says."""
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger

    scheduler = AsyncIOScheduler(timezone=SCHEDULER_TIMEZONE)
    jobs = (
        ("daily", dict(hour=23, minute=0)),                      # every day at 23:00
        ("weekly", dict(day_of_week="sun", hour=23, minute=0)),  # every Sunday at 23:00
        ("monthly", dict(day=1, hour=23, minute=0)),             # 1st of each month at 23:00
    )
    for report_type, when in jobs:
        scheduler.add_job(
            _generate_scheduled_reports,
            CronTrigger(timezone=SCHEDULER_TIMEZONE, **when),
            args=[report_type],
            id=f"{report_type}_reports",
            replace_existing=True,
        )
    return scheduler


def setup_scheduler() -> None:
    """Configure and start the report generation scheduler.

    Call this once at application startup (e.g., in main.py).
    Idempotent — safe to call multiple times.
    """
    global _scheduler
    if _scheduler is not None:
        return  # Already running

    try:
        _scheduler = build_scheduler()
    except ImportError:
        logger.warning(
            "[Scheduler] APScheduler not installed. "
            "Run: pip install 'apscheduler<4'\n"
            "Scheduled reports will not run."
        )
        return

    _scheduler.start()
    logger.info("[Scheduler] Report scheduler started")
    print("[Scheduler] Report scheduler started (daily/weekly/monthly)")


def shutdown_scheduler() -> None:
    """Gracefully shut down the scheduler."""
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("[Scheduler] Scheduler shut down")

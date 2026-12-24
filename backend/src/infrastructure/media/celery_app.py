"""Celery application factory for the media worker."""
from __future__ import annotations

import os

from celery import Celery
from celery.schedules import crontab

# ── Create app ─────────────────────────────────────────────────────────────────

celery_app = Celery("ourfamroots_media")

celery_app.conf.update(
    # ── Broker / backend ──────────────────────────────────────────────────────
    broker_url=os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0"),
    result_backend=os.environ.get("CELERY_RESULT_BACKEND", "redis://localhost:6379/1"),
    broker_connection_retry_on_startup=True,

    # ── Serialisation ─────────────────────────────────────────────────────────
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,

    # ── Routing — all media tasks go to the dedicated queue ───────────────────
    task_routes={
        "src.infrastructure.media.media_tasks.*": {"queue": "media"},
        "src.infrastructure.ai_import.ai_import_tasks.*": {"queue": "ai_import"},
    },
    task_default_queue="default",

    # ── Worker settings ───────────────────────────────────────────────────────
    worker_prefetch_multiplier=1,          # one task at a time per worker slot
    worker_max_tasks_per_child=50,         # recycle to prevent Pillow memory leaks

    # ── Time limits ───────────────────────────────────────────────────────────
    task_soft_time_limit=120,              # SoftTimeLimitExceeded raised at 120s
    task_time_limit=180,                   # SIGKILL at 180s

    # ── Result expiry ─────────────────────────────────────────────────────────
    result_expires=3600,                   # keep task results for 1 hour

    # ── Beat schedule ──────────────────────────────────────────────────────────
    beat_schedule={
        "send-subscription-expiry-reminders": {
            "task": "src.infrastructure.subscriptions.subscription_tasks.send_expiry_reminders",
            "schedule": 900.0,  # every 15 minutes
        },
        # Erase self-deleted accounts after 30 days and sign-in records after
        # 90 days, as the Privacy Policy promises. Keeps admin audit records.
        "run-data-retention": {
            "task": "src.infrastructure.privacy.retention_tasks.run_data_retention",
            "schedule": crontab(hour=3, minute=15),
        },
    },
)

# Auto-discover tasks in these packages
celery_app.autodiscover_tasks(["src.infrastructure.media", "src.infrastructure.subscriptions", "src.infrastructure.broadcast", "src.infrastructure.ai_import"])

# Explicit imports so the worker process (started via `-A
# src.infrastructure.media.celery_app`) actually registers these tasks —
# autodiscover_tasks() only looks for a `tasks` submodule by default, which
# doesn't match these packages' `subscription_tasks.py` / `broadcast_tasks.py`
# filenames.
from src.infrastructure.subscriptions import subscription_tasks  # noqa: F401,E402
from src.infrastructure.broadcast import broadcast_tasks  # noqa: F401,E402
from src.infrastructure.ai_import import ai_import_tasks  # noqa: F401,E402
from src.infrastructure.privacy import retention_tasks  # noqa: F401,E402

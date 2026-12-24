"""Daily data-retention job: keeps the Privacy Policy's deletion promises.

1. Accounts the user deleted themselves (users.deletion_confirmed_at set and
   still inactive) are erased for good once ACCOUNT_GRACE_DAYS have passed:
   - trees where they are the only OWNER, with every photo and file in them;
   - their avatar files;
   - their own sign-in records (LOGIN / FAILED_LOGIN / LOGOUT);
   - the user row, which cascades or nulls every other reference.
   Trees that have another OWNER stay; only the membership goes.
2. Sign-in records older than SIGNIN_RETENTION_DAYS are deleted for everyone.

Admin audit records are kept: every other login_events type (ADMIN_*, PG_*,
UG_*, SUB_*, NS_*, BROADCAST_*, AI_TREE_IMPORT) and the audit_logs table.
An admin who reactivates an account before the grace period ends stops its
purge, because only inactive accounts are erased.

Storage is deleted before the database rows. If storage fails, that account
is skipped and retried on the next run with its rows intact; deleting the
same prefix twice is harmless.
"""
from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass, field
from typing import Callable

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

from src.infrastructure.media.celery_app import celery_app

log = logging.getLogger(__name__)

ACCOUNT_GRACE_DAYS = 30
SIGNIN_RETENTION_DAYS = 90
SIGNIN_EVENT_TYPES = ("LOGIN", "FAILED_LOGIN", "LOGOUT")

# Takes an object-key prefix, deletes everything under it.
PrefixDeleter = Callable[[str], None]


@dataclass
class PurgeResult:
    accounts_purged: int = 0
    trees_deleted: int = 0
    signin_rows_deleted: int = 0
    old_signin_rows_deleted: int = 0
    failed_user_ids: list[str] = field(default_factory=list)


def tree_storage_prefixes(tenant_id: uuid.UUID, tree_id: uuid.UUID) -> list[str]:
    """Both key layouts in use: media-pipeline uploads and direct photo uploads."""
    return [f"{tenant_id}/{tree_id}/", f"tenants/{tenant_id}/trees/{tree_id}/"]


def user_storage_prefixes(tenant_id: uuid.UUID, user_id: uuid.UUID) -> list[str]:
    return [f"tenants/{tenant_id}/users/{user_id}/"]


def _due_accounts(conn: Connection, grace_days: int):
    return conn.execute(text("""
        SELECT id, tenant_id, email
        FROM users
        WHERE deletion_confirmed_at IS NOT NULL
          AND is_active = false
          AND deletion_confirmed_at <= now() - make_interval(days => :days)
        ORDER BY deletion_confirmed_at
    """), {"days": grace_days}).fetchall()


def _trees_to_delete(conn: Connection, user_id: uuid.UUID):
    """Trees the user solely owns, plus their private draft copies."""
    return conn.execute(text("""
        SELECT ft.id, ft.tenant_id
        FROM family_trees ft
        JOIN tree_members tm ON tm.tree_id = ft.id
        WHERE tm.user_id = :uid
          AND tm.role = 'OWNER'
          AND NOT EXISTS (
              SELECT 1 FROM tree_members other
              WHERE other.tree_id = ft.id
                AND other.user_id <> :uid
                AND other.role = 'OWNER'
          )
        UNION
        SELECT ft.id, ft.tenant_id
        FROM family_trees ft
        WHERE ft.draft_owner_user_id = :uid
    """), {"uid": user_id}).fetchall()


def _purge_one(conn: Connection, user, delete_prefix: PrefixDeleter) -> tuple[int, int]:
    """Erase one account. Returns (trees deleted, sign-in rows deleted)."""
    trees = _trees_to_delete(conn, user.id)

    # Storage first: if this raises, no rows are touched and the next run retries.
    for tree in trees:
        for prefix in tree_storage_prefixes(tree.tenant_id, tree.id):
            delete_prefix(prefix)
    for prefix in user_storage_prefixes(user.tenant_id, user.id):
        delete_prefix(prefix)

    signin = conn.execute(text("""
        DELETE FROM login_events
        WHERE event_type = ANY(CAST(:types AS text[]))
          AND (user_id = :uid OR (user_id IS NULL AND lower(user_email) = lower(:email)))
    """), {"types": list(SIGNIN_EVENT_TYPES), "uid": str(user.id), "email": user.email})
    if trees:
        conn.execute(
            text("DELETE FROM family_trees WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": [str(t.id) for t in trees]},
        )
    conn.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": str(user.id)})
    return len(trees), signin.rowcount or 0


def purge_deleted_accounts(
    conn: Connection,
    delete_prefix: PrefixDeleter,
    *,
    grace_days: int = ACCOUNT_GRACE_DAYS,
    result: PurgeResult | None = None,
) -> PurgeResult:
    """Each account commits on its own, so one failure doesn't block the rest."""
    result = result or PurgeResult()
    due = _due_accounts(conn, grace_days)
    conn.commit()
    for user in due:
        try:
            trees, signin_rows = _purge_one(conn, user, delete_prefix)
            conn.commit()
        except Exception:
            conn.rollback()
            log.exception("retention: could not purge user %s; will retry next run", user.id)
            result.failed_user_ids.append(str(user.id))
            continue
        result.accounts_purged += 1
        result.trees_deleted += trees
        result.signin_rows_deleted += signin_rows
        # Log the id only: the point is that the email is gone.
        log.info("retention: purged user %s (%s trees)", user.id, trees)
    return result


def purge_old_signin_records(
    conn: Connection,
    *,
    retention_days: int = SIGNIN_RETENTION_DAYS,
    result: PurgeResult | None = None,
) -> PurgeResult:
    result = result or PurgeResult()
    res = conn.execute(text("""
        DELETE FROM login_events
        WHERE event_type = ANY(CAST(:types AS text[]))
          AND occurred_at < now() - make_interval(days => :days)
    """), {"types": list(SIGNIN_EVENT_TYPES), "days": retention_days})
    conn.commit()
    result.old_signin_rows_deleted = res.rowcount or 0
    return result


# ── Celery wiring ──────────────────────────────────────────────────────────────

def _get_sync_engine():
    url = os.environ.get("SYNC_DATABASE_URL", "postgresql+psycopg2://postgres:postgres@localhost:5432/ourfamroots")
    return create_engine(url, pool_pre_ping=True)


def _s3_prefix_deleter() -> PrefixDeleter:
    from src.api.v1._s3 import _make_s3_client  # noqa: PLC0415
    from src.config import get_settings  # noqa: PLC0415

    settings = get_settings()
    client = _make_s3_client(settings)
    bucket = settings.s3_bucket

    def delete_prefix(prefix: str) -> None:
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
            if keys:
                client.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})

    return delete_prefix


@celery_app.task(name="src.infrastructure.privacy.retention_tasks.run_data_retention")
def run_data_retention() -> dict:
    engine = _get_sync_engine()
    result = PurgeResult()
    with engine.connect() as conn:
        purge_deleted_accounts(conn, _s3_prefix_deleter(), result=result)
        purge_old_signin_records(conn, result=result)
    log.info(
        "retention done: accounts=%s trees=%s signin_rows=%s old_signin_rows=%s failed=%s",
        result.accounts_purged, result.trees_deleted, result.signin_rows_deleted,
        result.old_signin_rows_deleted, len(result.failed_user_ids),
    )
    return result.__dict__

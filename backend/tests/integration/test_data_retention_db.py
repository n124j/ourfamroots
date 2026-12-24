"""Data-retention purge against a real, fully migrated Postgres.

The rest of the suite uses fakes; this job deletes data permanently, so it is
checked against the real schema and its cascades. Skipped unless
RETENTION_TEST_DATABASE_URL points at a migrated database (sync URL), e.g.

    RETENTION_TEST_DATABASE_URL=postgresql+psycopg2://postgres:pg@localhost:5432/ofr
"""
from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from src.infrastructure.privacy.retention_tasks import (
    purge_deleted_accounts,
    purge_old_signin_records,
    tree_storage_prefixes,
    user_storage_prefixes,
)

DB_URL = os.environ.get("RETENTION_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="RETENTION_TEST_DATABASE_URL not set")


@pytest.fixture
def conn():
    engine = create_engine(DB_URL)
    with engine.connect() as c:
        yield c
    engine.dispose()


class World:
    """Seeds one isolated tenant and records the ids it created."""

    def __init__(self, conn):
        self.c = conn
        self.tenant = uuid.uuid4()
        conn.execute(text("INSERT INTO tenants (id, name, slug) VALUES (:id, 't', :slug)"),
                     {"id": self.tenant, "slug": f"t-{self.tenant.hex[:12]}"})

    def user(self, email, *, active=True, deleted_days_ago=None):
        uid = uuid.uuid4()
        self.c.execute(text("""
            INSERT INTO users (id, tenant_id, email, is_active, deletion_confirmed_at)
            VALUES (:id, :t, :email, :active,
                    CASE WHEN CAST(:days AS int) IS NULL THEN NULL
                         ELSE now() - make_interval(days => CAST(:days AS int)) END)
        """), {"id": uid, "t": self.tenant, "email": email, "active": active, "days": deleted_days_ago})
        return uid

    def tree(self, members: dict[uuid.UUID, str], people=2):
        tid = uuid.uuid4()
        self.c.execute(text("INSERT INTO family_trees (id, tenant_id, name) VALUES (:id, :t, 'tree')"),
                       {"id": tid, "t": self.tenant})
        for uid, role in members.items():
            self.c.execute(text("""
                INSERT INTO tree_members (tree_id, user_id, tenant_id, role)
                VALUES (:tr, :u, :t, CAST(:role AS tree_role_enum))
            """), {"tr": tid, "u": uid, "t": self.tenant, "role": role})
        for _ in range(people):
            self.c.execute(text("INSERT INTO persons (tenant_id, tree_id) VALUES (:t, :tr)"),
                           {"t": self.tenant, "tr": tid})
        return tid

    def event(self, event_type, *, user_id, email, days_ago=0):
        eid = uuid.uuid4()
        self.c.execute(text("""
            INSERT INTO login_events (id, tenant_id, user_id, user_display_name, user_email, event_type, occurred_at)
            VALUES (:id, :t, :u, 'x', :email, :et, now() - make_interval(days => :d))
        """), {"id": eid, "t": self.tenant, "u": user_id, "email": email, "et": event_type, "d": days_ago})
        return eid

    def exists(self, table, row_id):
        return self.c.execute(text(f"SELECT 1 FROM {table} WHERE id = :id"), {"id": row_id}).first() is not None

    def count(self, sql, **params):
        return self.c.execute(text(sql), params).scalar()


def test_purges_due_account_and_keeps_everything_else(conn):
    w = World(conn)
    admin = w.user("admin@example.com")
    bob = w.user("bob@example.com")
    alice = w.user("alice@example.com", active=False, deleted_days_ago=31)
    carol = w.user("carol@example.com", active=False, deleted_days_ago=10)   # still in grace period
    dave = w.user("dave@example.com", active=False)                          # admin-deactivated
    erin = w.user("erin@example.com", active=True, deleted_days_ago=40)      # reactivated by admin

    alice_tree = w.tree({alice: "OWNER", bob: "VIEWER"})
    shared_tree = w.tree({alice: "OWNER", bob: "OWNER"})
    bobs_tree = w.tree({bob: "OWNER", alice: "EDITOR"})
    carol_tree = w.tree({carol: "OWNER"})

    login = w.event("LOGIN", user_id=alice, email="alice@example.com")
    logout = w.event("LOGOUT", user_id=alice, email="alice@example.com")
    failed = w.event("FAILED_LOGIN", user_id=None, email="ALICE@example.com")
    admin_audit = w.event("ADMIN_DEACTIVATE", user_id=admin, email="alice@example.com")
    # Alice was an admin herself: her own admin actions are audit records too.
    alice_admin_action = w.event("ADMIN_UPDATE", user_id=alice, email="someone@example.com")
    bob_login = w.event("LOGIN", user_id=bob, email="bob@example.com")
    conn.commit()

    deleted_prefixes: list[str] = []
    result = purge_deleted_accounts(conn, deleted_prefixes.append)

    assert result.accounts_purged == 1
    assert result.trees_deleted == 1
    assert result.signin_rows_deleted == 3
    assert result.failed_user_ids == []

    assert not w.exists("users", alice)
    for kept in (admin, bob, carol, dave, erin):
        assert w.exists("users", kept)

    # Alice's sole-owned tree and its people are gone; the others stay.
    assert not w.exists("family_trees", alice_tree)
    assert w.count("SELECT count(*) FROM persons WHERE tree_id = :t", t=alice_tree) == 0
    for kept_tree in (shared_tree, bobs_tree, carol_tree):
        assert w.exists("family_trees", kept_tree)
    assert w.count("SELECT count(*) FROM tree_members WHERE user_id = :u", u=alice) == 0
    assert w.count("SELECT count(*) FROM tree_members WHERE tree_id = :t AND user_id = :u AND role = 'OWNER'",
                   t=shared_tree, u=bob) == 1

    # Sign-in records gone, admin audit kept.
    for gone in (login, logout, failed):
        assert not w.exists("login_events", gone)
    assert w.exists("login_events", admin_audit)
    assert w.exists("login_events", alice_admin_action)
    assert w.count("SELECT user_id IS NULL FROM login_events WHERE id = :e", e=alice_admin_action)
    assert w.exists("login_events", bob_login)

    # Files: only Alice's tree and avatar.
    assert sorted(deleted_prefixes) == sorted(
        tree_storage_prefixes(w.tenant, alice_tree) + user_storage_prefixes(w.tenant, alice)
    )


def test_storage_failure_leaves_account_for_next_run(conn):
    w = World(conn)
    zed = w.user("zed@example.com", active=False, deleted_days_ago=45)
    tree = w.tree({zed: "OWNER"})
    login = w.event("LOGIN", user_id=zed, email="zed@example.com")
    conn.commit()

    def broken(_prefix: str) -> None:
        raise RuntimeError("storage down")

    result = purge_deleted_accounts(conn, broken)

    assert str(zed) in result.failed_user_ids
    assert w.exists("users", zed)
    assert w.exists("family_trees", tree)
    assert w.exists("login_events", login)

    # Next run succeeds.
    assert purge_deleted_accounts(conn, lambda _p: None).accounts_purged >= 1
    assert not w.exists("users", zed)


def test_old_signin_records_expire_but_admin_records_stay(conn):
    w = World(conn)
    admin = w.user("root@example.com")
    sam = w.user("sam@example.com")
    old_login = w.event("LOGIN", user_id=sam, email="sam@example.com", days_ago=91)
    old_failed = w.event("FAILED_LOGIN", user_id=None, email="sam@example.com", days_ago=200)
    recent_login = w.event("LOGIN", user_id=sam, email="sam@example.com", days_ago=89)
    old_admin = w.event("ADMIN_ROLE_CHANGE", user_id=admin, email="sam@example.com", days_ago=400)
    conn.commit()

    result = purge_old_signin_records(conn)

    assert result.old_signin_rows_deleted >= 2
    assert not w.exists("login_events", old_login)
    assert not w.exists("login_events", old_failed)
    assert w.exists("login_events", recent_login)
    assert w.exists("login_events", old_admin)

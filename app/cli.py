"""Administrative CLI for BSH: bootstrap/promote admins, check worker health and refresh snapshots."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from sqlalchemy import func, or_, select

from app.db.session import SessionLocal
from app.models import User
from app.services import clustering, seed
from app.worker import check_worker_health


def _cmd_promote_admin(login: str) -> int:
    """Grant is_admin=True to an existing user identified by username, email or +52 phone."""
    ident = login.strip().lower()
    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(
                or_(
                    func.lower(User.username) == ident,
                    func.lower(User.email) == ident,
                    User.phone_e164 == login.strip(),
                )
            )
        )
        if user is None:
            sys.stderr.write(f"User not found: {login}\n")
            return 1
        user.is_admin = True
        db.commit()
        sys.stdout.write(json.dumps({"ok": True, "user_id": user.id, "username": user.username, "is_admin": True}) + "\n")
    return 0


def _cmd_worker_health(max_age: int) -> int:
    """Check worker heartbeat and queue drain SLA; exit 0 when healthy, 1 otherwise."""
    healthy, payload = check_worker_health(max_heartbeat_age_s=max_age)
    sys.stdout.write(json.dumps(payload) + "\n")
    return 0 if healthy else 1


def _cmd_refresh_snapshots(k: int | None) -> int:
    """Run batch float32 K-Means++ clustering snapshot immediately."""
    with SessionLocal() as db:
        snap = clustering.compute_and_store_snapshots(db, k=k)
    sys.stdout.write(
        json.dumps({"ok": True, "users": snap["users"], "k": snap["k"], "silhouette": snap["silhouette"]}) + "\n"
    )
    return 0


def _cmd_seed_catalog(query: str | None, limit: int | None, force: bool) -> int:
    """Enqueue initial seed tracks from public search when catalog is empty (or unconditionally with --force)."""
    job_ids = asyncio.run(seed.seed_catalog_if_empty(force=force, override_query=query, override_limit=limit))
    sys.stdout.write(json.dumps({"ok": True, "enqueued": len(job_ids), "job_ids": job_ids}) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI argument router for python -m app.cli."""
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="BSH operational utilities")
    sub = parser.add_subparsers(dest="command", required=True)

    p_admin = sub.add_parser("promote-admin", help="Promote an existing user to global administrator")
    p_admin.add_argument("login", help="Username, email or +52 phone")

    p_health = sub.add_parser("worker-health", help="Verify worker heartbeat and queue drain SLA")
    p_health.add_argument("--max-age", type=int, default=120, help="Max heartbeat age in seconds")

    p_snap = sub.add_parser("refresh-snapshots", help="Recompute community taste snapshots now")
    p_snap.add_argument("--k", type=int, default=None, help="Optional fixed cluster count")

    p_seed = sub.add_parser("seed-catalog", help="Seed an empty catalog with tracks from public search")
    p_seed.add_argument("--query", default=None, help="Artist or search query (defaults to BNS_SEED_QUERY)")
    p_seed.add_argument("--limit", type=int, default=None, help="Number of tracks to enqueue (1..25)")
    p_seed.add_argument("--force", action="store_true", help="Seed even if catalog is non-empty")

    args = parser.parse_args(argv)
    if args.command == "promote-admin":
        return _cmd_promote_admin(args.login)
    if args.command == "worker-health":
        return _cmd_worker_health(args.max_age)
    if args.command == "refresh-snapshots":
        return _cmd_refresh_snapshots(args.k)
    if args.command == "seed-catalog":
        return _cmd_seed_catalog(args.query, args.limit, args.force)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

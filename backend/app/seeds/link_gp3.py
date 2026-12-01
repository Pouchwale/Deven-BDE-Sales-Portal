"""Link portal accounts to GP3 employees: same name, username and password.

A PREVIEW unless --apply is given. The preview opens the database read-only
(the server is asked to confirm it), so it cannot change anything.

    python -m app.seeds.link_gp3 --target local --map-file C:\\outside\\repo\\map.json
    python -m app.seeds.link_gp3 --target local --map-file ... --apply --expect 17

--map-file is a JSON object of portal username -> GP3 ID, for example
{"somebody": "T3.901"}. Keep it OUTSIDE the repository, which is public.
--only somebody,another limits a run to some of the people in it (a pilot).

What --apply does, in ONE transaction (any problem undoes all of it):

  * reads each name and username from GP3 itself, never from the map,
  * renames the account to match and links it, so GP3 checks its password,
  * keeps the old name for matching, because SAP still uses it,
  * ends the person's sessions, so they sign in again through GP3,
  * writes the audit trail.

The account itself stays the same one: its id, role, team, manager, leads and
history do not change. Nobody is created, deleted, activated or deactivated,
and no password is read or changed. After the rename, a person can be named in
the map by their old or new username, so the same file can be used again to
pick up a name changed in GP3.
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

import app.models  # noqa: F401  (registers every mapper)
from app.core.config import settings
from app.core.constants import PENDING_LEADS_USER_ID, AuditAction, EntityType, Role
from app.core.sessions import RevokeReason, revoke_user_sessions
from app.core.text import match_key
from app.core.usernames import InvalidUsername, normalise_login, validate_username
from app.db.session import SessionLocal
from app.models.org import User
from app.services import audit, gp3

REPO_ROOT = Path(__file__).resolve().parents[3]


class Refused(RuntimeError):
    """Nothing was changed, and this says why."""


@dataclass(frozen=True)
class Change:
    user: User
    name: str
    username: str
    link: gp3.Link
    gp3_status: str
    is_new: bool

    @property
    def changes_anything(self) -> bool:
        return self.is_new or (self.name, self.username) != (
            self.user.name,
            self.user.username,
        )


def read_map(path: Path, only: list[str] | None = None) -> dict[str, str]:
    if path.resolve().is_relative_to(REPO_ROOT):
        raise Refused("Keep the map file outside the repository, which is public.")
    try:
        # utf-8-sig: Windows editors often add a byte-order mark.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise Refused(f"Could not read the map file ({type(exc).__name__}).") from None
    if not isinstance(data, dict) or not data:
        raise Refused("The map file must be a JSON object of username -> GP3 ID.")
    mapping: dict[str, str] = {}
    for raw_username, raw_code in data.items():
        if not isinstance(raw_code, str) or not raw_code.strip():
            raise Refused(f"{raw_username!r} has no GP3 ID.")
        mapping[normalise_login(raw_username)] = raw_code.strip()
    if len(mapping) != len(data):
        raise Refused("The map file names the same username twice.")
    if only:
        wanted = [normalise_login(name) for name in only]
        unknown = [name for name in wanted if name not in mapping]
        if unknown:
            raise Refused(f"Not in the map file: {', '.join(unknown)}.")
        mapping = {name: mapping[name] for name in wanted}
    codes = [code.lower() for code in mapping.values()]
    if len(set(codes)) != len(codes):
        raise Refused("The map file gives the same GP3 ID to two people.")
    return mapping


def _text(employee: dict[str, Any], field: str, code: str) -> str:
    value = employee.get(field)
    if not isinstance(value, str) or not value.strip():
        raise Refused(f"GP3 has no {field} for {code}.")
    return value.strip()


def plan(
    db: Session, mapping: dict[str, str], employees: list[dict[str, Any]]
) -> list[Change]:
    """Work out every change. Reads only, and refuses anything doubtful."""
    by_code: dict[str, list[dict[str, Any]]] = {}
    for employee in employees:
        key = str(employee.get("employeeCode") or "").strip().lower()
        by_code.setdefault(key, []).append(employee)

    users = {user.id: user for user in db.execute(select(User)).scalars()}
    by_username = {user.username: user for user in users.values() if user.username}
    links = {uid: link for uid, link in gp3.all_links(db).items() if uid in users}
    by_linked_code = {link.employee_code.lower(): uid for uid, link in links.items()}

    changes: list[Change] = []
    chosen: set[uuid.UUID] = set()
    for username, code in mapping.items():
        matches = by_code.get(code.lower(), [])
        if len(matches) != 1:
            raise Refused(f"GP3 has {len(matches)} employees with the ID {code}; need exactly 1.")
        employee = matches[0]
        employee_id = employee.get("id")
        if isinstance(employee_id, bool) or not isinstance(employee_id, int):
            raise Refused(f"GP3 has no usable id for {code}.")
        new_name = " ".join(_text(employee, "fullName", code).split())
        if len(new_name) > 120:
            raise Refused(f"The GP3 name for {code} is too long.")
        raw_username = _text(employee, "username", code)
        try:
            new_username = validate_username(raw_username)
        except InvalidUsername as exc:
            raise Refused(f"The GP3 username for {code} cannot be used here: {exc}") from None

        linked_user = users.get(by_linked_code.get(code.lower()))  # type: ignore[arg-type]
        user = by_username.get(username) or linked_user
        if user is None:
            raise Refused(f"There is no account with the username {username!r}.")
        if linked_user is not None and linked_user.id != user.id:
            raise Refused(f"{code} is already linked to {linked_user.name}.")
        if user.id in chosen:
            raise Refused(f"{user.name} is in the map twice.")
        chosen.add(user.id)
        if user.role == Role.SUPER_ADMIN:
            raise Refused(
                "The Super Admin keeps a portal password, as the way back in if "
                "GP3 is unavailable."
            )
        if user.id == PENDING_LEADS_USER_ID:
            raise Refused("Nobody signs in as Pending Leads, so it cannot be linked.")

        current = links.get(user.id)
        if current is not None and (
            current.employee_code.lower() != code.lower()
            or current.employee_id != employee_id
        ):
            raise Refused(f"{user.name} is already linked to {current.employee_code}.")

        kept = list(current.previous_names) if current else []
        known = {match_key(name) for name in kept}
        if match_key(user.name) != match_key(new_name) and match_key(user.name) not in known:
            kept.append(user.name)
        changes.append(
            Change(
                user=user,
                name=new_name,
                username=new_username,
                link=gp3.Link(
                    employee_id=employee_id,
                    employee_code=_text(employee, "employeeCode", code),
                    username=raw_username,
                    previous_names=tuple(kept),
                ),
                gp3_status=str(employee.get("status") or "unknown"),
                is_new=current is None,
            )
        )

    # Judged on the result, so two people swapping usernames is not a clash.
    final = {uid: user.username for uid, user in users.items()}
    final.update({change.user.id: change.username for change in changes})
    taken: dict[str, uuid.UUID] = {}
    for uid, name in final.items():
        if name and name in taken:
            raise Refused(
                f"{users[uid].name} and {users[taken[name]].name} would both be {name!r}."
            )
        if name:
            taken[name] = uid
    return changes


def describe(change: Change) -> str:
    note = ""
    if change.user.is_active and change.gp3_status.lower() != "active":
        note = f"   <<< active here, but {change.gp3_status} in GP3: cannot sign in"
    action = "" if change.changes_anything else "   (already done)"
    return (
        f"  {change.link.employee_code:<12} {change.user.username} -> {change.username}"
        f"  |  {change.user.name} -> {change.name}{note}{action}"
    )


def apply(db: Session, changes: list[Change], *, expect: int) -> int:
    """Make the changes and prove them. The caller commits."""
    if len(changes) != expect:
        raise Refused(
            f"{len(changes)} account(s) would be linked, but --expect says {expect}. "
            "Preview again."
        )
    total_users = db.scalar(select(func.count()).select_from(User))
    todo = [change for change in changes if change.changes_anything]
    kept = {
        change.user.id: (
            change.user.role,
            change.user.manager_id,
            change.user.team_id,
            change.user.email,
            change.user.is_active,
            change.user.hashed_password,
        )
        for change in changes
    }

    # Two steps, so usernames being swapped never collide part way through.
    renamed = [change for change in todo if change.user.username != change.username]
    before = {
        change.user.id: {"name": change.user.name, "username": change.user.username}
        for change in todo
    }
    for change in renamed:
        change.user.username = None
    if renamed:
        db.flush()

    for change in todo:
        user = change.user
        user.name, user.username = change.name, change.username
        # A forced change would ask for a portal password they no longer use.
        user.must_change_password = False
        user.failed_login_count = 0
        user.locked_until = None
        gp3.save_link(db, user.id, change.link)
        ended = revoke_user_sessions(db, user.id, RevokeReason.ADMIN)
        audit.record(
            db,
            actor_id=None,
            action=AuditAction.USER_UPDATED,
            entity_type=EntityType.USER,
            entity_id=user.id,
            before=before[user.id],
            after={
                "name": user.name,
                "username": user.username,
                "gp3_id": change.link.employee_code,
                "signs_in_with": "GP3",
                "sessions_ended": ended,
            },
        )
    db.flush()
    db.expire_all()

    if db.scalar(select(func.count()).select_from(User)) != total_users:
        raise Refused("The number of accounts changed, which must never happen.")
    for change in changes:
        user = change.user
        now = (
            user.role,
            user.manager_id,
            user.team_id,
            user.email,
            user.is_active,
            user.hashed_password,
        )
        if now != kept[user.id]:
            raise Refused(f"Something else about {user.name} changed.")
        if (user.name, user.username) != (change.name, change.username):
            raise Refused(f"{change.name} was not saved as planned.")
        if gp3.get_link(db, user.id) is None:
            raise Refused(f"{change.name} was not linked.")
    return len(todo)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Link portal accounts to GP3 employees.")
    parser.add_argument("--target", required=True, choices=("local", "production"))
    parser.add_argument("--map-file", required=True, type=Path)
    parser.add_argument("--only", help="comma-separated usernames from the map file")
    parser.add_argument("--apply", action="store_true", help="make the change")
    parser.add_argument(
        "--expect", type=int, help="how many accounts the preview showed (with --apply)"
    )
    args = parser.parse_args(argv)
    if args.apply and args.expect is None:
        parser.error("--apply needs --expect (the number the preview shows)")

    from app.core.environment_guard import require_deliberate_target, require_named_target

    require_deliberate_target("link_gp3")
    require_named_target("link_gp3", args.target)

    print(f"Target: {args.target} - database {settings.safe_database_url}")
    only = [name for name in (args.only or "").split(",") if name.strip()]
    with SessionLocal() as db:
        try:
            mapping = read_map(args.map_file, only or None)
            # Before the database is touched, so no transaction waits on GP3.
            employees = gp3.fetch_employees()
            if not args.apply and db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION READ ONLY"))
                if db.scalar(text("SHOW transaction_read_only")) != "on":
                    raise Refused("Could not open the database read-only.")
            changes = plan(db, mapping, employees)
            for change in changes:
                print(describe(change))
            if not args.apply:
                db.rollback()
                print(f"\nPREVIEW: {len(changes)} account(s) to link. Nothing was changed.")
                return 0
            changed = apply(db, changes, expect=args.expect)
            db.commit()
        except (Refused, gp3.Gp3Error) as exc:
            db.rollback()
            print(f"\nREFUSED: {exc}", file=sys.stderr)
            print("Nothing was changed.", file=sys.stderr)
            return 1
    print(f"\nDONE: {len(changes)} account(s) linked to GP3 ({changed} changed). All checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

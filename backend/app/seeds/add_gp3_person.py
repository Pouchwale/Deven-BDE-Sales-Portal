"""Create a portal account for a GP3 employee, linked so they sign in with GP3.

A PREVIEW unless --apply is given. The preview opens the database read-only.

    python -m app.seeds.add_gp3_person --target local --code T3.123 --role ADMIN
    python -m app.seeds.add_gp3_person --target local --code T3.123 --role ADMIN \
        --hold-leads --apply

The name, username and email come from GP3 itself (the email only when GP3
has one that no other account uses). The account gets no portal password
anybody knows: GP3 checks theirs. Nobody else is changed.

--hold-leads also makes them the person who holds the leads of people who
have left: everything the current holder holds moves to them, customers and
all, and an inactive person's leads go to them from then on
(services/pending_leads.py, `set_holder`). One transaction for all of it.
"""
from __future__ import annotations

import argparse
import secrets
import sys

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

import app.models  # noqa: F401  (registers every mapper)
from app.core.config import settings
from app.core.constants import ALL_ROLES, AuditAction, EntityType, Role
from app.core.security import hash_password
from app.core.usernames import InvalidUsername, validate_username
from app.db.session import SessionLocal
from app.models.lead import Lead
from app.models.org import User
from app.seeds.roster import EMAIL_DOMAIN
from app.services import audit, gp3, pending_leads

#: Who may be created here. Never a Super Admin: that account has its own
#: sign-in, kept as the way back in if GP3 is unavailable.
ROLES = sorted(str(role) for role in ALL_ROLES if role != Role.SUPER_ADMIN)


class Refused(RuntimeError):
    """Nothing was changed, and this says why."""


def find_employee(employees: list[dict], code: str) -> dict:
    found = [e for e in employees if str(e.get("employeeCode") or "").lower() == code.lower()]
    if len(found) != 1:
        raise Refused(f"GP3 has {len(found)} employees with the ID {code}; need exactly 1.")
    employee = found[0]
    if str(employee.get("status") or "").lower() != "active":
        raise Refused(f"{code} is not active in GP3, so could not sign in.")
    return employee


def plan(db: Session, employee: dict, role: str) -> dict:
    """What would be created. Reads only, and refuses anything doubtful."""
    if role not in ROLES:
        raise Refused(f"Choose one of: {', '.join(ROLES)}.")
    code = str(employee["employeeCode"]).strip()
    employee_id = employee.get("id")
    if isinstance(employee_id, bool) or not isinstance(employee_id, int):
        raise Refused(f"GP3 has no usable id for {code}.")
    name = " ".join(str(employee.get("fullName") or "").split())
    if len(name) < 2 or len(name) > 120:
        raise Refused(f"GP3 has no usable name for {code}.")
    raw_username = str(employee.get("username") or "").strip()
    try:
        username = validate_username(raw_username)
    except InvalidUsername as exc:
        raise Refused(f"The GP3 username for {code} cannot be used here: {exc}") from None

    if db.execute(select(User.id).where(User.username == username)).first():
        raise Refused(f"An account already uses the username {username!r}.")
    for user_id, link in gp3.all_links(db).items():
        if link.employee_code.lower() == code.lower() and db.get(User, user_id):
            raise Refused(f"{code} is already linked to {db.get(User, user_id).name}.")

    email = str(employee.get("email") or "").strip().lower()
    if "@" not in email or db.execute(
        select(User.id).where(func.lower(User.email) == email)
    ).first():
        email = f"{username}@{EMAIL_DOMAIN}"
        if db.execute(select(User.id).where(func.lower(User.email) == email)).first():
            raise Refused(f"No free email address for {username}.")
    return {
        "name": name,
        "username": username,
        "email": email,
        "role": role,
        "link": gp3.Link(employee_id=employee_id, employee_code=code, username=raw_username),
    }


def apply(db: Session, planned: dict, *, hold_leads: bool) -> tuple[User, int]:
    """Create the account (and make them the holder). The caller commits."""
    before = db.scalar(select(func.count()).select_from(User))
    person = User(
        name=planned["name"],
        email=planned["email"],
        username=planned["username"],
        role=planned["role"],
        # A real hash of a value nobody has seen: GP3 checks their password.
        hashed_password=hash_password(secrets.token_urlsafe(32)),
        password_encrypted=None,
        is_active=True,
        must_change_password=False,
    )
    db.add(person)
    db.flush()
    gp3.save_link(db, person.id, planned["link"])
    audit.record(
        db,
        actor_id=None,
        action=AuditAction.USER_CREATED,
        entity_type=EntityType.USER,
        entity_id=person.id,
        after={
            "name": person.name,
            "username": person.username,
            "role": person.role,
            "gp3_id": planned["link"].employee_code,
            "signs_in_with": "GP3",
        },
    )
    moved = 0
    if hold_leads:
        moved = len(pending_leads.set_holder(db, person).leads)
    db.flush()
    if db.scalar(select(func.count()).select_from(User)) != before + 1:
        raise Refused("Not exactly one account was added.")
    if gp3.get_link(db, person.id) is None:
        raise Refused("The account was not linked to GP3.")
    if hold_leads and pending_leads.holder_id(db) != person.id:
        raise Refused("They were not made the holder.")
    return person, moved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a portal account for a GP3 employee.")
    parser.add_argument("--target", required=True, choices=("local", "production"))
    parser.add_argument("--code", required=True, help="their GP3 ID")
    parser.add_argument("--role", required=True, choices=ROLES)
    parser.add_argument("--hold-leads", action="store_true",
                        help="also make them hold the leads of people who have left")
    parser.add_argument("--apply", action="store_true", help="make the change")
    args = parser.parse_args(argv)

    from app.core.environment_guard import require_deliberate_target, require_named_target

    require_deliberate_target("add_gp3_person")
    require_named_target("add_gp3_person", args.target)

    print(f"Target: {args.target} - database {settings.safe_database_url}")
    with SessionLocal() as db:
        try:
            # Before the database is touched, so no transaction waits on GP3.
            employee = find_employee(gp3.fetch_employees(), args.code)
            if not args.apply and db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION READ ONLY"))
                if db.scalar(text("SHOW transaction_read_only")) != "on":
                    raise Refused("Could not open the database read-only.")
            planned = plan(db, employee, args.role)
            held = pending_leads.holder_id(db)
            held_count = db.scalar(
                select(func.count()).select_from(Lead).where(
                    Lead.assigned_to_user_id == held
                )
            )
            print(f"  create  {planned['username']}  |  {planned['name']}  |  {planned['role']}"
                  f"  |  GP3 {planned['link'].employee_code}  |  signs in with GP3")
            if args.hold_leads:
                print(f"  and make them hold the leads of people who have left "
                      f"({held_count} lead(s) move to them now)")
            if not args.apply:
                db.rollback()
                print("\nPREVIEW: nothing was changed.")
                return 0
            person, moved = apply(db, planned, hold_leads=args.hold_leads)
            db.commit()
        except (Refused, gp3.Gp3Error) as exc:
            db.rollback()
            print(f"\nREFUSED: {exc}", file=sys.stderr)
            print("Nothing was changed.", file=sys.stderr)
            return 1
        except Exception as exc:  # an ApiError from the services, say
            db.rollback()
            print(f"\nREFUSED: {getattr(exc, 'message', None) or type(exc).__name__}", file=sys.stderr)
            print("Nothing was changed.", file=sys.stderr)
            return 1
    print(f"\nDONE: {person.name} created ({moved} lead(s) moved to them). All checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

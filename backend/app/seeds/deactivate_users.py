"""Make named accounts inactive and park their leads in Pending Leads.

A PREVIEW unless --apply is given. The preview opens the database read-only
(the server is asked to confirm it), so it cannot change anything.

    python -m app.seeds.deactivate_users --target local --users kevin,parag
    python -m app.seeds.deactivate_users --target local --users kevin,parag \
        --apply --expect-leads 16

What --apply does, in ONE transaction (any problem undoes all of it):

  * creates the Pending Leads account if it is needed (nobody can sign in to it),
  * moves each person's leads there, with the customers, invoice lines,
    references and feedback requests that belong to those leads,
  * makes each person inactive and ends their sessions,
  * writes the audit trail, with the id of every row moved,
  * checks that nothing was lost or created, and only then commits.

--expect-leads is the number of leads the preview showed. If the database no
longer agrees, nothing is changed: preview again first.

It never deletes anybody, never touches a password, and changes no account
you did not name. Usernames are matched exactly.
"""
from __future__ import annotations

import argparse
import sys

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

import app.models  # noqa: F401  (registers every mapper)
from app.core.config import settings
from app.core.constants import PENDING_LEADS_USER_ID
from app.core.errors import ApiError
from app.core.usernames import normalise_login
from app.db.session import SessionLocal
from app.models.customer import Customer, InvoiceLine
from app.models.feedback import FeedbackRequest
from app.models.lead import Lead
from app.models.org import User
from app.models.reference import CustomerReference
from app.services import pending_leads

_TOTALS = {
    "leads": Lead,
    "customers": Customer,
    "invoice_lines": InvoiceLine,
    "references": CustomerReference,
    "feedback_requests": FeedbackRequest,
}


class Refused(RuntimeError):
    """Nothing was changed, and this says why."""


def _find(db: Session, usernames: list[str]) -> list[User]:
    people: list[User] = []
    for raw in dict.fromkeys(normalise_login(name) for name in usernames):
        user = db.execute(select(User).where(User.username == raw)).scalar_one_or_none()
        if user is None:
            raise Refused(f"There is no account with the username {raw!r}.")
        people.append(user)
    return people


def _totals(db: Session) -> dict[str, int]:
    return {
        name: db.scalar(select(func.count()).select_from(model)) or 0
        for name, model in _TOTALS.items()
    }


def _held_by(db: Session, user_id) -> int:  # noqa: ANN001
    return (
        db.scalar(
            select(func.count()).select_from(Lead).where(Lead.assigned_to_user_id == user_id)
        )
        or 0
    )


def _describe(person: User, counts: dict[str, int], *, active: bool) -> str:
    moved = ", ".join(f"{n} {name.replace('_', ' ')}" for name, n in counts.items() if n)
    state = "active" if active else "already inactive"
    return f"  {person.username:<14} {person.name:<20} {state:<17} moves: {moved or 'nothing'}"


def preview(db: Session, usernames: list[str]) -> int:
    """Print what would change. Returns how many leads would move."""
    total = 0
    for person in _find(db, usernames):
        holdings = pending_leads.plan_deactivation(db, person)
        total += len(holdings.leads)
        print(_describe(person, holdings.counts(), active=person.is_active))
    return total


def apply(db: Session, usernames: list[str], *, expect_leads: int) -> int:
    """Make the change and prove it. The caller commits."""
    people = _find(db, usernames)
    before, held_before = _totals(db), _held_by(db, PENDING_LEADS_USER_ID)

    moved = 0
    for person in people:
        was_active = person.is_active
        holdings = pending_leads.deactivate(db, person)
        moved += len(holdings.leads)
        print(_describe(person, holdings.counts(), active=was_active))

    db.flush()
    if moved != expect_leads:
        raise Refused(
            f"{moved} lead(s) would move, but --expect-leads says {expect_leads}. "
            "Preview again."
        )
    if _totals(db) != before:
        raise Refused("The total number of records changed, which must never happen.")
    if _held_by(db, PENDING_LEADS_USER_ID) != held_before + moved:
        raise Refused("Pending Leads does not hold exactly what was moved.")
    for person in people:
        if person.is_active or _held_by(db, person.id):
            raise Refused(f"{person.name} is still active or still holds leads.")
    return moved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Make accounts inactive and park their leads in Pending Leads."
    )
    parser.add_argument("--users", required=True, help="comma-separated usernames")
    parser.add_argument("--target", required=True, choices=("local", "production"))
    parser.add_argument("--apply", action="store_true", help="make the change")
    parser.add_argument(
        "--expect-leads", type=int, help="the lead count the preview showed (with --apply)"
    )
    args = parser.parse_args(argv)
    if args.apply and args.expect_leads is None:
        parser.error("--apply needs --expect-leads (the number the preview shows)")

    from app.core.environment_guard import require_deliberate_target, require_named_target

    require_deliberate_target("deactivate_users")
    require_named_target("deactivate_users", args.target)

    usernames = [name.strip() for name in args.users.split(",") if name.strip()]
    if not usernames:
        print("Refusing: --users is empty.", file=sys.stderr)
        return 1

    print(f"Target: {args.target} - database {settings.safe_database_url}")
    with SessionLocal() as db:
        try:
            if not args.apply:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION READ ONLY"))
                    if db.scalar(text("SHOW transaction_read_only")) != "on":
                        raise Refused("Could not open the database read-only.")
                total = preview(db, usernames)
                db.rollback()
                print(f"\nPREVIEW: {total} lead(s) would move. Nothing was changed.")
                return 0
            moved = apply(db, usernames, expect_leads=args.expect_leads)
            db.commit()
        except (Refused, ApiError) as exc:
            db.rollback()
            print(f"\nREFUSED: {getattr(exc, 'message', None) or exc}", file=sys.stderr)
            print("Nothing was changed.", file=sys.stderr)
            return 1
    print(f"\nDONE: {moved} lead(s) moved to Pending Leads. All checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

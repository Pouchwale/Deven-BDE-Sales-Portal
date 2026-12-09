"""Team scores: each team's whole reference score (owner, 2026-12-09).

A team is a manager and everybody below them in the reporting chain - the
same line that decides what a manager may see. An administrator sees every
manager's team, the people in no team, and the whole company; a manager sees
their own team.

A team's score is the person score applied to the team as a whole: all the
team's eligible accounts, and how many of them have been asked and answered
(gave a reference or declined). It is built from the per-person numbers, so a
team and the people in it can never disagree.

Not counted anywhere here: the Super Admin, the Pending Leads account, people
who have left, and the person who holds the leads of people who have left -
their score is fixed at 0% and those leads are not anybody's team's work.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import authority
from app.core.constants import ADMIN_ROLES, PENDING_LEADS_USER_ID, Role
from app.models.org import User
from app.services import metrics
from app.services.pending_leads import holder_id


def _group(name: str, people: list[User], scores: dict, manager: User | None) -> dict:
    rows = [
        {
            "user_id": person.id,
            "name": person.name,
            "role": person.role,
            "eligible_accounts": scores[person.id]["eligible"],
            "references_on_eligible": scores[person.id]["taken"],
            "reference_score": scores[person.id]["score"],
        }
        for person in people
    ]
    # Best first; somebody with nothing to ask yet goes last, not top.
    rows.sort(
        key=lambda r: (r["eligible_accounts"] == 0, -r["reference_score"], r["name"])
    )
    eligible = sum(r["eligible_accounts"] for r in rows)
    taken = sum(r["references_on_eligible"] for r in rows)
    return {
        "name": name,
        "manager_id": manager.id if manager else None,
        "members": len(rows),
        "eligible_accounts": eligible,
        "references_on_eligible": taken,
        "reference_score": metrics.reference_score(eligible, taken),
        "people": rows,
    }


def build(db: Session, actor: User, *, today: date | None = None) -> dict:
    left_out = {PENDING_LEADS_USER_ID, holder_id(db)}
    people = [
        user
        for user in db.execute(
            select(User)
            .where(User.is_active.is_(True), User.role != Role.SUPER_ADMIN)
            .order_by(User.name)
        ).scalars()
        if user.id not in left_out
    ]
    by_id = {user.id: user for user in people}

    if actor.role in ADMIN_ROLES:
        managers = [user for user in people if user.role == Role.MANAGER]
    elif actor.role == Role.MANAGER:
        managers = [actor] if actor.id in by_id else []
    else:
        managers = []

    teams: list[tuple[User, list[User]]] = []
    for manager in managers:
        below = authority.subtree_ids(db, manager.id)
        members = [manager] + [by_id[uid] for uid in sorted(below, key=str) if uid in by_id]
        teams.append((manager, sorted(members, key=lambda u: u.name)))

    everyone = {person.id for _, members in teams for person in members}
    if actor.role in ADMIN_ROLES:
        everyone |= set(by_id)
    scores = metrics.reference_scores_by_user(db, everyone, today=today)

    groups = [
        _group(f"{manager.name}'s team", members, scores, manager)
        for manager, members in teams
    ]
    overall = None
    if actor.role in ADMIN_ROLES:
        in_a_team = {person.id for _, members in teams for person in members}
        loose = [user for user in people if user.id not in in_a_team]
        if loose:
            groups.append(_group("Not in a team", loose, scores, None))
        overall = _group("Whole company", people, scores, None)
        overall.pop("people")
    groups.sort(key=lambda g: (g["eligible_accounts"] == 0, -g["reference_score"], g["name"]))
    return {"overall": overall, "teams": groups}


def visible(actor: User) -> bool:
    return actor.role in ADMIN_ROLES or actor.role == Role.MANAGER



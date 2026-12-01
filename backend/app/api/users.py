"""User directory and administration.

Route order matters: the literal paths (/actionable, /assignable-roles,
/org-chart) are declared before /{user_id}, otherwise FastAPI matches
"actionable" as a user id and every one of them 422s.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import selectinload

from app.core import authority
from app.core.constants import Role
from app.core.deps import (
    AdminUser,
    CurrentUser,
    DbSession,
    LeadershipUser,
    SuperAdminUser,
    client_ip,
)
from app.models.org import Department, Team, User
from app.schemas.common import Message, Page
from app.schemas.user import (
    AssignableRoles,
    DepartmentOut,
    OrgNode,
    PasswordSetOut,
    RevealedPassword,
    ResetPasswordRequest,
    SelfUpdate,
    TeamOut,
    UserActivityItem,
    UserCreate,
    UserDetail,
    UserOut,
    UserUpdate,
)
from app.services import gp3
from app.services import users as user_service

router = APIRouter(tags=["users"])


def _to_detail(
    db: DbSession,
    actor: User,
    user: User,
    *,
    report_count: int | None = None,
    scope: set[uuid.UUID] | authority._All | None = None,
    gp3_codes: dict[uuid.UUID, str] | None = None,
) -> UserDetail:
    """`report_count`, `scope` and `gp3_codes` let a listing compute those
    once for the whole page instead of once per person."""
    detail = UserDetail.model_validate(user)
    if gp3_codes is None:
        gp3_codes = gp3.codes_for(db, [user])
    detail.gp3_code = gp3_codes.get(user.id)
    detail.is_locked = user_service.is_locked(user)
    detail.manager_name = user.manager.name if user.manager else None
    detail.team_name = user.team.name if user.team else None
    detail.heads_department_name = (
        user.heads_department.name if user.heads_department else None
    )
    if report_count is None:
        report_count = db.scalar(
            select(func.count(User.id)).where(
                User.manager_id == user.id, User.is_active.is_(True)
            )
        ) or 0
    detail.direct_report_count = report_count
    detail.can_act_on = authority.can_act_on(db, actor, user, scope=scope)
    return detail


# --------------------------------------------------------------- listing
@router.get("/users", response_model=Page[UserDetail])
def list_users(
    actor: LeadershipUser,
    db: DbSession,
    search: str | None = Query(default=None, max_length=120),
    role: str | None = Query(default=None),
    include_inactive: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
) -> Page[UserDetail]:
    """Everyone in the caller's subtree. Scoped, never post-filtered."""
    scope = authority.visible_user_ids(db, actor)

    stmt = select(User)
    if scope is not authority.ALL:
        stmt = stmt.where(User.id.in_(scope))
    if not include_inactive:
        stmt = stmt.where(User.is_active.is_(True))
    if role:
        stmt = stmt.where(User.role == role)
    if search:
        # func.lower + contains is portable; ILIKE is PostgreSQL-only.
        term = search.strip().lower()
        stmt = stmt.where(
            or_(
                func.lower(User.name).contains(term),
                func.lower(User.email).contains(term),
                func.lower(User.username).contains(term),
            )
        )

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = (
        db.execute(
            stmt.options(
                selectinload(User.manager),
                selectinload(User.team),
                selectinload(User.heads_department),
            )
            # The Super Admin first, then everyone else by name.
            .order_by(case((User.role == Role.SUPER_ADMIN, 0), else_=1), User.name)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    # One grouped count for the page rather than one per person.
    report_counts: dict[uuid.UUID, int] = {}
    if rows:
        report_counts = dict(
            db.execute(
                select(User.manager_id, func.count(User.id))
                .where(
                    User.manager_id.in_([u.id for u in rows]),
                    User.is_active.is_(True),
                )
                .group_by(User.manager_id)
            ).all()
        )
    gp3_codes = gp3.codes_for(db, rows)
    return Page[UserDetail](
        items=[
            _to_detail(
                db,
                actor,
                u,
                report_count=report_counts.get(u.id, 0),
                scope=scope,
                gp3_codes=gp3_codes,
            )
            for u in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/users/actionable", response_model=list[UserOut])
def list_actionable_users(actor: LeadershipUser, db: DbSession) -> list[UserOut]:
    """Everyone the caller may act on - populates every assignee dropdown.

    Derived from the same can_act_on used to validate the submission, so the
    dropdown and the validation cannot disagree.
    """
    ids = authority.actionable_user_ids(db, actor)
    if not ids:
        return []
    rows = (
        db.execute(
            select(User)
            .where(User.id.in_(ids), User.is_active.is_(True))
            .order_by(User.name)
        )
        .scalars()
        .all()
    )
    return [UserOut.model_validate(u) for u in rows]


@router.get("/users/assignable-roles", response_model=AssignableRoles)
def get_assignable_roles(actor: LeadershipUser) -> AssignableRoles:
    """Rule 2, as data. The frontend renders the role dropdown from this and
    never hard-codes the role list."""
    return AssignableRoles(roles=authority.assignable_roles(actor))


@router.get("/users/org-chart", response_model=list[OrgNode])
def get_org_chart(
    actor: LeadershipUser,
    db: DbSession,
    include_inactive: bool = Query(default=False),
) -> list[OrgNode]:
    """Active people by default, same as `/users`. The Team page drives both
    from one switch, so the two halves of that page can never disagree about
    who is on the team."""
    return [
        OrgNode.model_validate(node)
        for node in user_service.org_chart(db, actor, include_inactive=include_inactive)
    ]


@router.get("/users/{user_id}", response_model=UserDetail)
def get_user(user_id: uuid.UUID, actor: LeadershipUser, db: DbSession) -> UserDetail:
    user = user_service.get_visible_user_or_404(db, actor, user_id)
    return _to_detail(db, actor, user)


@router.get("/users/{user_id}/activity", response_model=Page[UserActivityItem])
def get_user_activity(
    user_id: uuid.UUID,
    actor: AdminUser,
    db: DbSession,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
) -> Page[UserActivityItem]:
    """Audit events about this person or performed by them, newest first.

    A Super Admin may read anyone's. An Admin may read their own and that of
    people they may act on - never a Super Admin's, whose actions are what the
    Super-Admin-only audit log exists to protect. Password material is never
    included.
    """
    target = user_service.get_visible_user_or_404(db, actor, user_id)
    if actor.role != Role.SUPER_ADMIN and target.id != actor.id:
        user_service.require_actionable(db, actor, target)
    items, total = user_service.user_activity(db, target, page=page, page_size=page_size)
    return Page[UserActivityItem](
        items=[UserActivityItem.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


# -------------------------------------------------------------- mutations
@router.post("/users", response_model=UserDetail, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserCreate, request: Request, actor: AdminUser, db: DbSession
) -> UserDetail:
    user = user_service.create_user(
        db,
        actor,
        name=payload.name,
        email=str(payload.email),
        username=payload.username,
        password=payload.password,
        role=str(payload.role),
        phone=payload.phone,
        title=payload.title,
        honorific=str(payload.honorific) if payload.honorific else None,
        manager_id=payload.manager_id,
        team_id=payload.team_id,
        must_change_password=payload.must_change_password,
        ip_address=client_ip(request),
    )
    db.commit()
    db.refresh(user)
    return _to_detail(db, actor, user)


@router.patch("/users/{user_id}", response_model=UserDetail)
def update_user(
    user_id: uuid.UUID,
    payload: UserUpdate,
    request: Request,
    actor: AdminUser,
    db: DbSession,
) -> UserDetail:
    target = user_service.get_visible_user_or_404(db, actor, user_id)
    # exclude_unset so "not mentioned" and "explicitly set to null" stay
    # distinguishable - clearing a manager is a real operation.
    changes = payload.model_dump(exclude_unset=True)
    user_service.update_user(db, actor, target, changes, ip_address=client_ip(request))
    db.commit()
    db.refresh(target)
    return _to_detail(db, actor, target)


@router.post("/users/{user_id}/reset-password", response_model=PasswordSetOut)
def reset_password(
    user_id: uuid.UUID,
    payload: ResetPasswordRequest,
    request: Request,
    actor: AdminUser,
    db: DbSession,
) -> PasswordSetOut:
    """Set somebody's password. The password is never returned.

    The new one is not echoed: whoever set it already has it, so sending it
    back would put a live credential in a response for no gain. The target's
    sessions end and any lockout clears. Success is only reported after the
    change is committed and read back from the database (the Super Admin can
    still view it later through GET /users/{id}/password).
    """
    target = user_service.get_visible_user_or_404(db, actor, user_id)
    user_service.reset_password(
        db,
        actor,
        target,
        payload.new_password,
        must_change=payload.must_change,
        ip_address=client_ip(request),
    )
    db.commit()
    user_service.confirm_password_saved(db, target.id, payload.new_password)
    return PasswordSetOut(
        message=(
            f"Saved. {target.name} must choose a new password after signing in with it."
            if payload.must_change
            else f"Saved. {target.name} can sign in with this password now."
        ),
        must_change_password=payload.must_change,
    )


class HandoverRow(BaseModel):
    table: str
    column: str
    rows: int


class DeletionPreview(BaseModel):
    """What deleting this person would hand over. Empty = nothing to move."""

    handover: list[HandoverRow]


@router.get("/users/{user_id}/deletion", response_model=DeletionPreview)
def deletion_preview(user_id: uuid.UUID, actor: SuperAdminUser, db: DbSession) -> DeletionPreview:
    target = user_service.get_visible_user_or_404(db, actor, user_id)
    return DeletionPreview(
        handover=[HandoverRow(**row) for row in user_service.handover_counts(db, target)]
    )


@router.delete("/users/{user_id}", response_model=Message)
def delete_user(
    user_id: uuid.UUID,
    request: Request,
    actor: SuperAdminUser,
    db: DbSession,
    # A query parameter rather than a body: DELETE bodies are optional in the
    # spec and several HTTP clients drop them silently.
    hand_over_to: uuid.UUID | None = Query(default=None),
) -> Message:
    """Delete an account. Super Admin only; the only way to remove somebody.

    Whatever they own (customers, leads, references, feedback work, direct
    reports) goes to `hand_over_to` first - required when there is anything
    to move, refused with a 409 listing it otherwise. History keeps their name.
    """
    target = user_service.get_visible_user_or_404(db, actor, user_id)
    name = target.name
    receiver = user_service.delete_user(
        db, actor, target, hand_over_to=hand_over_to, ip_address=client_ip(request)
    )
    db.commit()
    if receiver is None:
        return Message(message=f"{name} was deleted.")
    return Message(message=f"{name} was deleted. Their work now belongs to {receiver.name}.")


@router.get("/users/{user_id}/password", response_model=RevealedPassword)
def reveal_password(
    user_id: uuid.UUID, request: Request, actor: SuperAdminUser, db: DbSession
) -> RevealedPassword:
    """The person's current password. Super Admin only, one person at a time.

    Every reveal is audited (who looked at whose password, and when - never
    the password itself). `password` is null when no readable copy exists:
    the password predates the feature, or PASSWORD_VIEW_KEY is not set.
    """
    target = user_service.get_visible_user_or_404(db, actor, user_id)
    password = user_service.reveal_password(
        db, actor, target, ip_address=client_ip(request)
    )
    db.commit()
    return RevealedPassword(password=password)


@router.post("/users/{user_id}/unlock", response_model=UserDetail)
def unlock_user(
    user_id: uuid.UUID, request: Request, actor: AdminUser, db: DbSession
) -> UserDetail:
    """Clear a sign-in lockout and the failed-attempt counter."""
    target = user_service.get_visible_user_or_404(db, actor, user_id)
    user_service.unlock_user(db, actor, target, ip_address=client_ip(request))
    db.commit()
    db.refresh(target)
    return _to_detail(db, actor, target)


# ----------------------------------------------------------- self-service
@router.patch("/me", response_model=UserOut)
def update_me(
    payload: SelfUpdate, request: Request, user: CurrentUser, db: DbSession
) -> UserOut:
    """Name and phone only. Role, manager and active status are not settable
    here by anyone, including a SUPER_ADMIN."""
    user_service.update_self(
        db, user, payload.model_dump(exclude_unset=True), ip_address=client_ip(request)
    )
    db.commit()
    db.refresh(user)
    out = UserOut.model_validate(user)
    out.gp3_code = gp3.codes_for(db, [user]).get(user.id)
    return out


# --------------------------------------------------------------- lookups
@router.get("/teams", response_model=list[TeamOut])
def list_teams(_: CurrentUser, db: DbSession) -> list[TeamOut]:
    rows = (
        db.execute(
            select(Team).where(Team.is_active.is_(True)).order_by(Team.sort_order, Team.name)
        )
        .scalars()
        .all()
    )
    return [TeamOut.model_validate(t) for t in rows]


@router.get("/departments", response_model=list[DepartmentOut])
def list_departments(_: CurrentUser, db: DbSession) -> list[DepartmentOut]:
    rows = (
        db.execute(
            select(Department)
            .where(Department.is_active.is_(True))
            .order_by(Department.sort_order, Department.name)
        )
        .scalars()
        .all()
    )
    return [DepartmentOut.model_validate(d) for d in rows]

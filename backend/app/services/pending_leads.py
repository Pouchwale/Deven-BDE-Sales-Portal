"""Pending Leads: the holding account for an inactive person's work.

When somebody stops working here their account is made inactive, not deleted,
and their leads go to one holding account. The Super Admin hands them out from
there (the "Pending leads" tab).

A lead never moves alone. The SAP customer behind it, that customer's invoice
lines, the references recorded against either, and the feedback requests all
follow it, both on the way in and on the way out - otherwise the lead would
have one owner and its customer another, and nothing on any screen could bring
them back together.

Nobody signs in as Pending Leads: it has no known password, and sign-in
refuses it by id (app/api/auth.py) even if one is ever set.

A real person can be chosen to hold these leads instead (`set_holder`).
From then on an inactive person's leads go straight to them, the Pending
leads tab lists the leads they hold, and the empty Pending Leads account
is retired.
"""
from __future__ import annotations

import secrets
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.core.authority import ALL
from app.core.constants import (
    PENDING_LEADS_USER_ID,
    AuditAction,
    EntityType,
    ErrorCode,
    LeadActivityType,
    NotificationType,
    Role,
)
from app.core.errors import conflict, forbidden, invalid
from app.core.security import hash_password
from app.core.sessions import RevokeReason, revoke_user_sessions
from app.db.base import utcnow
from app.models.customer import Customer, InvoiceLine
from app.models.feedback import FeedbackRequest
from app.models.lead import Lead, LeadActivity
from app.models.org import User
from app.models.post_sale import PostSaleRecord
from app.models.reference import CustomerReference
from app.models.system import AppSetting
from app.services import audit, notifications
from app.services import leads as lead_service
from app.services.sap_import import SAP_LEAD_REF_PREFIX

ACCOUNT_NAME = "Pending Leads"
ACCOUNT_USERNAME = "pending.leads"
#: `.invalid` can never be a real mailbox (RFC 2606).
ACCOUNT_EMAIL = "pending.leads@portal.invalid"


def get_account(db: Session) -> User | None:
    return db.get(User, PENDING_LEADS_USER_ID)


def ensure_account(db: Session, *, actor_id: uuid.UUID | None = None) -> User:
    """The holding account, created the first time it is needed."""
    account = get_account(db)
    if account is not None:
        if not account.is_active:
            raise conflict("The Pending Leads account is inactive, so it cannot hold work.")
        return account

    clash = db.execute(
        select(User.name).where(
            or_(User.username == ACCOUNT_USERNAME, User.email == ACCOUNT_EMAIL)
        )
    ).scalar()
    if clash is not None:
        raise conflict(f"{clash} already uses the Pending Leads username or email.")

    account = User(
        id=PENDING_LEADS_USER_ID,
        name=ACCOUNT_NAME,
        email=ACCOUNT_EMAIL,
        username=ACCOUNT_USERNAME,
        title="Holds inactive people's leads",
        role=str(Role.BDE),
        # A real hash of a value nobody has ever seen. No readable copy is
        # kept either, so there is nothing for the password reveal to show.
        hashed_password=hash_password(secrets.token_urlsafe(32)),
        password_encrypted=None,
        is_active=True,
    )
    db.add(account)
    db.flush()
    audit.record(
        db,
        actor_id=actor_id,
        action=AuditAction.USER_CREATED,
        entity_type=EntityType.USER,
        entity_id=account.id,
        after={"name": account.name, "username": account.username, "role": account.role},
    )
    return account


# ------------------------------------------------------------ what moves
@dataclass
class Holdings:
    """One set of leads and everything that has to travel with them."""

    leads: list[Lead] = field(default_factory=list)
    customer_ids: set[uuid.UUID] = field(default_factory=set)
    invoice_line_ids: set[uuid.UUID] = field(default_factory=set)
    reference_ids: set[uuid.UUID] = field(default_factory=set)
    feedback_request_ids: set[uuid.UUID] = field(default_factory=set)

    def counts(self) -> dict[str, int]:
        return {
            "leads": len(self.leads),
            "customers": len(self.customer_ids),
            "invoice_lines": len(self.invoice_line_ids),
            "references": len(self.reference_ids),
            "feedback_requests": len(self.feedback_request_ids),
        }

    def audit_ids(self) -> dict[str, list[str]]:
        """Every row moved, by id, so a move can be traced or put back."""
        return {
            "leads": sorted(str(lead.id) for lead in self.leads),
            "customers": sorted(map(str, self.customer_ids)),
            "invoice_lines": sorted(map(str, self.invoice_line_ids)),
            "references": sorted(map(str, self.reference_ids)),
            "feedback_requests": sorted(map(str, self.feedback_request_ids)),
        }


def _collect(db: Session, leads: list[Lead], holder_id: uuid.UUID) -> Holdings:
    """What travels with `leads`, limited to rows `holder_id` owns.

    The limit matters: a reference somebody else recorded against the same
    account is theirs, and stays theirs.
    """
    found = Holdings(leads=leads)
    if not leads:
        return found
    lead_ids = [lead.id for lead in leads]

    refs = db.execute(
        select(PostSaleRecord.external_ref).where(
            PostSaleRecord.lead_id.in_(lead_ids),
            PostSaleRecord.external_ref.startswith(SAP_LEAD_REF_PREFIX),
        )
    ).scalars()
    sap_codes = [ref.removeprefix(SAP_LEAD_REF_PREFIX) for ref in refs]
    linked = set(
        db.execute(select(Customer.id).where(Customer.sap_code.in_(sap_codes))).scalars()
    )

    def ids(column, *where) -> set[uuid.UUID]:  # noqa: ANN001
        return set(db.execute(select(column).where(*where)).scalars())

    found.customer_ids = ids(
        Customer.id, Customer.id.in_(linked), Customer.owner_user_id == holder_id
    )
    found.invoice_line_ids = ids(
        InvoiceLine.id,
        InvoiceLine.customer_id.in_(linked),
        InvoiceLine.owner_user_id == holder_id,
    )
    found.reference_ids = ids(
        CustomerReference.id,
        or_(
            CustomerReference.lead_id.in_(lead_ids),
            CustomerReference.customer_id.in_(linked),
        ),
        CustomerReference.requested_by_user_id == holder_id,
    )
    found.feedback_request_ids = ids(
        FeedbackRequest.id,
        or_(
            FeedbackRequest.lead_id.in_(lead_ids),
            FeedbackRequest.customer_id.in_(linked),
        ),
        FeedbackRequest.owner_user_id == holder_id,
    )
    return found


def _move(
    db: Session,
    holdings: Holdings,
    to: User,
    *,
    actor_id: uuid.UUID | None,
    remark: str,
) -> None:
    now = utcnow()
    for lead in holdings.leads:
        lead.assigned_to_user_id = to.id
        lead.assigned_at = now
        if actor_id is not None:
            lead.assigned_by_user_id = actor_id
        lead.activities.append(
            LeadActivity(
                actor_user_id=actor_id,
                activity_type=LeadActivityType.REASSIGNED,
                remark=remark,
            )
        )
    for model, column, row_ids in (
        (Customer, "owner_user_id", holdings.customer_ids),
        (InvoiceLine, "owner_user_id", holdings.invoice_line_ids),
        (CustomerReference, "requested_by_user_id", holdings.reference_ids),
        (FeedbackRequest, "owner_user_id", holdings.feedback_request_ids),
    ):
        if row_ids:
            db.execute(
                update(model)
                .where(model.id.in_(row_ids))
                .values({column: to.id})
                .execution_options(synchronize_session="fetch")
            )
    db.flush()


# ------------------------------------------------------------ the holder
#: app_settings key naming the person who holds leads from people who leave.
#: Not set: the Pending Leads account holds them. Not one of the editable
#: settings, so no settings screen lists it.
HOLDER_KEY = "internal.leads_holder"


def holder_id(db: Session) -> uuid.UUID:
    """Who receives an inactive person's leads: the chosen person while they
    are active, otherwise the Pending Leads account."""
    row = db.get(AppSetting, HOLDER_KEY)
    if row is not None and row.value:
        chosen = db.get(User, uuid.UUID(row.value))
        if chosen is not None and chosen.is_active:
            return chosen.id
    return PENDING_LEADS_USER_ID


def holder(db: Session, *, actor_id: uuid.UUID | None = None) -> User:
    chosen = holder_id(db)
    if chosen == PENDING_LEADS_USER_ID:
        return ensure_account(db, actor_id=actor_id)
    return db.get(User, chosen)


def set_holder(db: Session, person: User, *, actor_id: uuid.UUID | None = None) -> Holdings:
    """Make `person` the one who holds leads from people who leave. Caller commits.

    Everything the current holder holds moves to them, customers and all. If
    that was the Pending Leads account, it is then empty and made inactive:
    nobody needs it any more. Safe to repeat.
    """
    if not person.is_active:
        raise invalid(f"{person.name} is inactive, so cannot hold leads.")
    if person.role == Role.SUPER_ADMIN or person.id == PENDING_LEADS_USER_ID:
        raise invalid("Choose a person to hold the leads.")
    previous = holder_id(db)
    holdings = Holdings()
    if previous != person.id:
        leads = list(
            db.execute(
                select(Lead).where(Lead.assigned_to_user_id == previous).order_by(Lead.id)
            ).scalars()
        )
        holdings = _collect(db, leads, previous)
        owned = set(
            db.execute(select(Customer.id).where(Customer.owner_user_id == previous)).scalars()
        )
        if owned - holdings.customer_ids:
            raise conflict(
                "The current holder owns customers with no lead to move with them, "
                "so nothing was changed."
            )
        previous_name = db.get(User, previous).name if db.get(User, previous) else ACCOUNT_NAME
        if leads:
            _move(
                db,
                holdings,
                person,
                actor_id=actor_id,
                remark=(
                    f"Moved from {previous_name} to {person.name}, who now holds "
                    "the leads of people who have left."
                ),
            )
    row = db.get(AppSetting, HOLDER_KEY)
    if row is None:
        db.add(
            AppSetting(
                key=HOLDER_KEY,
                value=str(person.id),
                value_type="str",
                description="Internal: who holds the leads of people who have left.",
            )
        )
    else:
        row.value = str(person.id)

    account = get_account(db)
    retired = False
    if account is not None and account.is_active:
        db.flush()
        if not db.execute(
            select(Lead.id).where(Lead.assigned_to_user_id == account.id).limit(1)
        ).first():
            account.is_active = False
            account.deactivated_at = utcnow()
            retired = True
    audit.record(
        db,
        actor_id=actor_id,
        action=AuditAction.USER_UPDATED,
        entity_type=EntityType.USER,
        entity_id=person.id,
        before={"holds_leads_of_people_who_left": False},
        after={
            "holds_leads_of_people_who_left": True,
            "moved": holdings.audit_ids() if holdings.leads else None,
            "pending_leads_account_retired": retired,
        },
    )
    db.flush()
    return holdings


# ----------------------------------------------------- person -> holding
def plan_deactivation(db: Session, person: User) -> Holdings:
    """What making `person` inactive would move. Reads only.

    Refuses anything that would strand work or break the portal, so a preview
    that succeeds is a change that can be made.
    """
    if person.id == PENDING_LEADS_USER_ID:
        raise invalid("Pending Leads itself cannot be made inactive this way.")
    if person.id == holder_id(db):
        raise invalid(
            f"{person.name} holds the leads of people who have left. Choose "
            "somebody else to hold them first."
        )
    if person.role == Role.SUPER_ADMIN:
        raise invalid("A Super Admin cannot be made inactive this way.")
    reports = list(
        db.execute(
            select(User.name).where(User.manager_id == person.id, User.is_active.is_(True))
        ).scalars()
    )
    if reports:
        raise conflict(
            f"{person.name} still manages {', '.join(sorted(reports))}. "
            "Give them another manager first."
        )

    leads = list(
        db.execute(
            select(Lead).where(Lead.assigned_to_user_id == person.id).order_by(Lead.id)
        ).scalars()
    )
    holdings = _collect(db, leads, person.id)
    owned = set(
        db.execute(select(Customer.id).where(Customer.owner_user_id == person.id)).scalars()
    )
    stranded = owned - holdings.customer_ids
    if stranded:
        raise conflict(
            f"{person.name} owns {len(stranded)} customer(s) with no lead of theirs. "
            "Those could not be handed out from the Pending leads tab, so nothing "
            "was changed."
        )
    return holdings


def deactivate(
    db: Session, person: User, *, actor_id: uuid.UUID | None = None
) -> Holdings:
    """Make one person inactive and park their work. Caller commits.

    Safe to repeat: somebody already inactive who holds nothing is unchanged.
    """
    holdings = plan_deactivation(db, person)
    if not person.is_active and not holdings.leads:
        return holdings
    target_name = None
    if holdings.leads:
        target = holder(db, actor_id=actor_id)
        target_name = target.name
        _move(
            db,
            holdings,
            target,
            actor_id=actor_id,
            remark=(
                f"Moved from {person.name} to {target.name}: "
                f"{person.name}'s account was made inactive."
            ),
        )
    was_active = person.is_active
    person.is_active = False
    if was_active or person.deactivated_at is None:
        person.deactivated_at = utcnow()
    ended = revoke_user_sessions(db, person.id, RevokeReason.DEACTIVATED)
    audit.record(
        db,
        actor_id=actor_id,
        action=AuditAction.USER_DEACTIVATED,
        entity_type=EntityType.USER,
        entity_id=person.id,
        before={"is_active": was_active},
        after={
            "is_active": False,
            "sessions_ended": ended,
            "moved_to": target_name,
            "moved": holdings.audit_ids() if holdings.leads else None,
        },
    )
    db.flush()
    return holdings


# ----------------------------------------------------- holding -> person
def list_pending(
    db: Session, *, search: str | None = None, page: int = 1, page_size: int = 25
) -> tuple[list[Lead], int]:
    return lead_service.list_leads(
        db,
        ALL,
        assigned_to=holder_id(db),
        search=search,
        page=page,
        page_size=page_size,
    )


def assign(
    db: Session,
    actor: User,
    lead_ids: Iterable[uuid.UUID],
    to_user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
) -> tuple[User, Holdings]:
    """Hand leads out of Pending Leads. Super Admin only. Caller commits.

    All or nothing: if any one of them has already gone to somebody, none
    move, so nobody's lead is taken back by a page left open.
    """
    if actor.role != Role.SUPER_ADMIN:
        raise forbidden("Only a Super Admin can assign pending leads.", ErrorCode.FORBIDDEN)
    wanted = set(lead_ids)
    if not wanted:
        raise invalid("Choose at least one lead.", field="lead_ids")
    held_by = holder_id(db)
    held_name = db.get(User, held_by).name if db.get(User, held_by) else ACCOUNT_NAME
    if to_user_id in (PENDING_LEADS_USER_ID, held_by):
        raise invalid("Choose a person to assign these leads to.", field="to_user_id")
    receiver = lead_service._require_assignable(db, actor, to_user_id)

    # Locked, so two assignments of the same lead cannot both succeed.
    leads = list(
        db.execute(
            select(Lead)
            .where(Lead.id.in_(wanted), Lead.assigned_to_user_id == held_by)
            .order_by(Lead.id)
            .with_for_update()
        ).scalars()
    )
    if len(leads) != len(wanted):
        raise conflict(
            "Some of these leads are no longer pending. Refresh the list and try again.",
            ErrorCode.CONFLICT,
        )

    holdings = _collect(db, leads, held_by)
    _move(
        db,
        holdings,
        receiver,
        actor_id=actor.id,
        remark=f"Assigned from {held_name} to {receiver.name} by {actor.name}.",
    )

    only = leads[0] if len(leads) == 1 else None
    notifications.create(
        db,
        user_id=receiver.id,
        type=NotificationType.LEAD_ASSIGNED,
        title=(
            f"Lead assigned to you: {only.name}"
            if only
            else f"{len(leads)} leads assigned to you"
        ),
        body=f"{actor.name} assigned {'it' if only else 'them'} to you from {held_name}.",
        entity_type=EntityType.LEAD if only else None,
        entity_id=only.id if only else None,
    )
    for lead in leads:
        audit.record(
            db,
            actor_id=actor.id,
            action=AuditAction.LEAD_REASSIGNED,
            entity_type=EntityType.LEAD,
            entity_id=lead.id,
            before={"assigned_to_user_id": held_by},
            after={"assigned_to_user_id": receiver.id},
            ip_address=ip_address,
        )
    audit.record(
        db,
        actor_id=actor.id,
        action=AuditAction.LEAD_ASSIGNED,
        entity_type=EntityType.USER,
        entity_id=receiver.id,
        before={"held_by": held_name},
        after={"moved": holdings.audit_ids()},
        ip_address=ip_address,
    )
    db.flush()
    return receiver, holdings

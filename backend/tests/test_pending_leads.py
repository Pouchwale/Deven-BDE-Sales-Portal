"""Pending Leads: an inactive person's work, parked and then handed out.

The whole journey: a SAP customer owned by Parag, Parag made inactive, the
work held by an account nobody can open, and a Super Admin giving it to
somebody else - with the customer, invoices and references following the lead
each time, and a later SAP import leaving the result alone.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

from app.core import password_vault
from app.core.constants import PENDING_LEADS_USER_ID, AuditAction
from app.core.errors import ApiError
from app.models.customer import Customer, InvoiceLine
from app.models.lead import Lead
from app.models.org import User
from app.models.reference import CustomerReference
from app.models.system import AuditEvent, Notification
from app.seeds import deactivate_users
from app.services import pending_leads
from app.services.customer_source import FileCustomerSource
from app.services.sap_import import import_source
from tests.conftest import SEED_PASSWORD, sign_in, super_admin_headers

HEADER = "Customer Code,Customer Name,Mobile,Email,FGPO Code,Invoice Date,Sales Person\n"
CODES = ("C9501", "C9502")


def _import(db, tmp_path, rows: str) -> None:
    export = tmp_path / f"{uuid.uuid4().hex}.csv"
    export.write_text(HEADER + rows, encoding="utf-8")
    import_source(db, FileCustomerSource(export), link_leads=True)
    db.flush()


def _rows(person: str) -> str:
    return "".join(
        f"{code},PENDING CO {code},90000095{n:02d},,FG{code},2026-08-01,{person}\n"
        for n, code in enumerate(CODES, start=1)
    )


def _customers(db) -> list[Customer]:
    return list(
        db.execute(
            select(Customer).where(Customer.sap_code.in_(CODES)).order_by(Customer.sap_code)
        ).scalars()
    )


def _leads(db) -> list[Lead]:
    return list(
        db.execute(
            select(Lead).where(Lead.name.startswith("PENDING CO ")).order_by(Lead.name)
        ).scalars()
    )


@pytest.fixture
def parag(db, users, tmp_path) -> User:
    """Parag, owning exactly two SAP accounts; the first gave a reference."""
    person = users["Parag Sharma"]
    for customer in db.execute(
        select(Customer).where(Customer.owner_user_id == person.id)
    ).scalars():
        customer.owner_user_id = None
    _import(db, tmp_path, _rows("Parag Sharma"))
    first = _customers(db)[0]
    db.add(
        CustomerReference(
            customer_id=first.id,
            requested_by_user_id=person.id,
            outcome="YES",
            asked_on=first.first_invoice_date,
            referred_name="A Friend",
            referred_mobile="9000009599",
        )
    )
    db.commit()
    assert [lead.assigned_to_user_id for lead in _leads(db)] == [person.id, person.id]
    return person


def _owners(db) -> dict[str, set]:
    """Who owns each kind of record for the two accounts."""
    db.expire_all()
    ids = [customer.id for customer in _customers(db)]

    def column(col, where) -> set:
        return set(db.execute(select(col).where(where)).scalars())

    return {
        "leads": {lead.assigned_to_user_id for lead in _leads(db)},
        "customers": {customer.owner_user_id for customer in _customers(db)},
        "lines": column(InvoiceLine.owner_user_id, InvoiceLine.customer_id.in_(ids)),
        "references": column(
            CustomerReference.requested_by_user_id, CustomerReference.customer_id.in_(ids)
        ),
    }


def _all_owned_by(user_id) -> dict[str, set]:
    return {key: {user_id} for key in ("leads", "customers", "lines", "references")}


# --------------------------------------------------------- into holding
def test_making_someone_inactive_parks_their_work(client, db, parag) -> None:
    token = sign_in(client, parag)
    assert client.get("/api/auth/me", headers=token).status_code == 200

    pending_leads.deactivate(db, parag)
    db.commit()

    assert _owners(db) == _all_owned_by(PENDING_LEADS_USER_ID)
    assert parag.is_active is False and parag.deactivated_at is not None
    # Signed out at once, and cannot sign back in.
    assert client.get("/api/auth/me", headers=token).status_code == 401
    login = client.post(
        "/api/auth/login", json={"email": parag.email, "password": SEED_PASSWORD}
    )
    assert login.status_code == 401
    # The lead says where it came from, and the audit names every row moved.
    assert "Moved from Parag Sharma to Pending Leads" in _leads(db)[0].activities[-1].remark
    event = db.execute(
        select(AuditEvent).where(
            AuditEvent.action == AuditAction.USER_DEACTIVATED,
            AuditEvent.entity_id == parag.id,
        )
    ).scalar_one()
    assert {key: len(ids) for key, ids in event.after["moved"].items()} == {
        "leads": 2,
        "customers": 2,
        "invoice_lines": 2,
        "references": 1,
        "feedback_requests": 0,
    }


def test_repeating_it_changes_nothing(db, parag) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    stamped = parag.deactivated_at
    events = db.scalar(select(func.count(AuditEvent.id)))

    assert pending_leads.deactivate(db, parag).leads == []
    db.commit()
    assert parag.deactivated_at == stamped
    assert db.scalar(select(func.count(AuditEvent.id))) == events


def test_somebody_with_no_work_creates_no_holding_account(db, users) -> None:
    kevin = users["Kevin"]
    assert pending_leads.plan_deactivation(db, kevin).leads == []
    pending_leads.deactivate(db, kevin)
    assert kevin.is_active is False
    assert pending_leads.get_account(db) is None


def test_a_manager_with_people_is_refused(db, users) -> None:
    with pytest.raises(ApiError, match="still manages"):
        pending_leads.deactivate(db, users["Shailesh Prajapati"])
    assert users["Shailesh Prajapati"].is_active is True


def test_a_super_admin_is_refused(db) -> None:
    owner = db.execute(select(User).where(User.role == "SUPER_ADMIN")).scalars().first()
    with pytest.raises(ApiError, match="Super Admin"):
        pending_leads.deactivate(db, owner)


def test_a_customer_with_no_lead_is_refused_not_stranded(db, users, parag) -> None:
    _leads(db)[1].assigned_to_user_id = users["Muskan Makhija"].id
    db.commit()
    with pytest.raises(ApiError, match="no lead of theirs"):
        pending_leads.deactivate(db, parag)
    db.rollback()
    assert parag.is_active is True


def test_a_reference_somebody_else_took_stays_theirs(db, users, parag) -> None:
    muskan = users["Muskan Makhija"]
    second = _customers(db)[1]
    db.add(
        CustomerReference(
            customer_id=second.id,
            requested_by_user_id=muskan.id,
            outcome="NOT_SHARED",
            asked_on=second.first_invoice_date,
        )
    )
    db.commit()
    pending_leads.deactivate(db, parag)
    db.commit()
    assert _owners(db)["references"] == {PENDING_LEADS_USER_ID, muskan.id}


# ------------------------------------------------- the holding account
def test_nobody_can_sign_in_as_pending_leads(client, db, parag) -> None:
    pending_leads.deactivate(db, parag)
    account = pending_leads.get_account(db)
    assert account.name == "Pending Leads" and account.is_active
    assert account.password_encrypted is None

    # Even a password somebody sets and knows does not open it.
    password_vault.set_password(account, SEED_PASSWORD)
    db.commit()
    for name in (account.username, account.email, "Pending Leads"):
        response = client.post(
            "/api/auth/login", json={"email": name, "password": SEED_PASSWORD}
        )
        assert response.status_code == 401, name


def test_renaming_the_account_does_not_lose_it(db, parag) -> None:
    pending_leads.ensure_account(db)
    account = pending_leads.get_account(db)
    account.name, account.username = "Leads To Share", "leads.to.share"
    db.flush()
    pending_leads.deactivate(db, parag)
    assert pending_leads.ensure_account(db).id == PENDING_LEADS_USER_ID
    assert _owners(db)["leads"] == {PENDING_LEADS_USER_ID}


# ------------------------------------------------------- out of holding
def test_the_super_admin_hands_the_work_to_somebody(client, db, users, parag) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    headers = super_admin_headers(client)
    urvish = users["Urvish"] if "Urvish" in users else users["Muskan Makhija"]

    page = client.get("/api/leads/pending", headers=headers)
    assert page.status_code == 200, page.text
    assert page.json()["total"] == 2
    assert {row["assigned_to_name"] for row in page.json()["items"]} == {"Pending Leads"}

    response = client.post(
        "/api/leads/pending/assign",
        headers=headers,
        json={
            "lead_ids": [row["id"] for row in page.json()["items"]],
            "to_user_id": str(urvish.id),
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["message"] == f"{urvish.name} now has 2 leads."

    assert _owners(db) == _all_owned_by(urvish.id)
    assert client.get("/api/leads/pending", headers=headers).json()["total"] == 0
    # One message for the batch, not one per lead.
    notes = db.execute(
        select(Notification).where(
            Notification.user_id == urvish.id, Notification.title.contains("2 leads")
        )
    ).scalars().all()
    assert len(notes) == 1
    assert "Assigned from Pending Leads" in _leads(db)[0].activities[-1].remark


def test_one_lead_at_a_time_leaves_the_rest_pending(client, db, users, parag) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    muskan = users["Muskan Makhija"]
    first = _leads(db)[0]
    response = client.post(
        "/api/leads/pending/assign",
        headers=super_admin_headers(client),
        json={"lead_ids": [str(first.id)], "to_user_id": str(muskan.id)},
    )
    assert response.status_code == 200, response.text
    db.expire_all()
    assert [c.owner_user_id for c in _customers(db)] == [muskan.id, PENDING_LEADS_USER_ID]


def test_a_stale_page_moves_nothing(client, db, users, parag) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    headers = super_admin_headers(client)
    first, second = _leads(db)
    muskan, parth = users["Muskan Makhija"], users["Parth Fulvani"]

    def assign(lead_ids, to):
        return client.post(
            "/api/leads/pending/assign",
            headers=headers,
            json={"lead_ids": [str(x) for x in lead_ids], "to_user_id": str(to.id)},
        )

    assert assign([first.id], muskan).status_code == 200
    assert assign([first.id, second.id], parth).status_code == 409
    db.expire_all()
    assert db.get(Lead, first.id).assigned_to_user_id == muskan.id
    assert db.get(Lead, second.id).assigned_to_user_id == PENDING_LEADS_USER_ID


def test_only_a_super_admin_may_see_or_assign_them(client, db, users, parag) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    body = {
        "lead_ids": [str(_leads(db)[0].id)],
        "to_user_id": str(users["Muskan Makhija"].id),
    }
    for name in ("Shail Patel", "Shailesh Prajapati", "Parth Fulvani"):
        headers = sign_in(client, users[name])
        assert client.get("/api/leads/pending", headers=headers).status_code == 403, name
        response = client.post("/api/leads/pending/assign", headers=headers, json=body)
        assert response.status_code == 403, name
    assert _owners(db) == _all_owned_by(PENDING_LEADS_USER_ID)


def test_the_ordinary_edit_cannot_split_a_lead_from_its_customer(
    client, db, users, parag
) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    for headers in (super_admin_headers(client), sign_in(client, users["Shail Patel"])):
        response = client.patch(
            f"/api/leads/{_leads(db)[0].id}",
            headers=headers,
            json={"assigned_to_user_id": str(users["Muskan Makhija"].id)},
        )
        assert response.status_code == 409, response.text
    assert _owners(db) == _all_owned_by(PENDING_LEADS_USER_ID)


def test_an_inactive_person_or_holding_cannot_receive_them(client, db, users, parag) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    for target in (parag.id, PENDING_LEADS_USER_ID):
        response = client.post(
            "/api/leads/pending/assign",
            headers=super_admin_headers(client),
            json={"lead_ids": [str(_leads(db)[0].id)], "to_user_id": str(target)},
        )
        assert response.status_code in (400, 422), response.text
    assert _owners(db) == _all_owned_by(PENDING_LEADS_USER_ID)


# ---------------------------------------------------------- SAP imports
def test_the_next_sap_import_undoes_neither_step(client, db, users, parag, tmp_path) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    _import(db, tmp_path, _rows("Parag Sharma"))
    assert _owners(db) == _all_owned_by(PENDING_LEADS_USER_ID)

    muskan = users["Muskan Makhija"]
    response = client.post(
        "/api/leads/pending/assign",
        headers=super_admin_headers(client),
        json={
            "lead_ids": [str(lead.id) for lead in _leads(db)],
            "to_user_id": str(muskan.id),
        },
    )
    assert response.status_code == 200, response.text
    _import(db, tmp_path, _rows("Parag Sharma"))
    assert _owners(db) == _all_owned_by(muskan.id)


def _import_one(db, tmp_path, code: str, person: str) -> Customer:
    _import(db, tmp_path, f"{code},NEW {code},,,FG{code},2026-09-01,{person}\n")
    db.expire_all()
    return db.execute(select(Customer).where(Customer.sap_code == code)).scalar_one()


def test_a_new_customer_of_an_inactive_person_goes_to_pending(
    client, db, users, parag, tmp_path
) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    # Matched the way every name is: not by capitals or spacing.
    customer = _import_one(db, tmp_path, "C9601", "PARAG  sharma")
    db.commit()
    assert customer.owner_user_id == PENDING_LEADS_USER_ID
    lead = db.execute(select(Lead).where(Lead.name == "NEW C9601")).scalar_one()
    assert lead.assigned_to_user_id == PENDING_LEADS_USER_ID
    headers = super_admin_headers(client)
    assert client.get("/api/leads/pending", headers=headers).json()["total"] == 3

    # And it can be handed out, customer and all.
    muskan = users["Muskan Makhija"]
    response = client.post(
        "/api/leads/pending/assign",
        headers=headers,
        json={"lead_ids": [str(lead.id)], "to_user_id": str(muskan.id)},
    )
    assert response.status_code == 200, response.text
    customer = _import_one(db, tmp_path, "C9601", "Parag Sharma")
    assert customer.owner_user_id == muskan.id


def test_every_other_sap_assignment_is_as_before(db, users, parag, tmp_path) -> None:
    pending_leads.deactivate(db, parag)
    db.commit()
    muskan = users["Muskan Makhija"]
    # An active person gets their customer; an unknown name or none, nobody.
    assert _import_one(db, tmp_path, "C9611", muskan.name).owner_user_id == muskan.id
    assert _import_one(db, tmp_path, "C9612", "No Such Person").owner_user_id is None
    assert _import_one(db, tmp_path, "C9613", "").owner_user_id is None
    # An existing customer is never taken off its owner, or given one.
    assert _import_one(db, tmp_path, "C9611", "Parag Sharma").owner_user_id == muskan.id
    assert _import_one(db, tmp_path, "C9612", "Parag Sharma").owner_user_id is None


def test_an_active_namesake_wins_over_an_inactive_one(
    db, users, parag, tmp_path
) -> None:
    pending_leads.deactivate(db, parag)
    namesake = users["Muskan Makhija"]
    namesake.name = "Parag Sharma"
    db.commit()
    assert _import_one(db, tmp_path, "C9621", "Parag Sharma").owner_user_id == namesake.id


# -------------------------------------------------------------- the CLI
def test_the_command_previews_without_changing_anything(db, parag, capsys) -> None:
    assert deactivate_users.preview(db, [parag.username, "kevin"]) == 2
    assert "2 leads, 2 customers, 2 invoice lines, 1 references" in capsys.readouterr().out
    assert _owners(db) == _all_owned_by(parag.id)
    assert parag.is_active is True and pending_leads.get_account(db) is None


def test_the_command_applies_only_what_was_previewed(db, users, parag) -> None:
    with pytest.raises(deactivate_users.Refused, match="expect-leads"):
        deactivate_users.apply(db, [parag.username, "kevin"], expect_leads=5)
    db.rollback()
    assert _owners(db) == _all_owned_by(parag.id)

    others = {
        user.id
        for user in db.execute(select(User)).scalars()
        if user.is_active and user.name not in ("Parag Sharma", "Kevin")
    }
    assert deactivate_users.apply(db, [parag.username, "kevin"], expect_leads=2) == 2
    db.commit()
    assert users["Kevin"].is_active is False
    still_active = {
        user.id for user in db.execute(select(User)).scalars() if user.is_active
    }
    # Everybody else is untouched; the only new account is the holding one.
    assert still_active == others | {PENDING_LEADS_USER_ID}


def test_an_unknown_username_stops_the_whole_command(db, parag) -> None:
    with pytest.raises(deactivate_users.Refused, match="no account"):
        deactivate_users.apply(db, [parag.username, "nobody.here"], expect_leads=2)
    assert parag.is_active is True

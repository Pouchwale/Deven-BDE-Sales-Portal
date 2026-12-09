"""A real person holds the leads of people who have left, instead of the
Pending Leads account; and that person's GP3 account is created from GP3.

Every GP3 record here is made up.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

from app.core.constants import PENDING_LEADS_USER_ID
from app.core.errors import ApiError
from app.models.customer import Customer, InvoiceLine
from app.models.lead import Lead
from app.models.org import User
from app.seeds import add_gp3_person, deactivate_users
from app.services import gp3, pending_leads
from app.services.customer_source import FileCustomerSource
from app.services.sap_import import import_source
from tests.conftest import sign_in, super_admin_headers

HEADER = "Customer Code,Customer Name,Mobile,Email,FGPO Code,Invoice Date,Sales Person\n"
HOLDER = {
    "id": 9001,
    "employeeCode": "T3.9001",
    "username": "holder.t",
    "fullName": "Holder Test Person",
    "email": "holder.t@example.invalid",
    "status": "active",
    "role": "user",
}


def _import(db, tmp_path, code: str, person: str) -> Customer:
    export = tmp_path / f"{uuid.uuid4().hex}.csv"
    export.write_text(HEADER + f"{code},HOLD CO {code},,,FG{code},2026-08-01,{person}\n", encoding="utf-8")
    import_source(db, FileCustomerSource(export), link_leads=True)
    db.flush()
    db.expire_all()
    return db.execute(select(Customer).where(Customer.sap_code == code)).scalar_one()


def _lead_for(db, code: str) -> Lead:
    return db.execute(select(Lead).where(Lead.name == f"HOLD CO {code}")).scalar_one()


@pytest.fixture
def parked(db, users, tmp_path) -> User:
    """Parag made inactive with two SAP accounts, now held by Pending Leads."""
    parag = users["Parag Sharma"]
    for customer in db.execute(select(Customer).where(Customer.owner_user_id == parag.id)).scalars():
        customer.owner_user_id = None
    for code in ("C9801", "C9802"):
        _import(db, tmp_path, code, "Parag Sharma")
    pending_leads.deactivate(db, parag)
    db.commit()
    assert pending_leads.holder_id(db) == PENDING_LEADS_USER_ID
    return parag


@pytest.fixture
def holder(db, parked) -> User:
    planned = add_gp3_person.plan(db, HOLDER, "ADMIN")
    person, moved = add_gp3_person.apply(db, planned, hold_leads=True)
    db.commit()
    assert moved == 2
    return person


def _owned(db, user_id) -> tuple[int, int, int]:
    def count(model, column) -> int:
        return db.scalar(select(func.count()).select_from(model).where(column == user_id))

    return (
        count(Lead, Lead.assigned_to_user_id),
        count(Customer, Customer.owner_user_id),
        count(InvoiceLine, InvoiceLine.owner_user_id),
    )


# --------------------------------------------------------- the new person
def test_the_person_is_created_from_gp3_and_linked(db, holder) -> None:
    assert (holder.name, holder.username, holder.role) == ("Holder Test Person", "holder.t", "ADMIN")
    assert holder.email == "holder.t@example.invalid"
    assert holder.password_encrypted is None and not holder.must_change_password
    link = gp3.get_link(db, holder.id)
    assert (link.employee_id, link.employee_code, link.username) == (9001, "T3.9001", "holder.t")


@pytest.mark.parametrize(
    "employee, role, reason",
    [
        ({**HOLDER, "status": "suspended"}, "ADMIN", "not active"),
        (HOLDER, "SUPER_ADMIN", "Choose one of"),
        ({**HOLDER, "username": "9 bad"}, "ADMIN", "cannot be used"),
        ({**HOLDER, "id": None}, "ADMIN", "usable id"),
    ],
)
def test_doubtful_details_are_refused(db, employee, role, reason) -> None:
    with pytest.raises(add_gp3_person.Refused, match=reason):
        if reason == "not active":
            add_gp3_person.find_employee([employee], employee["employeeCode"])
        add_gp3_person.plan(db, employee, role)


def test_the_same_person_cannot_be_created_twice(db, holder) -> None:
    with pytest.raises(add_gp3_person.Refused, match="already uses the username"):
        add_gp3_person.plan(db, HOLDER, "ADMIN")
    with pytest.raises(add_gp3_person.Refused, match="already linked"):
        add_gp3_person.plan(db, {**HOLDER, "username": "other.t"}, "ADMIN")


def test_an_email_already_in_use_falls_back(db, users) -> None:
    taken = users["Navya Rupawat"].email
    planned = add_gp3_person.plan(db, {**HOLDER, "email": taken}, "ADMIN")
    assert planned["email"] == "holder.t@pouchwale.com"


# ------------------------------------------------------- holding the leads
def test_everything_pending_moves_to_them_and_pending_leads_retires(db, holder) -> None:
    assert pending_leads.holder_id(db) == holder.id
    assert _owned(db, holder.id) == (2, 2, 2)
    assert _owned(db, PENDING_LEADS_USER_ID) == (0, 0, 0)
    assert pending_leads.get_account(db).is_active is False


def test_the_next_person_to_leave_goes_straight_to_them(db, users, holder, tmp_path) -> None:
    lovjeet = users["Lovjeet"] if "Lovjeet" in users else users["Muskan Makhija"]
    for customer in db.execute(select(Customer).where(Customer.owner_user_id == lovjeet.id)).scalars():
        customer.owner_user_id = None
    _import(db, tmp_path, "C9811", lovjeet.name)
    before = _owned(db, holder.id)
    holdings = deactivate_users.apply(db, [lovjeet.username], expect_leads=None or _owned(db, lovjeet.id)[0])
    db.commit()
    assert holdings >= 1
    assert _owned(db, holder.id)[0] == before[0] + holdings
    assert f"to {holder.name}" in _lead_for(db, "C9811").activities[-1].remark


def test_a_new_sap_customer_of_somebody_who_left_goes_to_them(db, holder, tmp_path) -> None:
    assert _import(db, tmp_path, "C9821", "Parag Sharma").owner_user_id == holder.id
    assert _lead_for(db, "C9821").assigned_to_user_id == holder.id


def test_the_super_admin_hands_them_out_from_the_pending_tab(client, db, users, holder) -> None:
    headers = super_admin_headers(client)
    page = client.get("/api/leads/pending", headers=headers).json()
    assert page["total"] == 2
    muskan = users["Muskan Makhija"]
    response = client.post(
        "/api/leads/pending/assign",
        headers=headers,
        json={"lead_ids": [row["id"] for row in page["items"]], "to_user_id": str(muskan.id)},
    )
    assert response.status_code == 200, response.text
    assert "from Holder Test Person" in _lead_for(db, "C9801").activities[-1].remark
    db.expire_all()
    assert _owned(db, holder.id) == (0, 0, 0)
    assert _owned(db, muskan.id)[1] >= 2


def test_their_leads_cannot_be_split_from_their_customers(client, db, users, holder) -> None:
    response = client.patch(
        f"/api/leads/{_lead_for(db, 'C9801').id}",
        headers=super_admin_headers(client),
        json={"assigned_to_user_id": str(users["Muskan Makhija"].id)},
    )
    assert response.status_code == 409, response.text


def test_the_holder_cannot_be_made_inactive_or_receive_from_themselves(client, db, holder) -> None:
    with pytest.raises(ApiError, match="holds the leads"):
        pending_leads.plan_deactivation(db, holder)
    response = client.post(
        "/api/leads/pending/assign",
        headers=super_admin_headers(client),
        json={"lead_ids": [str(_lead_for(db, "C9801").id)], "to_user_id": str(holder.id)},
    )
    assert response.status_code in (400, 422)


def test_setting_the_same_holder_again_changes_nothing(db, holder) -> None:
    assert pending_leads.set_holder(db, holder).leads == []
    assert _owned(db, holder.id) == (2, 2, 2)


def test_an_inactive_holder_falls_back_to_pending_leads(db, holder) -> None:
    holder.is_active = False
    db.flush()
    assert pending_leads.holder_id(db) == PENDING_LEADS_USER_ID


# ---------------------------------------------------------- the score card
def test_the_score_card_shows_the_holder_first_then_who_left(client, db, users, holder) -> None:
    rows = client.get("/api/dashboard", headers=sign_in(client, users["Shail Patel"])).json()["reports"]
    assert rows[0]["user_id"] == str(holder.id)
    assert rows[0]["holds_leads"] is True and rows[0]["reference_score"] == 0
    flags = [row["is_active"] for row in rows[1:]]
    assert flags == sorted(flags)  # every inactive row comes before every active one
    parag = next(row for row in rows if row["name"] == "Parag Sharma")
    assert parag["is_active"] is False and parag["holds_leads"] is False
    assert pending_leads.ACCOUNT_NAME not in [row["name"] for row in rows]
    assert sum(1 for row in rows if row["holds_leads"]) == 1


def test_a_manager_sees_their_own_leaver_faded_but_not_the_holder(client, users, holder) -> None:
    rows = client.get(
        "/api/dashboard", headers=sign_in(client, users["Shailesh Prajapati"])
    ).json()["reports"]
    names = {row["name"]: row for row in rows}
    assert names["Parag Sharma"]["is_active"] is False
    assert holder.name not in names

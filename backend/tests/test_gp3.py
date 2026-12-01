"""Sign-in through GP3, and linking accounts to it.

GP3 is always faked here: conftest blanks the real settings, and the fixture
replaces the one function that sends requests. Every person, ID and password
below is made up.
"""
from __future__ import annotations

import json
import uuid

import httpx
import pytest
from sqlalchemy import select

from app.core import password_vault
from app.core.config import settings
from app.core.constants import PENDING_LEADS_USER_ID
from app.models.customer import Customer
from app.models.org import User
from app.models.system import AppSetting, AuditEvent
from app.seeds import link_gp3
from app.services import feedback_ingest, gp3, pending_leads
from app.services.customer_source import FileCustomerSource
from app.services.sap_import import import_source
from tests.conftest import SEED_PASSWORD, auth, sign_in, super_admin_headers

GP3_PASSWORD = "Made-Up-Gp3-Pass-77"
API_KEY = "made-up-key"


def _employee(employee_id: int, code: str, username: str, name: str, status="active"):
    return {
        "id": employee_id,
        "employeeCode": code,
        "username": username,
        "fullName": name,
        "status": status,
        "role": "user",
    }


NAVYA = _employee(901, "T3.901", "navya.t", "Navya Test Rupawat")
PARAG = _employee(902, "T3.902", "parag.t", "Parag T. Sharma")
#: In GP3, but nobody in this portal.
STRANGER = _employee(903, "T3.903", "stranger.t", "Some Stranger")
EMPLOYEES = [NAVYA, PARAG, STRANGER]


class FakeGp3:
    """Stands in for GP3. `reply` overrides the next answers to a sign-in."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.reply = None

    def request(self, method, url, *, headers, timeout, json=None):  # noqa: A002, ANN001
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        if url.endswith("/employees"):
            return httpx.Response(200, json=EMPLOYEES)
        assert method == "POST" and url.endswith("/auth/login"), url
        if self.reply is not None:
            return self.reply()
        for person in EMPLOYEES:
            if (person["username"], GP3_PASSWORD) == (json["username"], json["password"]):
                return httpx.Response(200, json={"token": "gp3-token", "employee": person})
        return httpx.Response(401, json={"error": {"code": "bad_credentials"}})

    @property
    def logins(self) -> list[dict]:
        return [call["json"] for call in self.calls if call["url"].endswith("/auth/login")]


@pytest.fixture
def fake(monkeypatch) -> FakeGp3:
    stand_in = FakeGp3()
    monkeypatch.setattr(gp3.httpx, "request", stand_in.request)
    monkeypatch.setattr(gp3.time, "sleep", lambda _: None)
    monkeypatch.setattr(settings, "MASTER_URL", "https://gp3.example.invalid/api/v1")
    monkeypatch.setattr(settings, "MASTER_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "MASTER_APP_CODE", "TESTAPP")
    return stand_in


def _link(db, mapping: dict[str, str]) -> None:
    changes = link_gp3.plan(db, mapping, EMPLOYEES)
    link_gp3.apply(db, changes, expect=len(mapping))
    db.commit()


@pytest.fixture
def navya(db, users, fake) -> User:
    person = users["Navya Rupawat"]
    _link(db, {person.username: "T3.901"})
    return person


def _login(client, who: str, password: str = GP3_PASSWORD):
    return client.post("/api/auth/login", json={"email": who, "password": password})


def _last_failure(db) -> str:
    event = (
        db.execute(
            select(AuditEvent)
            .where(AuditEvent.action == "LOGIN_FAILED")
            .order_by(AuditEvent.created_at.desc())
        )
        .scalars()
        .first()
    )
    return event.after["reason"]


# --------------------------------------------------------------- safety
def test_the_suite_can_never_reach_the_real_gp3() -> None:
    assert not settings.gp3_configured


# -------------------------------------------------------------- sign-in
def test_a_linked_person_signs_in_with_their_gp3_details(client, db, navya, fake) -> None:
    response = _login(client, "navya.t")
    assert response.status_code == 200, response.text
    body = response.json()["user"]
    assert (body["name"], body["username"], body["gp3_code"]) == (
        "Navya Test Rupawat",
        "navya.t",
        "T3.901",
    )
    assert body["id"] == str(navya.id)
    assert "gp3-token" not in response.text

    call = fake.calls[-1]
    assert call["url"] == "https://gp3.example.invalid/api/v1/auth/login"
    assert call["headers"] == {"X-API-Key": API_KEY, "X-App-Code": "TESTAPP"}
    assert call["json"] == {"username": "navya.t", "password": GP3_PASSWORD}


def test_the_old_username_and_old_password_stop_working(client, navya) -> None:
    assert _login(client, "navya").status_code == 401
    assert _login(client, "navya.t", SEED_PASSWORD).status_code == 401


def test_the_gp3_password_is_kept_nowhere(client, db, navya, caplog) -> None:
    stored = (navya.hashed_password, navya.password_encrypted)
    assert _login(client, "navya.t").status_code == 200
    db.refresh(navya)
    assert (navya.hashed_password, navya.password_encrypted) == stored
    assert password_vault.decrypt(navya.password_encrypted) != GP3_PASSWORD
    for event in db.execute(select(AuditEvent)).scalars():
        assert GP3_PASSWORD not in json.dumps([event.before, event.after], default=str)
    assert GP3_PASSWORD not in caplog.text and API_KEY not in caplog.text


def test_a_gp3_employee_without_a_linked_account_cannot_get_in(
    client, db, navya, fake
) -> None:
    before = len(db.execute(select(User.id)).all())
    assert _login(client, "stranger.t").status_code == 401
    assert fake.logins == []  # their password was not even sent
    assert len(db.execute(select(User.id)).all()) == before


def test_people_who_are_not_linked_sign_in_as_before(client, users, navya, fake) -> None:
    assert _login(client, users["Muskan Makhija"].email, SEED_PASSWORD).status_code == 200
    assert super_admin_headers(client)
    assert fake.logins == []


def test_typing_the_email_or_full_name_still_checks_the_linked_person(
    client, navya, fake
) -> None:
    for name in (navya.email, "Navya Test Rupawat"):
        assert _login(client, name).status_code == 200, name
        assert fake.logins[-1]["username"] == "navya.t"


@pytest.mark.parametrize(
    "employee",
    [
        STRANGER,
        {**NAVYA, "id": 999},
        {**NAVYA, "employeeCode": "T3.999"},
        {**NAVYA, "employeeCode": None},
        {**NAVYA, "status": "suspended"},
        {},
        None,
        "navya.t",
    ],
)
def test_gp3_must_name_the_linked_active_employee(client, db, navya, fake, employee) -> None:
    fake.reply = lambda: httpx.Response(200, json={"token": "x", "employee": employee})
    assert _login(client, "navya.t").status_code == 401
    assert _last_failure(db) == "gp3_refused"


def test_wrong_passwords_still_lock_the_account(client, db, navya, fake) -> None:
    for _ in range(settings.LOGIN_LOCKOUT_THRESHOLD):
        assert _login(client, "navya.t", "wrong").status_code == 401
    db.refresh(navya)
    assert navya.locked_until is not None
    sent = len(fake.logins)
    assert _login(client, "navya.t").status_code in (401, 429)
    assert len(fake.logins) == sent  # locked: GP3 is not asked


@pytest.mark.parametrize(
    "status, body",
    [
        (401, {"error": {"code": "invalid_api_key"}}),
        (401, {"error": {"code": "app_code_mismatch"}}),
        (403, {"error": {"code": "scope_denied"}}),
        (400, {"error": {"code": "invalid_request"}}),
        (429, {"error": {"code": "rate_limited"}}),
        (500, {"error": {"code": "bad_credentials"}}),
        (302, {}),
        (200, {"error": {"code": "bad_credentials"}, "employee": NAVYA}),
        (200, []),
    ],
)
def test_a_gp3_problem_is_never_a_yes_or_a_wrong_password(
    client, db, navya, fake, status, body
) -> None:
    fake.reply = lambda: httpx.Response(status, json=body)
    response = _login(client, "navya.t")
    # Not 502, 503 or 504: the sign-in page resends the password on those.
    assert response.status_code == 424, response.text
    assert response.json()["error"]["code"] == "GP3_UNAVAILABLE"
    db.refresh(navya)
    assert (navya.failed_login_count or 0) == 0 and navya.locked_until is None
    assert _last_failure(db) == "gp3_unavailable"


def test_a_page_that_is_not_json_is_a_gp3_problem(client, navya, fake) -> None:
    fake.reply = lambda: httpx.Response(200, text="<html>Waking up</html>")
    assert _login(client, "navya.t").status_code == 424


def test_when_gp3_is_down_the_old_password_does_not_work(client, navya, fake) -> None:
    def down():
        raise httpx.ConnectError("down")

    fake.reply = down
    assert _login(client, "navya.t", SEED_PASSWORD).status_code == 424
    assert len(fake.logins) == gp3.CONNECT_ATTEMPTS  # nothing was sent, so retried


def test_a_request_that_reached_gp3_is_not_repeated(client, navya, fake) -> None:
    def slow():
        raise httpx.ReadTimeout(f"timed out sending {GP3_PASSWORD}")

    fake.reply = slow
    response = _login(client, "navya.t")
    assert response.status_code == 424 and GP3_PASSWORD not in response.text
    assert len(fake.logins) == 1


@pytest.mark.parametrize(
    "name, value",
    [
        ("MASTER_API_KEY", ""),
        ("MASTER_APP_CODE", " "),
        ("MASTER_URL", ""),
        ("MASTER_URL", "http://gp3.example.invalid/api/v1"),
    ],
)
def test_missing_or_unsafe_settings_send_nothing(
    client, navya, fake, monkeypatch, name, value
) -> None:
    monkeypatch.setattr(settings, name, value)
    assert _login(client, "navya.t").status_code == 424
    assert _login(client, "navya.t", SEED_PASSWORD).status_code == 424
    assert fake.logins == []


@pytest.mark.parametrize("code", ["app_not_allowed", "employee_suspended"])
def test_somebody_gp3_blocks_gets_the_ordinary_refusal(
    client, db, navya, fake, code
) -> None:
    fake.reply = lambda: httpx.Response(403, json={"error": {"code": code}})
    response = _login(client, "navya.t")
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Incorrect username or password."
    assert _last_failure(db) == "gp3_refused"


def test_an_inactive_persons_password_is_not_sent_to_gp3(client, db, navya, fake) -> None:
    navya.is_active = False
    db.commit()
    assert _login(client, "navya.t").status_code == 401
    assert fake.logins == []


def test_a_damaged_link_does_not_bring_the_old_password_back(db, navya) -> None:
    row = db.get(AppSetting, f"{gp3.KEY_PREFIX}{navya.id}")
    row.value = "{}"
    db.flush()
    with pytest.raises((KeyError, ValueError)):
        gp3.get_link(db, navya.id)


# -------------------------------------------------- managed in GP3 only
def test_password_and_name_cannot_be_changed_here(client, db, navya) -> None:
    owner = super_admin_headers(client)
    mine = auth(_session(client, "navya.t"))
    refused = [
        client.post(
            f"/api/users/{navya.id}/reset-password",
            headers=owner,
            json={
                "new_password": "Another-Pass-123",
                "confirm_password": "Another-Pass-123",
                "must_change": False,
            },
        ),
        client.get(f"/api/users/{navya.id}/password", headers=owner),
        client.patch(f"/api/users/{navya.id}", headers=owner, json={"name": "New Name"}),
        client.patch(f"/api/users/{navya.id}", headers=owner, json={"username": "newname"}),
        client.patch("/api/me", headers=mine, json={"name": "New Name"}),
        client.post(
            "/api/auth/change-password",
            headers=mine,
            json={
                "old_password": SEED_PASSWORD,
                "new_password": "Another-Pass-123",
                "confirm_password": "Another-Pass-123",
            },
        ),
    ]
    for response in refused:
        assert response.status_code == 409, (response.request.url, response.text)
        assert response.json()["error"]["code"] == "MANAGED_IN_GP3"
    db.refresh(navya)
    assert (navya.name, navya.username) == ("Navya Test Rupawat", "navya.t")


def _session(client, who: str) -> str:
    from tests.conftest import session_secret

    response = _login(client, who)
    assert response.status_code == 200, response.text
    return session_secret(response)


def test_everything_else_can_still_be_edited(client, db, navya) -> None:
    # The edit form sends the unchanged name too; that must not be refused.
    response = client.patch(
        f"/api/users/{navya.id}",
        headers=super_admin_headers(client),
        json={"name": "Navya Test Rupawat", "username": "navya.t", "title": "Lead"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["title"] == "Lead" and response.json()["gp3_code"] == "T3.901"


def test_the_user_list_shows_who_signs_in_with_gp3(client, navya) -> None:
    body = client.get(
        "/api/users", headers=super_admin_headers(client), params={"page_size": 200}
    ).json()
    codes = {row["username"]: row["gp3_code"] for row in body["items"]}
    assert codes["navya.t"] == "T3.901"
    assert [name for name, code in codes.items() if code] == ["navya.t"]


def test_health_says_only_whether_gp3_is_configured(client, fake) -> None:
    body = client.get("/health")
    assert body.json()["gp3_sign_in"] == "configured"
    assert API_KEY not in body.text and "gp3.example" not in body.text


# -------------------------------------------------------------- linking
def test_linking_keeps_everything_but_the_name_and_username(client, db, users, fake) -> None:
    person = users["Navya Rupawat"]
    token = sign_in(client, person)
    kept = (person.id, person.role, person.manager_id, person.team_id, person.email)
    reports = {u.id for u in db.execute(select(User).where(User.manager_id == person.id)).scalars()}

    _link(db, {"navya": "t3.901"})

    db.refresh(person)
    assert (person.id, person.role, person.manager_id, person.team_id, person.email) == kept
    assert {
        u.id for u in db.execute(select(User).where(User.manager_id == person.id)).scalars()
    } == reports
    assert client.get("/api/auth/me", headers=token).status_code == 401  # signed out
    link = gp3.get_link(db, person.id)
    assert (link.employee_id, link.employee_code) == (901, "T3.901")
    assert link.previous_names == ("Navya Rupawat",)


def test_linking_again_changes_nothing_by_either_username(db, navya) -> None:
    events = len(db.execute(select(AuditEvent.id)).all())
    for username in ("navya", "navya.t"):
        changes = link_gp3.plan(db, {username: "T3.901"}, EMPLOYEES)
        assert not changes[0].changes_anything
        assert link_gp3.apply(db, changes, expect=1) == 0
    assert len(db.execute(select(AuditEvent.id)).all()) == events


def test_a_name_changed_again_in_gp3_keeps_every_old_name(db, navya) -> None:
    renamed = [{**NAVYA, "fullName": "Navya Third Name"}, PARAG]
    link_gp3.apply(db, link_gp3.plan(db, {"navya.t": "T3.901"}, renamed), expect=1)
    assert gp3.get_link(db, navya.id).previous_names == (
        "Navya Rupawat",
        "Navya Test Rupawat",
    )


@pytest.mark.parametrize(
    "mapping, employees, reason",
    [
        ({"navya": "T3.000"}, EMPLOYEES, "0 employees"),
        ({"navya": "T3.901"}, [NAVYA, NAVYA], "2 employees"),
        ({"nobody.here": "T3.901"}, EMPLOYEES, "no account"),
        ({"navya": "T3.901"}, [{**NAVYA, "username": "9 bad name"}], "cannot be used"),
        ({"navya": "T3.901"}, [{**NAVYA, "username": ""}], "no username"),
        ({"navya": "T3.901"}, [{**NAVYA, "fullName": None}], "no fullName"),
        ({"navya": "T3.901"}, [{**NAVYA, "id": None}], "usable id"),
        ({"navya": "T3.901"}, [{**NAVYA, "username": "parag"}], "would both be"),
    ],
)
def test_anything_doubtful_is_refused(db, users, mapping, employees, reason) -> None:
    with pytest.raises(link_gp3.Refused, match=reason):
        link_gp3.plan(db, mapping, employees)
    assert gp3.all_links(db) == {}


def test_one_gp3_id_cannot_be_given_to_two_accounts(db, users, navya) -> None:
    with pytest.raises(link_gp3.Refused, match="already linked to"):
        link_gp3.plan(db, {users["Parag Sharma"].username: "T3.901"}, EMPLOYEES)
    with pytest.raises(link_gp3.Refused, match="already linked to T3.901"):
        link_gp3.plan(db, {"navya.t": "T3.903"}, EMPLOYEES)


def test_the_super_admin_and_pending_leads_cannot_be_linked(db, users) -> None:
    owner = db.execute(select(User).where(User.role == "SUPER_ADMIN")).scalars().first()
    owner.username = owner.username or "superadmin"
    holding = pending_leads.ensure_account(db)
    db.flush()
    for username, reason in (
        (owner.username, "Super Admin"),
        (holding.username, "Pending Leads"),
    ):
        with pytest.raises(link_gp3.Refused, match=reason):
            link_gp3.plan(db, {username: "T3.903"}, EMPLOYEES)


def test_two_people_can_swap_usernames(db, users) -> None:
    navya, parag = users["Navya Rupawat"], users["Parag Sharma"]
    first, second = navya.username, parag.username
    swapped = [{**NAVYA, "username": second}, {**PARAG, "username": first}]
    changes = link_gp3.plan(db, {first: "T3.901", second: "T3.902"}, swapped)
    assert link_gp3.apply(db, changes, expect=2) == 2
    db.commit()
    assert (navya.username, parag.username) == (second, first)


def test_apply_needs_the_number_that_was_previewed(db, users) -> None:
    changes = link_gp3.plan(db, {"navya": "T3.901"}, EMPLOYEES)
    with pytest.raises(link_gp3.Refused, match="--expect"):
        link_gp3.apply(db, changes, expect=17)
    assert users["Navya Rupawat"].name == "Navya Rupawat"


def test_the_map_file_is_checked(tmp_path) -> None:
    def read(text: str, only=None):
        path = tmp_path / f"{uuid.uuid4().hex}.json"
        path.write_text(text, encoding="utf-8-sig")
        return link_gp3.read_map(path, only)

    both = '{"Navya": " T3.901 ", "parag": "T3.902"}'
    assert read(both) == {"navya": "T3.901", "parag": "T3.902"}
    assert read(both, ["navya"]) == {"navya": "T3.901"}
    for text, reason in (
        ("not json", "Could not read"),
        ("[]", "JSON object"),
        ('{"navya": ""}', "no GP3 ID"),
        ('{"navya": "T3.1", "NAVYA": "T3.2"}', "twice"),
        ('{"navya": "T3.1", "parag": "t3.1"}', "same GP3 ID"),
    ):
        with pytest.raises(link_gp3.Refused, match=reason):
            read(text)
    with pytest.raises(link_gp3.Refused, match="Not in the map"):
        read(both, ["somebody"])
    with pytest.raises(link_gp3.Refused, match="outside the repository"):
        link_gp3.read_map(link_gp3.REPO_ROOT / "map.json")


def test_a_failed_employee_list_is_reported_without_secrets(fake, monkeypatch) -> None:
    monkeypatch.setattr(
        gp3.httpx,
        "request",
        lambda *a, **k: httpx.Response(401, json={"error": {"code": "invalid_api_key"}}),
    )
    with pytest.raises(gp3.Gp3Error, match="HTTP 401 invalid_api_key") as caught:
        gp3.fetch_employees()
    assert API_KEY not in str(caught.value)


# ------------------------------------------- the old name in SAP and sheets
def _import(db, tmp_path, code: str, person: str) -> Customer:
    export = tmp_path / f"{uuid.uuid4().hex}.csv"
    export.write_text(
        "Customer Code,Customer Name,Mobile,Email,FGPO Code,Invoice Date,Sales Person\n"
        f"{code},GP3 NAME {code},,,FG{code},2026-09-01,{person}\n",
        encoding="utf-8",
    )
    import_source(db, FileCustomerSource(export), link_leads=True)
    db.expire_all()
    return db.execute(select(Customer).where(Customer.sap_code == code)).scalar_one()


def test_sap_still_finds_a_renamed_person(db, users, fake, tmp_path) -> None:
    parag = users["Parag Sharma"]
    _link(db, {parag.username: "T3.902"})
    assert parag.name == "Parag T. Sharma"
    for code, name in (
        ("C9701", "Parag Sharma"),
        ("C9702", "PARAG  SHARMA"),
        ("C9703", "Parag T. Sharma"),
    ):
        assert _import(db, tmp_path, code, name).owner_user_id == parag.id, name


def test_a_current_name_beats_somebody_elses_old_one(db, users, fake, tmp_path) -> None:
    _link(db, {users["Parag Sharma"].username: "T3.902"})
    muskan = users["Muskan Makhija"]
    muskan.name = "Parag Sharma"
    db.commit()
    assert _import(db, tmp_path, "C9711", "Parag Sharma").owner_user_id == muskan.id
    assert feedback_ingest.user_index(db)[feedback_ingest.key("Parag Sharma")] == muskan.id


def test_a_renamed_inactive_persons_new_customer_goes_to_pending(
    db, users, fake, tmp_path
) -> None:
    parag = users["Parag Sharma"]
    pending_leads.ensure_account(db)
    parag.is_active = False
    db.commit()
    _link(db, {parag.username: "T3.902"})
    for code, name in (("C9721", "Parag Sharma"), ("C9722", "Parag T. Sharma")):
        assert _import(db, tmp_path, code, name).owner_user_id == PENDING_LEADS_USER_ID


def test_the_feedback_sheet_finds_both_names(db, users, navya) -> None:
    index = feedback_ingest.user_index(db)
    for name in ("Navya Rupawat", "Navya Test Rupawat"):
        assert index[feedback_ingest.key(name)] == navya.id


def test_a_link_left_by_a_deleted_account_is_ignored(db, users, fake, tmp_path) -> None:
    gp3.save_link(db, uuid.uuid4(), gp3.Link(901, "T3.901", "navya.t", ("Old Name",)))
    _link(db, {"navya": "T3.901"})
    assert gp3.get_link(db, users["Navya Rupawat"].id) is not None
    assert _import(db, tmp_path, "C9731", "Old Name").owner_user_id is None

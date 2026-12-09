"""Team scores: each manager's team as a whole, for administrators and managers."""
from __future__ import annotations

from sqlalchemy import select

from app.models.org import User
from app.services import metrics, pending_leads
from tests.conftest import eligible_lead, sign_in, super_admin_headers


def _scores(client, headers) -> dict:
    response = client.get("/api/team-scores", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _team(body: dict, manager: str) -> dict:
    return next(team for team in body["teams"] if team["name"] == f"{manager}'s team")


def test_people_who_lead_nobody_cannot_see_it(client, users) -> None:
    for name in ("Parth Fulvani", "Muskan Makhija"):
        response = client.get("/api/team-scores", headers=sign_in(client, users[name]))
        assert response.status_code == 403, name


def test_an_admin_sees_every_team_and_the_whole_company(client, db, users) -> None:
    body = _scores(client, sign_in(client, users["Shail Patel"]))
    managers = [u.name for u in db.execute(select(User).where(User.role == "MANAGER", User.is_active.is_(True))).scalars()]
    names = {team["name"] for team in body["teams"]}
    assert {f"{m}'s team" for m in managers} <= names
    assert body["overall"] is not None and body["overall"]["name"] == "Whole company"
    # A senior manager's team includes a junior manager's team, so a person
    # can be in two teams; the whole company counts each person once.
    everyone = {p["name"] for team in body["teams"] for p in team["people"]}
    assert body["overall"]["members"] == len(everyone)
    for team in body["teams"]:
        assert len({p["name"] for p in team["people"]}) == team["members"]
    assert all(p["role"] != "SUPER_ADMIN" for team in body["teams"] for p in team["people"])


def test_a_manager_sees_only_their_own_team(client, users) -> None:
    body = _scores(client, sign_in(client, users["Navya Rupawat"]))
    assert [team["name"] for team in body["teams"]] == ["Navya Rupawat's team"]
    assert body["overall"] is None
    people = {p["name"] for p in body["teams"][0]["people"]}
    assert "Navya Rupawat" in people and "Parth Fulvani" in people
    assert "Parag Sharma" not in people  # another manager's chain


def test_the_team_score_is_its_people_put_together(client, users) -> None:
    eligible_lead(client, users, assignee="Parth Fulvani", name="Team Score Co")
    team = _team(_scores(client, super_admin_headers(client)), "Navya Rupawat")
    assert team["eligible_accounts"] == sum(p["eligible_accounts"] for p in team["people"]) >= 1
    assert team["references_on_eligible"] == sum(p["references_on_eligible"] for p in team["people"])
    assert team["reference_score"] == metrics.reference_score(
        team["eligible_accounts"], team["references_on_eligible"]
    )
    parth = next(p for p in team["people"] if p["name"] == "Parth Fulvani")
    assert parth["eligible_accounts"] >= 1 and parth["reference_score"] < 0


def test_people_who_left_and_the_holder_are_not_counted(client, db, users) -> None:
    from app.models.customer import Customer

    parag = users["Parag Sharma"]
    # The seed gives Parag a SAP account with no lead, which (rightly) stops
    # him being made inactive; this test is not about that.
    for customer in db.execute(select(Customer).where(Customer.owner_user_id == parag.id)).scalars():
        customer.owner_user_id = None
    pending_leads.deactivate(db, parag)
    holder = users["Mohil"] if "Mohil" in users else users["Bimal"]
    pending_leads.set_holder(db, holder)
    db.commit()
    body = _scores(client, sign_in(client, users["Shail Patel"]))
    everyone = {p["name"] for team in body["teams"] for p in team["people"]}
    assert parag.name not in everyone
    assert holder.name not in everyone
    assert pending_leads.ACCOUNT_NAME not in everyone

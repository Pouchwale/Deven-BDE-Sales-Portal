"""Sign-in through the GP3 master portal (GPP User Master).

A portal account can be LINKED to one GP3 employee. From then on:

  * GP3 checks that person's password. The portal sends it on and forgets it:
    it is never stored, logged or audited, and the token GP3 returns is
    dropped, because the portal keeps its own sessions.
  * Their name, username and password are managed in GP3, not here.

Only a linked account is ever checked with GP3. GP3 knows hundreds of people
who do not use this portal, so a correct GP3 password is not enough on its
own, and nobody is given an account by signing in. Accounts that are not
linked (the Super Admin, for one) sign in exactly as before.

It fails closed. If GP3 cannot be asked, or its answer is not clearly "yes,
and this is that employee", nobody gets in - and the old portal password of a
linked account does not work instead.

Links live in app_settings, one row per account, under an internal key that no
settings screen lists. That table already exists everywhere, so there is no
migration that has to run before this code can serve a sign-in.
"""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.constants import ErrorCode
from app.core.errors import conflict
from app.core.logging import get_logger
from app.models.org import User
from app.models.system import AppSetting

log = get_logger("app.gp3")

KEY_PREFIX = "internal.gp3."

#: GP3 can take a while to wake up, so a slow connection is given time, and
#: tried twice. A request that did reach GP3 is never sent again: that could
#: count as a second wrong password there.
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
CONNECT_ATTEMPTS = 2

#: GP3 says this person may not sign in, whatever their password.
_REFUSED_WORDS = ("app_not_allowed", "suspend", "inactive", "disabled", "blocked")


class Answer(StrEnum):
    ACCEPTED = "ACCEPTED"
    #: Wrong password.
    REJECTED = "REJECTED"
    #: The person is suspended or not allowed, or GP3 named somebody else.
    REFUSED = "REFUSED"
    #: No usable answer: GP3 is down, slow, misconfigured or unreadable.
    UNAVAILABLE = "UNAVAILABLE"


class Gp3Error(RuntimeError):
    """The employee list could not be read. Safe to print."""


@dataclass(frozen=True)
class Link:
    employee_id: int
    employee_code: str
    username: str
    #: Names the account had before. SAP and the feedback sheet still use
    #: them, so they must go on finding the same person.
    previous_names: tuple[str, ...] = ()


# ----------------------------------------------------------------- links
def _key(user_id: uuid.UUID) -> str:
    return f"{KEY_PREFIX}{user_id}"


def _parse(row: AppSetting) -> Link:
    """A damaged row raises. Reading it as "not linked" would quietly let the
    old portal password work again."""
    data = json.loads(row.value or "")
    return Link(
        employee_id=int(data["employee_id"]),
        employee_code=str(data["employee_code"]),
        username=str(data["username"]),
        previous_names=tuple(str(name) for name in data.get("previous_names", ())),
    )


def get_link(db: Session, user_id: uuid.UUID) -> Link | None:
    row = db.get(AppSetting, _key(user_id))
    return _parse(row) if row is not None else None


def all_links(db: Session) -> dict[uuid.UUID, Link]:
    rows = db.execute(
        select(AppSetting).where(AppSetting.key.startswith(KEY_PREFIX, autoescape=True))
    ).scalars()
    return {uuid.UUID(row.key.removeprefix(KEY_PREFIX)): _parse(row) for row in rows}


def save_link(db: Session, user_id: uuid.UUID, link: Link) -> None:
    value = json.dumps(asdict(link))
    row = db.get(AppSetting, _key(user_id))
    if row is None:
        db.add(
            AppSetting(
                key=_key(user_id),
                value=value,
                value_type="json",
                description="Internal: the GP3 employee this account signs in as.",
            )
        )
    else:
        row.value = value
    db.flush()


def require_not_linked(db: Session, user_id: uuid.UUID, what: str) -> None:
    """Refuse a change here to something GP3 manages."""
    if get_link(db, user_id) is not None:
        raise conflict(
            f"This account signs in with GP3, so its {what} is managed in the "
            "GP3 master portal.",
            ErrorCode.MANAGED_IN_GP3,
        )


def previous_names(db: Session) -> list[tuple[uuid.UUID, str]]:
    """Every (account, former name), for matching names in SAP and sheets."""
    return [
        (user_id, name)
        for user_id, link in all_links(db).items()
        for name in link.previous_names
    ]


def codes_for(db: Session, users: Iterable[User]) -> dict[uuid.UUID, str]:
    """Each linked account's GP3 ID, in one query for a page of people."""
    keys = [_key(user.id) for user in users]
    if not keys:
        return {}
    rows = db.execute(select(AppSetting).where(AppSetting.key.in_(keys))).scalars()
    return {
        uuid.UUID(row.key.removeprefix(KEY_PREFIX)): _parse(row).employee_code
        for row in rows
    }


# ------------------------------------------------------------ talking to GP3
def configuration_problem() -> str | None:
    """Why GP3 cannot be asked, or None. Never contains a value."""
    if not settings.gp3_configured:
        return "MASTER_URL, MASTER_API_KEY and MASTER_APP_CODE must all be set"
    parts = urlsplit(settings.MASTER_URL.strip())
    if parts.scheme != "https" or not parts.hostname:
        # Passwords go to this address. Never over plain http.
        return "MASTER_URL must be an https:// address"
    return None


def _headers() -> dict[str, str]:
    return {
        "X-API-Key": settings.MASTER_API_KEY.strip(),
        "X-App-Code": settings.MASTER_APP_CODE.strip(),
    }


def _url(path: str) -> str:
    return settings.MASTER_URL.strip().rstrip("/") + path


def _request(method: str, path: str, **kwargs: Any) -> httpx.Response:
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            # Redirects stay off (httpx's default): a password or key must not
            # be passed on to another address.
            return httpx.request(
                method, _url(path), headers=_headers(), timeout=TIMEOUT, **kwargs
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Nothing was sent, so this is the one failure safe to repeat.
            if attempt == CONNECT_ATTEMPTS:
                raise
            time.sleep(1)
    raise AssertionError("unreachable")  # pragma: no cover


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _error_code(data: Any) -> str:
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code.strip().lower()[:60] if isinstance(code, str) else ""


def is_same_employee(link: Link, employee: Any) -> bool:
    """Does GP3's record belong to the linked employee, and may they work?"""
    if not isinstance(employee, dict):
        return False
    code = employee.get("employeeCode")
    if not isinstance(code, str) or code.strip().lower() != link.employee_code.lower():
        return False
    # The id and status are checked whenever GP3 sends them.
    if "id" in employee and str(employee["id"]) != str(link.employee_id):
        return False
    if "status" in employee:
        return str(employee["status"]).strip().lower() == "active"
    return True


def check_password(link: Link, password: str) -> Answer:
    """Ask GP3 whether `password` is this employee's. Never raises."""
    problem = configuration_problem()
    if problem:
        log.error("GP3 sign-in is unavailable: %s", problem)
        return Answer.UNAVAILABLE
    try:
        response = _request(
            "POST", "/auth/login", json={"username": link.username, "password": password}
        )
    except Exception as exc:  # noqa: BLE001 - any failure to ask is "unavailable"
        # The type only: the message can quote the request.
        log.error("GP3 sign-in is unavailable: %s", type(exc).__name__)
        return Answer.UNAVAILABLE

    data = _json(response)
    if response.status_code == 200 and isinstance(data, dict) and not data.get("error"):
        if is_same_employee(link, data.get("employee")):
            return Answer.ACCEPTED
        employee = data.get("employee")
        # Field names only, so a change in GP3's reply can be diagnosed.
        log.error(
            "GP3 accepted a sign-in but did not name the linked employee as "
            "active (employee fields: %s)",
            sorted(employee) if isinstance(employee, dict) else type(employee).__name__,
        )
        return Answer.REFUSED

    code = _error_code(data)
    if response.status_code == 401 and code == "bad_credentials":
        return Answer.REJECTED
    if response.status_code in (401, 403) and any(word in code for word in _REFUSED_WORDS):
        log.warning("GP3 refused a sign-in (%s)", code)
        return Answer.REFUSED
    # Everything else (a bad key, a rate limit, a server error) is about the
    # connection, not the person, so it must not count as a wrong password.
    log.error("GP3 sign-in is unavailable: HTTP %s %s", response.status_code, code or "-")
    return Answer.UNAVAILABLE


def fetch_employees() -> list[dict[str, Any]]:
    """Every employee GP3 lets this portal see."""
    problem = configuration_problem()
    if problem:
        raise Gp3Error(problem)
    try:
        response = _request("GET", "/employees")
    except httpx.HTTPError as exc:
        raise Gp3Error(f"GP3 could not be reached ({type(exc).__name__}).") from None
    data = _json(response)
    if response.status_code != 200 or not isinstance(data, list):
        raise Gp3Error(
            f"GP3 did not return the employee list (HTTP {response.status_code} "
            f"{_error_code(data) or '-'})."
        )
    return [row for row in data if isinstance(row, dict)]

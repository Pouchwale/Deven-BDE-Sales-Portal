"""Application configuration, read once from the environment.

Environments
    ENV=development   local work (legacy spelling "dev" is accepted)
    ENV=test          the pytest suite
    ENV=e2e           a disposable server the end-to-end runners drive
    ENV=production    real users; `validate_for_production()` must pass

Loading never silently falls back to anything that matters: DATABASE_URL has
no default in any environment, and production refuses to start on an insecure
setting. Problems are reported by setting NAME only - never by value, because
the values are secrets.
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
import secrets
from functools import cached_property
from pathlib import Path

from pydantic import ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_DIR.parent
DATA_DIR = REPO_ROOT / "data"

APP_VERSION = "3.0.0"

ENVIRONMENTS = ("development", "test", "e2e", "production")
_ENV_ALIASES = {"dev": "development", "prod": "production"}

#: Secrets that have ever been written down in this repository or its docs.
#: A key on this list is public knowledge, whatever its length.
KNOWN_DEFAULT_SECRETS = frozenset(
    {
        "dev-only-insecure-key-change-me",
        "change-me-before-deploying",
        "change-me",
        "changeme",
        "change_me",
        "secret",
        "secret-key",
        "test-secret-key-not-used-anywhere-real",
        "replace-with-output-of-secrets-token-urlsafe-48",
    }
)

_LOCAL_HOST = re.compile(
    r"^https?://(localhost|127\.\d+\.\d+\.\d+|0\.0\.0\.0|\[::1\])(:\d+)?/?$",
    re.IGNORECASE,
)


class ConfigError(RuntimeError):
    """The configuration cannot be used. The message names settings, never
    their values."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # backend/.env wins over the repo-root .env, so a developer can keep a
        # private override without touching the shared file.
        env_file=(REPO_ROOT / ".env", BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    APP_NAME: str = "BDE & Sales Portal"
    ENV: str = "development"
    TIMEZONE: str = "Asia/Kolkata"

    # No default, in any environment. A missing URL used to fall back to a
    # SQLite file beside the code, which is how a misconfigured server ends up
    # quietly running on an empty database of its own.
    DATABASE_URL: str

    #: PostgreSQL connection pool (ignored for SQLite).
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800
    #: Server-side cap on any single statement, in ms. 0 disables it. The
    #: migration runner always runs without one.
    DB_STATEMENT_TIMEOUT_MS: int = 30_000

    # Signs CSRF tokens. Required in production. Outside production a blank
    # key is replaced by a random one per process (with a warning), so there
    # is never a shared, hard-coded default.
    SECRET_KEY: str = ""

    # Kept as a raw string: pydantic-settings JSON-decodes list-typed
    # fields before any validator runs, so a plain comma-separated value
    # in .env would fail to parse. Read it through `cors_origins`.
    CORS_ORIGINS: str = "http://localhost:3000"

    # An optional pattern alongside the exact list, for origins whose host is
    # not known ahead of time - a phone hitting this machine over Wi-Fi, where
    # the address is whatever the router handed out today. Blank disables it,
    # which is the right setting in production: there, the origin IS known.
    CORS_ORIGIN_REGEX: str = ""

    #: /docs, /redoc and /openapi.json. Always off in production.
    DOCS_ENABLED: bool = True

    # ----------------------------------------------------------- logging
    LOG_LEVEL: str = "INFO"
    #: "json" or "text". Blank = json in production, text elsewhere.
    LOG_FORMAT: str = ""
    #: Requests slower than this are logged at WARNING.
    SLOW_REQUEST_MS: int = 1500

    # Development / test only, and required only when the seed actually
    # creates accounts. No default: a password written into the code is a
    # password every copy of the code knows.
    SEED_PASSWORD: str = ""

    #: The Super Admin's sign-in, applied at every startup
    #: (app/services/super_admin_env.py). Change the password here and
    #: restart. EMAIL/NAME are used only if no Super Admin exists yet.
    SUPER_ADMIN_USERNAME: str = ""
    SUPER_ADMIN_PASSWORD: str = ""
    SUPER_ADMIN_EMAIL: str = ""
    SUPER_ADMIN_NAME: str = ""
    # Whether seeded accounts must replace the shared password before they can
    # use the portal. Off during development so signing in is one click; the
    # enforcement itself is untouched and turning this on re-arms it for every
    # account on the next `seed --reset-passwords`.
    #
    # Turn this ON before the portal reaches real users: while it is off, every
    # account shares one password that is written down in .env.
    SEED_FORCE_PASSWORD_CHANGE: bool = False
    #: LOCAL development only: the password every real account gets in the
    #: local database when `python -m app.seeds.dev_accounts --local-passwords`
    #: runs, with {username} replaced - so a local copy of the data can be
    #: signed into with passwords you know. backend/.env only, NEVER the
    #: repository (it is public, and a pattern is as good as the passwords).
    DEV_LOCAL_PASSWORD_PATTERN: str = ""

    FEEDBACK_RATING_SCALE_MAX: int = 5
    FEEDBACK_ALERT_THRESHOLD: float = 3.0
    FEEDBACK_ALERT_MIN_RESPONSES: int = 5
    FEEDBACK_ALERT_WINDOW_DAYS: int = 30


    LOGIN_RATE_LIMIT_ATTEMPTS: int = 10
    LOGIN_RATE_LIMIT_WINDOW_SECONDS: int = 300

    # --------------------------------------------------------- sessions
    # Server-managed sessions (app/core/sessions.py), carried in an HttpOnly
    # cookie. Absolute lifetime, and how long an unused session survives.
    SESSION_ABSOLUTE_TIMEOUT_MINUTES: int = 720
    SESSION_IDLE_TIMEOUT_MINUTES: int = 120
    SESSION_COOKIE_NAME: str = "bde_session"
    CSRF_COOKIE_NAME: str = "bde_csrf"
    #: True in production (HTTPS only). Dev over http://localhost needs False.
    COOKIE_SECURE: bool = False
    COOKIE_SAMESITE: str = "lax"
    #: Blank = host-only cookie, which is what a same-origin deployment wants.
    COOKIE_DOMAIN: str = ""

    # Per-account lockout, on top of the per-IP limiter above.
    LOGIN_LOCKOUT_THRESHOLD: int = 5
    LOGIN_LOCKOUT_MINUTES: int = 15

    #: Proxies whose X-Forwarded-For is believed. Blank = trust none, so a
    #: client cannot spoof its IP past the rate limiter.
    TRUSTED_PROXIES: str = ""

    #: A header the EDGE in front of the app writes itself and refuses from
    #: visitors, carrying the visitor's address: CF-Connecting-IP behind
    #: Cloudflare, which fronts every Render service. When set and present it
    #: decides the client IP for rate limiting and audit, whatever
    #: X-Forwarded-For says (deps.client_ip). Blank = off. Set it ONLY where
    #: every request reaches the app through that edge.
    CLIENT_IP_HEADER: str = ""

    #: Fernet key that encrypts the copy of each password the Super Admin
    #: may reveal (app/core/password_vault.py). Blank = nothing stored or
    #: shown. Generate: python -c "from cryptography.fernet import Fernet;
    #: print(Fernet.generate_key().decode())". Losing it only loses the
    #: reveal - sign-in never uses it.
    PASSWORD_VIEW_KEY: str = ""

    # ----------------------------------------------------------- assistant
    # The in-portal AI assistant, served by Groq. Off unless BOTH the flag is
    # on and a key is present - see `chat_enabled`, which is what the app
    # actually reads.
    GROQ_API_KEY: str = ""
    CHAT_ENABLED: bool = False
    # Must support tool calling, ideally PARALLEL tool calling - the loop in
    # services/chat/session.py relies on it when a question needs two lookups
    # at once. (llama-3.3-70b-versatile, the old default, is no longer offered
    # to free accounts: a missing model reads as "not configured correctly".)
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    # Tried in order when GROQ_MODEL is rate-limited or unavailable. Groq's
    # free tier allows ~8,000 tokens a minute PER MODEL, and one tool-using
    # question costs 2-3 calls of ~3,000 tokens each - so a single model runs
    # dry within a question or two. Each fallback brings its own allowance.
    # Comma-separated; blank disables the fallback.
    GROQ_FALLBACK_MODELS: str = "openai/gpt-oss-120b,openai/gpt-oss-20b,qwen/qwen3.8-27b"
    # An assistant that reports figures should not be inventive. Low, not
    # zero: zero makes it repeat a phrasing verbatim across turns.
    CHAT_TEMPERATURE: float = 0.2
    CHAT_MAX_TOKENS: int = 2048
    # How many prior messages are replayed. Trimming is a cost decision, not a
    # capacity one - the model's context window is far larger than this.
    CHAT_HISTORY_MESSAGES: int = 12
    CHAT_MAX_TOOL_CALLS: int = 6
    # Hard ceiling on rows any single tool may return. The model can ask for
    # fewer; it cannot ask for more.
    CHAT_MAX_ROWS: int = 25
    CHAT_RATE_LIMIT_MESSAGES: int = 20
    CHAT_RATE_LIMIT_WINDOW_SECONDS: int = 300
    CHAT_REQUEST_TIMEOUT_SECONDS: int = 60

    # ------------------------------------------------- google form sync
    # Feedback responses arrive from an Apps Script bound to the company's
    # Google Form. No Google credentials live here - only a shared secret,
    # which is what the script signs its deliveries with.
    #
    # Env, never app_settings: an admin UI that can read a secret back is a
    # secret you have lost.
    GOOGLE_SYNC_SECRET: str = ""
    #: The Apps Script Web App, for the pull fallback. Blank disables it.
    GOOGLE_SYNC_URL: str = ""
    #: How far out of step a delivery's clock may be before it is refused.
    #: Bounds a captured request to this many seconds.
    GOOGLE_SYNC_MAX_SKEW_SECONDS: int = 300
    GOOGLE_SYNC_MAX_BODY_BYTES: int = 65_536
    GOOGLE_SYNC_RATE_LIMIT: int = 60
    GOOGLE_SYNC_RATE_WINDOW_SECONDS: int = 60
    GOOGLE_SYNC_TIMEOUT_SECONDS: int = 30

    #: Shown in the admin setup card. Not a secret, and not user-editable.
    CHAT_PROVIDER: str = "Groq"

    # ------------------------------------------------- back-up & restore
    #: Where backups are kept when the Super Admin has not chosen a folder in
    #: the portal. Blank means "not configured": the module refuses to back up
    #: rather than writing to a temporary folder that disappears. On Render,
    #: point it at a persistent disk's mount path.
    BACKUP_STORAGE_ROOT: str = ""
    #: Folder holding pg_dump / pg_restore / psql. Blank: found on PATH, or
    #: in the newest "C:/Program Files/PostgreSQL/<version>/bin" on Windows.
    PG_BIN_DIR: str = ""
    #: Largest file the restore page accepts, in megabytes.
    BACKUP_MAX_UPLOAD_MB: int = 2048
    #: Optional separate database used ONLY for test restores ("Verify with a
    #: test restore"). Never the portal's own database; refused if it is.
    BACKUP_TEST_DATABASE_URL: str = ""

    # ------------------------------------------------------------ validation
    @model_validator(mode="before")
    @classmethod
    def _blank_env_is_unset(cls, data: object) -> object:
        """`ENV=` (empty) means "not set", exactly like a missing ENV - so it
        still reads as development, but never counts as `env_explicit`."""
        if isinstance(data, dict):
            for key in [k for k in data if str(k).lower() == "env"]:
                if not str(data[key] or "").strip():
                    data.pop(key)
        return data

    @field_validator("ENV", mode="before")
    @classmethod
    def _normalise_env(cls, value: object) -> str:
        text = str(value or "").strip().lower() or "development"
        text = _ENV_ALIASES.get(text, text)
        if text not in ENVIRONMENTS:
            raise ValueError(f"ENV must be one of: {', '.join(ENVIRONMENTS)}")
        return text

    @field_validator("DATABASE_URL", mode="after")
    @classmethod
    def _database_url_present(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("DATABASE_URL is empty")
        return value.strip()

    @field_validator("COOKIE_SAMESITE", mode="after")
    @classmethod
    def _samesite(cls, value: str) -> str:
        text = value.strip().lower()
        if text not in {"lax", "strict", "none"}:
            raise ValueError("COOKIE_SAMESITE must be lax, strict or none")
        return text

    @model_validator(mode="after")
    def _ephemeral_secret_key(self) -> "Settings":
        """Outside production, a blank SECRET_KEY is filled in; production is
        refused instead - see `production_problems`.

        When the database URL carries a password, the key is derived from it,
        so it is secret AND survives a restart. A host that sleeps and wakes
        (Render's free tier) restarts the process each time, and a fresh
        random key there invalidated every signed-in person's CSRF token -
        every save failed with "could not be verified" until they signed in
        again. Without a password in the URL (SQLite, tests) it stays random.
        """
        if not self.SECRET_KEY.strip() and self.ENV != "production":
            url = self.DATABASE_URL.strip()
            has_password = "://" in url and ":" in url.split("://", 1)[1].split("@", 1)[0] and "@" in url
            if has_password:
                self.SECRET_KEY = hashlib.sha256(
                    b"bde-portal-derived-secret-key:" + url.encode("utf-8")
                ).hexdigest()
            else:
                self.SECRET_KEY = secrets.token_urlsafe(48)
            self._secret_key_generated = True
        return self

    _secret_key_generated: bool = False

    @property
    def secret_key_generated(self) -> bool:
        return self._secret_key_generated

    @property
    def is_production(self) -> bool:
        return self.ENV == "production"

    @property
    def docs_enabled(self) -> bool:
        return self.DOCS_ENABLED and not self.is_production

    @property
    def log_format(self) -> str:
        fmt = self.LOG_FORMAT.strip().lower()
        if fmt in {"json", "text"}:
            return fmt
        return "json" if self.is_production else "text"

    def production_problems(self) -> list[str]:
        """Every reason this configuration is unsafe for production.

        Names settings and rules only; never includes a value.
        """
        problems: list[str] = []

        url = self.DATABASE_URL.strip().lower()
        if not url.startswith("postgresql"):
            problems.append("DATABASE_URL must be a PostgreSQL URL (SQLite is not allowed)")

        key = self.SECRET_KEY.strip()
        if not key:
            problems.append("SECRET_KEY is not set")
        elif key.lower() in KNOWN_DEFAULT_SECRETS or "change-me" in key.lower():
            problems.append("SECRET_KEY is a published default value")
        elif len(key) < 32:
            problems.append("SECRET_KEY must be at least 32 characters")

        origins = self.cors_origins
        if not origins:
            problems.append("CORS_ORIGINS must list the portal's https origin(s)")
        for index, origin in enumerate(origins, start=1):
            label = f"CORS_ORIGINS entry {index}"
            if origin.strip() == "*" or "*" in origin:
                problems.append(f"{label} is a wildcard")
            elif not origin.lower().startswith("https://"):
                problems.append(f"{label} is not https")
            elif _LOCAL_HOST.match(origin.strip()):
                problems.append(f"{label} is a localhost origin")
        if self.CORS_ORIGIN_REGEX.strip():
            problems.append("CORS_ORIGIN_REGEX must be blank")

        # Either would let a visitor choose the address it is rate-limited
        # and audited under.
        if self.CLIENT_IP_HEADER.strip().lower() in {"x-forwarded-for", "forwarded"}:
            problems.append(
                "CLIENT_IP_HEADER must be a header the edge sets itself "
                "(e.g. CF-Connecting-IP), not one visitors can add to"
            )
        for part in self.TRUSTED_PROXIES.split(","):
            try:
                network = ipaddress.ip_network(part.strip(), strict=False)
            except ValueError:
                continue  # ignored by deps._trusted_networks too
            if network.prefixlen == 0:
                problems.append("TRUSTED_PROXIES must not trust every address")
                break

        if not self.COOKIE_SECURE:
            problems.append("COOKIE_SECURE must be true")
        if self.COOKIE_SAMESITE == "none":
            problems.append("COOKIE_SAMESITE must be lax or strict")

        if self.PASSWORD_VIEW_KEY.strip():
            try:
                from cryptography.fernet import Fernet

                Fernet(self.PASSWORD_VIEW_KEY.strip().encode("ascii"))
            except Exception:
                problems.append("PASSWORD_VIEW_KEY is not a valid Fernet key")

        if self.SEED_PASSWORD.strip():
            problems.append(
                "SEED_PASSWORD must not be set (shared seed passwords are "
                "development only; create the first admin with "
                "python -m app.seeds.bootstrap_admin)"
            )

        return problems

    def production_warnings(self) -> list[str]:
        """Things worth an error log line in production, but not a refusal."""
        warnings: list[str] = []
        sap = self.SAP_DATA_FILE.strip().strip('"').strip("'")
        if sap:
            path = Path(sap)
            if not path.is_absolute():
                warnings.append("SAP_DATA_FILE should be an absolute path")
            elif not path.exists():
                warnings.append("SAP_DATA_FILE does not exist; SAP sync will find nothing")
        if not self.gp3_configured and any(
            value.strip()
            for value in (self.MASTER_URL, self.MASTER_API_KEY, self.MASTER_APP_CODE)
        ):
            warnings.append(
                "GP3 sign-in needs all of MASTER_URL, MASTER_API_KEY and "
                "MASTER_APP_CODE; linked accounts cannot sign in"
            )
        if self.CHAT_ENABLED and not self.GROQ_API_KEY.strip():
            warnings.append("CHAT_ENABLED is on but GROQ_API_KEY is blank; the assistant is disabled")
        if not self.TRUSTED_PROXIES.strip():
            warnings.append(
                "TRUSTED_PROXIES is blank; behind a reverse proxy every client "
                "will share the proxy's IP for rate limiting and audit"
            )
        if self.on_render and not self.CLIENT_IP_HEADER.strip():
            warnings.append(
                "On Render, set CLIENT_IP_HEADER=CF-Connecting-IP: Cloudflare "
                "writes it and refuses it from visitors; X-Forwarded-For keeps "
                "whatever a visitor sent"
            )
        if self.SAP_PUSH_SECRET.strip() and len(self.SAP_PUSH_SECRET.strip()) < 32:
            warnings.append("SAP_PUSH_SECRET should be at least 32 characters")
        if self.GOOGLE_SYNC_SECRET.strip() and len(self.GOOGLE_SYNC_SECRET.strip()) < 32:
            warnings.append("GOOGLE_SYNC_SECRET should be at least 32 characters")
        if self.DOCS_ENABLED:
            warnings.append("DOCS_ENABLED is ignored in production; API docs are off")
        return warnings

    def validate_for_production(self) -> None:
        """Raise ConfigError listing every problem, if ENV=production."""
        if not self.is_production:
            return
        problems = self.production_problems()
        if problems:
            raise ConfigError(
                "Refusing to start: the production configuration is unsafe.\n"
                + "\n".join(f"  - {p}" for p in problems)
            )

    @cached_property
    def chat_enabled(self) -> bool:
        """Can the assistant actually answer?

        A flag on its own is not enough - without a key there is nothing to
        call. `CHAT_ENABLED` alone still shows the launcher and a setup panel;
        this decides whether the composer appears.
        """
        return self.CHAT_ENABLED and bool(self.GROQ_API_KEY.strip())

    @property
    def chat_models(self) -> list[str]:
        """GROQ_MODEL first, then each distinct fallback."""
        models: list[str] = []
        for name in [self.GROQ_MODEL, *self.GROQ_FALLBACK_MODELS.split(",")]:
            name = name.strip()
            if name and name not in models:
                models.append(name)
        return models

    @property
    def gp3_configured(self) -> bool:
        return all(
            value.strip()
            for value in (self.MASTER_URL, self.MASTER_API_KEY, self.MASTER_APP_CODE)
        )

    @property
    def sap_push_enabled(self) -> bool:
        """Without a secret there is nothing to verify against, so the push
        route refuses everything rather than accepting anything."""
        return bool(self.SAP_PUSH_SECRET.strip())

    @cached_property
    def feedback_sync_enabled(self) -> bool:
        """Without a secret there is nothing to verify against, so the
        webhook refuses everything rather than accepting anything."""
        return bool(self.GOOGLE_SYNC_SECRET.strip())

    @cached_property
    def cors_origins(self) -> list[str]:
        """Accept `a,b` or a JSON array from the environment."""
        text = self.CORS_ORIGINS.strip()
        if text.startswith("["):
            import json

            return [str(v) for v in json.loads(text)]
        return [part.strip() for part in text.split(",") if part.strip()]

    @cached_property
    def cors_origin_regex(self) -> str | None:
        """None rather than an empty string: an empty pattern matches every
        origin, which would silently turn the allow-list off."""
        return self.CORS_ORIGIN_REGEX.strip() or None

    @cached_property
    def is_sqlite(self) -> bool:
        return self.DATABASE_URL.startswith("sqlite")

    # ------------------------------------------------- where am I running?
    # Three independent facts, so no single missing variable can make a
    # production database look like a development one (or the reverse).
    # See app/core/environment_guard.py, which is what acts on them.

    @property
    def env_explicit(self) -> bool:
        """Was ENV actually set (process environment or .env)? A missing ENV
        still reads as "development", but nothing destructive may rely on a
        value that was only a default."""
        return "ENV" in self.model_fields_set

    @property
    def on_render(self) -> bool:
        """Render sets RENDER on every service it runs. The live portal is
        there, so a process that sees it is production whatever ENV says."""
        import os

        return bool(os.environ.get("RENDER", "").strip())

    @cached_property
    def database_host(self) -> str | None:
        """Host of DATABASE_URL (None for SQLite). Never the credentials."""
        if self.is_sqlite:
            return None
        from sqlalchemy.engine import make_url

        try:
            return (make_url(self.DATABASE_URL).host or "").lower() or None
        except Exception:  # noqa: BLE001 - an unparseable URL is not local
            return "<unparseable>"

    @cached_property
    def database_is_local(self) -> bool:
        """A SQLite file, or PostgreSQL on this machine's loopback."""
        if self.is_sqlite:
            return True
        host = self.database_host or ""
        return host in {"localhost", "::1", "[::1]"} or host.startswith("127.")

    @property
    def is_local_development(self) -> bool:
        """ENV=development set on purpose, not on Render, database on this
        machine. Only then may development conveniences touch accounts."""
        return (
            self.ENV == "development"
            and self.env_explicit
            and not self.on_render
            and self.database_is_local
        )

    @cached_property
    def safe_database_url(self) -> str:
        """The URL with any password removed, for logs and CLI output."""
        url = self.DATABASE_URL
        if "://" not in url or "@" not in url:
            return url
        scheme, rest = url.split("://", 1)
        creds, host = rest.rsplit("@", 1)
        user = creds.split(":", 1)[0]
        return f"{scheme}://{user}:***@{host}"

    #: The SAP workbook the portal imports customers from. Blank falls back to
    #: every export dropped into data/sap/.
    SAP_DATA_FILE: str = ""
    #: Give each imported SAP customer a converted lead assigned to its Sales
    #: Person, so it shows in Assigned Leads, Reference Tracking and feedback.
    SAP_LINK_LEADS: bool = True
    #: Watch SAP_DATA_FILE and import every new save automatically.
    SAP_AUTO_SYNC: bool = True
    SAP_SYNC_INTERVAL_SECONDS: int = 30
    #: Shared secret for POST /api/admin/sap-import/push: the office PC that
    #: refreshes the SAP workbook signs each upload with it (deploy/sync/
    #: sap_uploader.py). Blank switches the route off. Env only, never
    #: app_settings - a secret an admin page can read back is a lost secret.
    SAP_PUSH_SECRET: str = ""
    #: How far a push's clock may be out of step before it is refused.
    SAP_PUSH_MAX_SKEW_SECONDS: int = 300

    # ----------------------------------------------------------- GP3 sign-in
    #: The GP3 master portal that checks linked accounts' passwords
    #: (app/services/gp3.py). All three are needed. Env only, never
    #: app_settings, and never committed. Without them, linked accounts
    #: cannot sign in; accounts that are not linked are unaffected.
    MASTER_URL: str = ""
    MASTER_API_KEY: str = ""
    MASTER_APP_CODE: str = ""

    # ----------------------------------------------------------- keepalive
    #: Ping this service's own public URL on a timer so Render's free tier
    #: never idles it out (app/services/keepalive.py). The backend serves the
    #: pages too (app/web.py), so this one service is the whole portal.
    #: "auto" = on when running on Render (RENDER is set) but never on a
    #: pull-request preview, so never in local dev. "true" / "false" force it.
    ENABLE_KEEPALIVE: str = "auto"
    #: Extra public HTTPS URLs to ping, comma separated. Must go through
    #: Render's router: a localhost call does not reset its idle timer. This
    #: service's own URL (RENDER_EXTERNAL_URL) is always included.
    SELF_PUBLIC_URL: str = ""
    #: A separate frontend service to keep awake too. Blank: the backend serves
    #: the pages now, and waking a second free service would eat the hours.
    KEEPALIVE_FRONTEND_URL: str = ""
    KEEPALIVE_INTERVAL_SECONDS: int = 600
    #: Only ping inside this local window, e.g. "06:30-00:30". Blank hours/
    #: days = always - the default since 2026-11-04: the portal stays awake
    #: round the clock. That is at most 744 of Render's 750 free
    #: instance-hours in a 31-day month, so no OTHER free service in the
    #: workspace may stay awake too (the old -frontend redirect service only
    #: wakes when someone opens its URL). Set e.g. "06:30-00:30" on Render to
    #: go back to letting it sleep overnight.
    KEEPALIVE_ACTIVE_HOURS: str = ""
    KEEPALIVE_ACTIVE_DAYS: str = ""
    #: Local time for the window: IST = UTC+05:30.
    KEEPALIVE_UTC_OFFSET_MINUTES: int = 330
    #: Set by Render itself on every service; never set these by hand.
    RENDER: str = ""
    RENDER_EXTERNAL_URL: str = ""
    IS_PULL_REQUEST: str = ""

    @property
    def sap_data_dir(self) -> Path:
        return DATA_DIR / "sap"

    @property
    def sap_data_files(self) -> list[Path]:
        """The SAP exports to import: SAP_DATA_FILE if set, else data/sap/."""
        if self.SAP_DATA_FILE.strip():
            return [Path(self.SAP_DATA_FILE.strip().strip('"'))]
        return sorted(
            p
            for p in self.sap_data_dir.glob("*")
            if p.suffix.lower() in {".csv", ".xlsx", ".xlsm", ".xls"}
        )


def load_settings(**overrides: object) -> Settings:
    """Build and check the settings, failing with a readable message.

    pydantic's own ValidationError text includes the offending input values -
    which here are passwords and keys - so it is rebuilt from locations and
    messages only.
    """
    try:
        loaded = Settings(**overrides)  # type: ignore[arg-type]
    except ValidationError as exc:
        lines = []
        for err in exc.errors():
            name = ".".join(str(p) for p in err.get("loc", ())) or "settings"
            message = "is required" if err.get("type") == "missing" else err.get("msg", "")
            lines.append(f"  - {name}: {message}")
        raise ConfigError(
            "Invalid configuration (set these in the environment or backend/.env):\n"
            + "\n".join(lines)
        ) from None
    loaded.validate_for_production()
    return loaded


settings = load_settings()

"""Settings, read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


class ConfigError(Exception):
    pass


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Config:
    url: str
    api_key: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    users: tuple[str, ...] = ()
    allow_sieve_write: bool = False
    verify_tls: bool | str = True
    timeout: float = 60.0
    max_results: int = 50
    max_body_chars: int = 20000
    max_output_chars: int = 60000
    exclude_mailboxes: tuple[str, ...] = ("virtual/*",)

    @property
    def default_user(self) -> str:
        return self.users[0]

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        env = dict(os.environ if env is None else env)

        url = env.get("DOVEADM_URL", "").strip()
        if not url:
            raise ConfigError("DOVEADM_URL is required (e.g. https://mail.example:8080/doveadm/v1)")

        api_key = env.get("DOVEADM_API_KEY") or None
        password = env.get("DOVEADM_PASSWORD") or None
        if not api_key and not password:
            raise ConfigError("Set DOVEADM_API_KEY or DOVEADM_PASSWORD")

        users = tuple(u.strip() for u in env.get("DOVEADM_USERS", "").split(",") if u.strip())
        if not users:
            raise ConfigError("DOVEADM_USERS is required: comma-separated list of allowed mail users")

        verify: bool | str = _bool(env.get("DOVEADM_VERIFY_TLS"), True)
        ca_file = env.get("DOVEADM_CA_FILE", "").strip()
        if ca_file and verify:
            verify = ca_file

        raw_exclude = env.get("DOVEADM_EXCLUDE_MAILBOXES")
        exclude = (
            ("virtual/*",) if raw_exclude is None else tuple(p.strip() for p in raw_exclude.split(",") if p.strip())
        )

        return cls(
            url=url,
            api_key=api_key,
            password=password,
            users=users,
            allow_sieve_write=_bool(env.get("DOVEADM_ALLOW_SIEVE_WRITE"), False),
            verify_tls=verify,
            timeout=float(_int(env, "DOVEADM_TIMEOUT", 60)),
            max_results=_int(env, "DOVEADM_MAX_RESULTS", 50),
            max_body_chars=_int(env, "DOVEADM_MAX_BODY_CHARS", 20000),
            max_output_chars=_int(env, "DOVEADM_MAX_OUTPUT_CHARS", 60000),
            exclude_mailboxes=exclude,
        )

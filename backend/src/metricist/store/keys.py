"""API keys: created once, stored only as a hash, revocable.

A key looks like `mtr_<id>_<secret>`. The id is public and names the key
in listings and audit logs; only the SHA-256 of the whole key is stored,
so a leaked database can't be used to call the API.
"""

import hashlib
import secrets
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import AwareDatetime
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from metricist.domain.base import DomainModel
from metricist.domain.principal import Principal
from metricist.store.db import as_utc
from metricist.store.tables import api_keys

PREFIX = "mtr_"


class ApiKey(DomainModel):
    """A stored key, without its secret."""

    id: str
    name: str
    prefix: str
    principal: Principal
    created_at: AwareDatetime
    revoked_at: AwareDatetime | None = None


class CreatedKey(DomainModel):
    key: ApiKey
    # Shown once, at creation. Never stored or logged.
    secret: str


def hash_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class KeyStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def create(
        self,
        *,
        name: str,
        kind: Literal["human", "agent"],
        principal_id: str,
        on_behalf_of: str | None = None,
    ) -> CreatedKey:
        """Create a key. Agent keys must name the human they act for."""
        # Principal enforces the delegation rules before anything is stored.
        principal = Principal(id=principal_id, kind=kind, on_behalf_of=on_behalf_of)
        key_id = secrets.token_hex(8)
        token = f"{PREFIX}{key_id}_{secrets.token_urlsafe(32)}"
        key = ApiKey(
            id=key_id,
            name=name,
            prefix=token[:12],
            principal=principal,
            created_at=datetime.now(UTC),
        )
        async with self._engine.begin() as conn:
            await conn.execute(
                api_keys.insert().values(
                    id=key.id,
                    name=key.name,
                    key_hash=hash_key(token),
                    prefix=key.prefix,
                    kind=principal.kind,
                    principal_id=principal.id,
                    on_behalf_of=principal.on_behalf_of,
                    created_at=key.created_at,
                )
            )
        return CreatedKey(key=key, secret=token)

    async def list(self) -> list[ApiKey]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(select(api_keys).order_by(api_keys.c.created_at))
            ).mappings()
            return [_key(row) for row in rows]

    async def revoke(self, key_id: str) -> bool:
        """Revoke a key. False if no active key has that id."""
        async with self._engine.begin() as conn:
            result = await conn.execute(
                update(api_keys)
                .where(api_keys.c.id == key_id, api_keys.c.revoked_at.is_(None))
                .values(revoked_at=datetime.now(UTC))
            )
            return result.rowcount == 1

    async def authenticate(self, token: str) -> Principal | None:
        """The principal for an active key, or None."""
        if not token.startswith(PREFIX):
            return None
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(api_keys).where(
                            api_keys.c.key_hash == hash_key(token),
                            api_keys.c.revoked_at.is_(None),
                        )
                    )
                )
                .mappings()
                .first()
            )
        return None if row is None else _key(row).principal


def _key(row: Any) -> ApiKey:
    return ApiKey(
        id=row["id"],
        name=row["name"],
        prefix=row["prefix"],
        principal=Principal(
            id=row["principal_id"],
            kind=row["kind"],
            on_behalf_of=row["on_behalf_of"],
        ),
        created_at=as_utc(row["created_at"]),
        revoked_at=None if row["revoked_at"] is None else as_utc(row["revoked_at"]),
    )

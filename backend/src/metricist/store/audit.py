"""The audit log: one row per execution attempt, written and never changed."""

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from metricist.domain.audit import AuditRecord
from metricist.domain.catalog import DefinitionRef
from metricist.domain.principal import Principal
from metricist.store.db import as_utc
from metricist.store.tables import audit_records


class AuditLog:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def write(self, record: AuditRecord) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                audit_records.insert().values(
                    id=str(record.id),
                    at=record.at,
                    principal_id=record.principal.id,
                    principal_kind=record.principal.kind,
                    on_behalf_of=record.principal.on_behalf_of,
                    entry_point=record.entry_point,
                    plan=None if record.plan is None else record.plan.model_dump_json(),
                    definitions=json.dumps(
                        [ref.model_dump(mode="json") for ref in record.definitions]
                    ),
                    status=record.status,
                    reason=record.reason,
                    duration_ms=record.duration_ms,
                )
            )

    async def recent(self, limit: int = 100) -> list[AuditRecord]:
        """The latest records, newest first."""
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(audit_records)
                    .order_by(audit_records.c.at.desc())
                    .limit(limit)
                )
            ).mappings()
            return [
                AuditRecord.model_validate(
                    {
                        "id": row["id"],
                        "at": as_utc(row["at"]),
                        "principal": Principal(
                            id=row["principal_id"],
                            kind=row["principal_kind"],
                            on_behalf_of=row["on_behalf_of"],
                        ),
                        "entry_point": row["entry_point"],
                        "plan": None
                        if row["plan"] is None
                        else json.loads(row["plan"]),
                        "definitions": [
                            DefinitionRef.model_validate(ref)
                            for ref in json.loads(row["definitions"])
                        ],
                        "status": row["status"],
                        "reason": row["reason"],
                        "duration_ms": row["duration_ms"],
                    }
                )
                for row in rows
            ]

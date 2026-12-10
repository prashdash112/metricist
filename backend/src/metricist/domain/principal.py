from typing import Literal, Self

from pydantic import model_validator

from metricist.domain.base import DomainModel
from metricist.domain.names import PrincipalId


class Principal(DomainModel):
    """Who is asking. An agent always acts on behalf of a human."""

    id: PrincipalId
    kind: Literal["human", "agent"]
    on_behalf_of: PrincipalId | None = None

    @model_validator(mode="after")
    def _check_delegation(self) -> Self:
        if self.kind == "agent" and self.on_behalf_of is None:
            raise ValueError("an agent principal needs on_behalf_of")
        if self.kind == "human" and self.on_behalf_of is not None:
            raise ValueError("a human principal can't act on behalf of another")
        if self.on_behalf_of == self.id:
            raise ValueError("a principal can't act on behalf of itself")
        return self

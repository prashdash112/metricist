from pydantic import BaseModel, ConfigDict


class DomainModel(BaseModel):
    """Immutable, and rejects fields it doesn't declare."""

    model_config = ConfigDict(extra="forbid", frozen=True)

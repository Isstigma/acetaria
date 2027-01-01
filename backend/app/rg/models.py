"""RateGun tables. Their names start with rg_ so they stay apart from the clears tables.

They are created on startup by init_models(), like the rest. A later change to a
column of an existing table needs a manual ALTER: create_all only adds tables.
"""
from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel


class RgUser(SQLModel, table=True):
    __tablename__ = "rg_user"

    id: str = Field(primary_key=True)  # Discord id, or "uid:<uid>" for a UID-only account
    display_name: str = ""
    avatar_url: str | None = None
    since: str = ""
    uid: str | None = Field(default=None, unique=True, index=True)  # verified game UID
    nickname: str = ""
    roles: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    codes: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    profile: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    locks: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    titles: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    relics: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))


class RgSession(SQLModel, table=True):
    __tablename__ = "rg_session"

    hash: str = Field(primary_key=True)  # only a hash of the cookie is stored
    user_id: str = Field(index=True)
    expires: float


class RgClaim(SQLModel, table=True):
    """A visitor proving a UID before they have an account."""

    __tablename__ = "rg_claim"

    hash: str = Field(primary_key=True)
    codes: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    expires: float


class RgResult(SQLModel, table=True):
    __tablename__ = "rg_result"

    id: str = Field(primary_key=True)
    user_id: str = Field(index=True)
    uid: str = Field(index=True)
    nickname: str = ""
    mode: str
    value: int
    version: str
    starward: bool = False
    teams: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    video: str
    status: str = Field(default="pending", index=True)
    reason: str = ""
    created_at: str = ""
    reviewed_by: str | None = None
    reviewed_at: str | None = None

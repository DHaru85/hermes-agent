"""User account model."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional


def _coerce_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


@dataclass(frozen=True)
class User:
    id: str
    username: str
    password: str
    role: str
    phone: Optional[str]
    email: str
    avatar: Optional[str]
    settings: Optional[str]
    is_deleted: bool
    created_at: datetime
    updated_at: datetime
    tenant_id: str = "default"
    external_id: Optional[str] = None
    idp_source: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "password": self.password,
            "role": self.role,
            "phone": self.phone,
            "email": self.email,
            "avatar": self.avatar,
            "settings": self.settings,
            "is_deleted": self.is_deleted,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "tenant_id": self.tenant_id,
            "external_id": self.external_id,
            "idp_source": self.idp_source,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "User":
        return cls(
            id=str(row["id"]),
            username=str(row["username"]),
            password=str(row["password"]),
            role=str(row["role"]),
            phone=row.get("phone"),
            email=str(row["email"]),
            avatar=row.get("avatar"),
            settings=row.get("settings"),
            is_deleted=bool(row["is_deleted"]),
            created_at=_coerce_datetime(row["created_at"]),
            updated_at=_coerce_datetime(row["updated_at"]),
            tenant_id=str(row.get("tenant_id") or "default"),
            external_id=(
                str(row["external_id"]) if row.get("external_id") is not None else None
            ),
            idp_source=(
                str(row["idp_source"]) if row.get("idp_source") is not None else None
            ),
        )

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize without password hash."""
        data = self.to_dict()
        del data["password"]
        return data

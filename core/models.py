from enum import Enum
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


class QueryType(str, Enum):
    PHONE    = "phone"
    EMAIL    = "email"
    USERNAME = "username"
    ADDRESS  = "address"
    IP       = "ip"
    PHOTO    = "photo"


@dataclass
class Result:
    source_name: str
    query_type: QueryType
    query_value: str
    field: str
    value: Any
    confidence: float          # 0.0 - 1.0
    raw: dict = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class ProviderMeta:
    name: str
    query_types: list[QueryType]
    is_paid: bool
    description: str
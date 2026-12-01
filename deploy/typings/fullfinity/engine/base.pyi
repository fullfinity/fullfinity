from typing import Any

# Central import facade — `from fullfinity.engine.base import *`

from .fields import (
    Field as Field,
    Char as Char,
    Text as Text,
    Encrypted as Encrypted,
    Float as Float,
    Integer as Integer,
    JSON as JSON,
    Boolean as Boolean,
    ManyToOne as ManyToOne,
    OneToOne as OneToOne,
    OneToMany as OneToMany,
    ManyToMany as ManyToMany,
    Date as Date,
    Datetime as Datetime,
    Selection as Selection,
    Binary as Binary,
    File as File,
    Monetary as Monetary,
)
from .models import (
    Model as Model,
    RecordList as RecordList,
    QuerySet as QuerySet,
    FieldNotFoundError as FieldNotFoundError,
    RelationshipError as RelationshipError,
    elevate as elevate,
    get_model as get_model,
)
from .exceptions import (
    FullfinityError as FullfinityError,
    UserError as UserError,
    AccessError as AccessError,
    LicenseError as LicenseError,
    MissingError as MissingError,
    ValidationError as ValidationError,
    InternalError as InternalError,
    ConfigurationError as ConfigurationError,
    ORMError as ORMError,
)
from .Q import (
    Q as Q,
    D as D,
    Sum as Sum,
    Avg as Avg,
    Min as Min,
    Max as Max,
    Count as Count,
    DateTrunc as DateTrunc,
    RawSQL as RawSQL,
    QParseError as QParseError,
)
from .context import env_ctx as env_ctx, elevate_ctx as elevate_ctx

def get_config(key: str, default: Any = ...) -> Any: ...
def serialize(*args: Any, **kwargs: Any) -> Any: ...

logger: Any

from datetime import date, datetime
from typing import Any, Callable, Generic, List, Optional, Tuple, TypeVar, Union, overload

_T = TypeVar("_T")

class Field(Generic[_T]):
    required: bool
    default: Any
    readonly: Optional[bool]
    store: bool
    def __init__(
        self,
        *,
        required: bool = ...,
        default: Union[_T, Callable[[], _T], None] = ...,
        description: Optional[str] = ...,
        hint: Optional[str] = ...,
        readonly: Optional[bool] = ...,
        calculate: Optional[str] = ...,
        setter: Optional[str] = ...,
        store: bool = ...,
        index: bool = ...,
        unique: bool = ...,
        clone: bool = ...,
        related_field: Optional[str] = ...,
        company_scoped: bool = ...,
        groups: Optional[List[str]] = ...,
        **kwargs: Any,
    ) -> None: ...
    # Descriptor typing: on a model instance, a field reads back as its value type
    # (Char -> str, Integer -> int, ...), so `record.name` autocompletes and type-checks.
    @overload
    def __get__(self, instance: None, owner: Any) -> Any: ...
    @overload
    def __get__(self, instance: object, owner: Any) -> _T: ...
    def __set__(self, instance: Any, value: _T) -> None: ...

class Char(Field[str]):
    def __init__(
        self,
        max_length: int = ...,
        min_length: Optional[int] = ...,
        track: bool = ...,
        regex: Optional[str] = ...,
        *,
        required: bool = ...,
        default: Union[str, Callable[[], str], None] = ...,
        description: Optional[str] = ...,
        hint: Optional[str] = ...,
        readonly: Optional[bool] = ...,
        calculate: Optional[str] = ...,
        store: bool = ...,
        index: bool = ...,
        unique: bool = ...,
        groups: Optional[List[str]] = ...,
        **kwargs: Any,
    ) -> None: ...

class Text(Field[str]):
    def __init__(self, track: bool = ..., **kwargs: Any) -> None: ...

class Encrypted(Char):
    def __init__(self, max_length: int = ..., track: bool = ..., **kwargs: Any) -> None: ...

class Integer(Field[int]):
    def __init__(
        self,
        primary_key: bool = ...,
        autoincrement: bool = ...,
        min_value: Optional[int] = ...,
        max_value: Optional[int] = ...,
        track: bool = ...,
        *,
        required: bool = ...,
        default: Union[int, Callable[[], int], None] = ...,
        description: Optional[str] = ...,
        store: bool = ...,
        index: bool = ...,
        unique: bool = ...,
        **kwargs: Any,
    ) -> None: ...

class Float(Field[float]):
    def __init__(
        self,
        precision: Union[int, str] = ...,
        min_value: Optional[float] = ...,
        max_value: Optional[float] = ...,
        track: bool = ...,
        *,
        required: bool = ...,
        default: Union[float, Callable[[], float], None] = ...,
        description: Optional[str] = ...,
        calculate: Optional[str] = ...,
        store: bool = ...,
        **kwargs: Any,
    ) -> None: ...

class Monetary(Field[float]):
    def __init__(
        self,
        currency_field: Optional[str] = ...,
        min_value: Optional[float] = ...,
        max_value: Optional[float] = ...,
        track: bool = ...,
        *,
        required: bool = ...,
        description: Optional[str] = ...,
        calculate: Optional[str] = ...,
        store: bool = ...,
        **kwargs: Any,
    ) -> None: ...

class Boolean(Field[bool]):
    def __init__(
        self,
        track: bool = ...,
        *,
        default: Union[bool, Callable[[], bool], None] = ...,
        description: Optional[str] = ...,
        **kwargs: Any,
    ) -> None: ...

class Date(Field[date]):
    def __init__(
        self,
        track: bool = ...,
        *,
        required: bool = ...,
        default: Union[date, Callable[[], date], None] = ...,
        description: Optional[str] = ...,
        **kwargs: Any,
    ) -> None: ...

class Datetime(Field[datetime]):
    def __init__(
        self,
        track: bool = ...,
        *,
        required: bool = ...,
        default: Union[datetime, Callable[[], datetime], None] = ...,
        description: Optional[str] = ...,
        **kwargs: Any,
    ) -> None: ...

class Selection(Field[str]):
    def __init__(
        self,
        choices: List[str],
        track: bool = ...,
        max_length: Optional[int] = ...,
        *,
        required: bool = ...,
        default: Optional[str] = ...,
        description: Optional[str] = ...,
        calculate: Optional[str] = ...,
        store: bool = ...,
        groups: Optional[List[str]] = ...,
        **kwargs: Any,
    ) -> None: ...

class JSON(Field[Any]):
    def __init__(self, track: bool = ..., **kwargs: Any) -> None: ...

class Binary(Field[bytes]):
    def __init__(self, track: bool = ..., **kwargs: Any) -> None: ...

class File(Field[Any]):
    def __init__(self, track: bool = ..., public: bool = ..., **kwargs: Any) -> None: ...

class ManyToOne(Field[Any]):
    related_model: str
    related_name: Optional[str]
    on_delete: str
    def __init__(
        self,
        related_model: str,
        related_name: Optional[str] = ...,
        on_delete: Optional[str] = ...,
        track: bool = ...,
        *,
        required: bool = ...,
        description: Optional[str] = ...,
        index: bool = ...,
        groups: Optional[List[str]] = ...,
        **kwargs: Any,
    ) -> None: ...

class OneToOne(Field[Any]):
    def __init__(
        self,
        related_model: str,
        related_name: Optional[str] = ...,
        on_delete: Optional[str] = ...,
        *,
        required: bool = ...,
        description: Optional[str] = ...,
        **kwargs: Any,
    ) -> None: ...

class OneToMany(Field[Any]):
    def __init__(
        self,
        related_model: str,
        related_name: Optional[str] = ...,
        *,
        description: Optional[str] = ...,
        **kwargs: Any,
    ) -> None: ...

class ManyToMany(Field[Any]):
    def __init__(
        self,
        related_model: str,
        related_name: Optional[str] = ...,
        through: Optional[str] = ...,
        through_fields: Optional[Tuple[str, str]] = ...,
        *,
        description: Optional[str] = ...,
        **kwargs: Any,
    ) -> None: ...

"""Utility functions for pydantic-settings sources."""

from __future__ import annotations as _annotations

import math
import os
import sys
import warnings
from collections import deque
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import is_dataclass
from decimal import Decimal, DecimalException
from enum import Enum
from itertools import islice
from pathlib import Path
from typing import Any, TypedDict, TypeVar, cast, get_args, get_origin

from pydantic import AliasChoices, AliasPath, BaseModel, Json, RootModel, Secret
from pydantic._internal._utils import is_model_class
from pydantic.dataclasses import is_pydantic_dataclass
from pydantic.fields import FieldInfo
from pydantic.types import Strict
from typing_extensions import is_typeddict
from typing_inspection import typing_objects
from typing_inspection.introspection import is_union_origin

from ..exceptions import IncompleteFieldDefinitionWarning, SettingsError
from ..utils import _lenient_issubclass
from .types import EnvNoneType


class InitState(TypedDict, total=False):
    """State shared between settings sources during a single settings resolution."""

    field_info_ids: set[int]
    """The `id()`s of the incomplete `FieldInfo` instances that were already warned about."""


def _warn_if_field_info_incomplete(field_info: FieldInfo, field_name: str, init_state: InitState) -> None:
    """Warn if the field is incomplete, i.e. its annotation contains unresolved forward references.

    An incomplete `FieldInfo` instance is unsafe to inspect — any of its attributes (annotation,
    aliases, metadata, default) may rely on the unresolved annotation, so settings sources may
    silently fail to resolve the field's value. Each instance is only warned about once per
    `init_state`, so that a field accessed by multiple sources during a single settings
    resolution doesn't emit duplicate warnings.
    """
    if getattr(field_info, '_complete', True):
        return
    warned_ids = init_state.setdefault('field_info_ids', set())
    if id(field_info) in warned_ids:
        return
    warned_ids.add(id(field_info))
    warnings.warn(  # noqa: B028  (called from many sources at differing depths, so no stacklevel is correct)
        f'Field {field_name!r} has an incomplete definition: its annotation contains an unresolved '
        'forward reference, so settings sources may fail to correctly resolve its value. '
        'Call `model_rebuild()` on the model where the field is defined, once all the referenced '
        'types are defined.',
        IncompleteFieldDefinitionWarning,
    )


def _resolve_setting(value: Any, config: Mapping[str, Any], key: str, default: Any = None) -> Any:
    """Return `value` if it was given (i.e. is not `None`), otherwise the `key` config value or `default`."""
    return value if value is not None else config.get(key, default)


def _as_list(value: Any) -> list[Any]:
    """Wrap a single `str` or path-like in a list, otherwise convert the given sequence to a list."""
    return [value] if isinstance(value, (str, os.PathLike)) else list(value)


def _get_env_var_key(key: str, case_sensitive: bool = False) -> str:
    return key if case_sensitive else key.lower()


def _parse_env_none_str(value: str | None, parse_none_str: str | None = None) -> str | EnvNoneType | None:
    return value if not (value == parse_none_str and parse_none_str is not None) else EnvNoneType(value)


def parse_env_vars(
    env_vars: Mapping[str, str | None],
    case_sensitive: bool = False,
    ignore_empty: bool = False,
    parse_none_str: str | None = None,
) -> Mapping[str, str | None]:
    return {
        _get_env_var_key(k, case_sensitive): _parse_env_none_str(v, parse_none_str)
        for k, v in env_vars.items()
        if not (ignore_empty and v == '')
    }


def _resolve_config_file(file: str | os.PathLike[str], depth: int = 0, *, allow_fifo: bool = False) -> Path | None:
    """Resolve a config file path, optionally searching parent directories of the cwd."""

    file_path = Path(file).expanduser()

    if file_path.is_file() or (allow_fifo and file_path.is_fifo()):
        return file_path

    if depth <= 0 or file_path.is_absolute():
        return None

    for parent in islice(Path.cwd().parents, depth):
        candidate = parent / file_path
        if candidate.is_file() or (allow_fifo and candidate.is_fifo()):
            return candidate

    return None


def _substitute_typevars(tp: Any, param_map: dict[Any, Any]) -> Any:
    """Substitute TypeVars in a type annotation with concrete types from param_map."""
    if isinstance(tp, TypeVar) and tp in param_map:
        return param_map[tp]
    args = get_args(tp)
    if not args:
        return tp
    new_args = tuple(_substitute_typevars(arg, param_map) for arg in args)
    if new_args == args:
        return tp
    origin = get_origin(tp)
    if origin is not None:
        try:
            return origin[new_args]
        except TypeError:
            # types.UnionType and similar are not directly subscriptable,
            # reconstruct using | operator
            import functools
            import operator

            return functools.reduce(operator.or_, new_args)
    # Unreachable in practice: an annotation with args always has an origin.
    # Kept as a defensive fallback.
    return tp  # pragma: no cover


def _resolve_type_alias(annotation: Any) -> Any:
    """Resolve a TypeAliasType to its underlying value, substituting type params if parameterized.

    Aliases of aliases are followed until a non-alias annotation is reached. This terminates because
    pydantic rejects aliases that circularly refer to themselves without going through another type.
    """
    while True:
        if typing_objects.is_typealiastype(annotation):
            annotation = annotation.__value__
            continue
        origin = get_origin(annotation)
        if not typing_objects.is_typealiastype(origin):
            return annotation
        type_params = getattr(origin, '__type_params__', ())
        type_args = get_args(annotation)
        annotation = origin.__value__
        # Always true in practice: only a subscripted alias reaches here, and subscripting
        # requires type params.
        if type_params and type_args:  # pragma: no branch
            # Not `strict=True`: a parameterized alias may supply fewer args than
            # params (e.g. type params with defaults), which is valid.
            annotation = _substitute_typevars(annotation, dict(zip(type_params, type_args, strict=False)))


def _annotation_is_complex(annotation: Any, metadata: list[Any], init_state: InitState | None = None) -> bool:
    # If the model is a root model, the root annotation should be used to
    # evaluate the complexity.
    annotation = _resolve_type_alias(annotation)
    if annotation is not None and _lenient_issubclass(annotation, RootModel) and annotation is not RootModel:
        annotation = cast('type[RootModel[Any]]', annotation)
        root_field = annotation.model_fields['root']
        if init_state is not None:
            _warn_if_field_info_incomplete(root_field, f'{annotation.__name__}.root', init_state)
        root_annotation = root_field.annotation
        if root_annotation is not None:  # pragma: no branch
            annotation = root_annotation

    if any(isinstance(md, Json) for md in metadata):  # type: ignore[misc]
        return False

    origin = get_origin(annotation)

    # Check if annotation is of the form Annotated[type, metadata].
    if typing_objects.is_annotated(origin):
        # Return result of recursive call on inner type.
        inner, *meta = get_args(annotation)
        return _annotation_is_complex(inner, meta, init_state)

    if _lenient_issubclass(origin, Secret):
        return False

    return (
        _annotation_is_complex_inner(annotation)
        or _annotation_is_complex_inner(origin)
        or hasattr(origin, '__pydantic_core_schema__')
        or hasattr(origin, '__get_pydantic_core_schema__')
    )


def _get_field_annotation_and_metadata(field: FieldInfo) -> tuple[Any, list[Any]]:
    """Resolve a field's type alias and collect its outer Annotated metadata."""
    annotation = _resolve_type_alias(field.annotation)
    metadata = field.metadata
    origin = get_origin(annotation)
    if typing_objects.is_annotated(origin):
        annotation, *meta = get_args(annotation)
        # Build a new list rather than extending in place: `field.metadata` is shared
        # across instantiations, subclasses and rebuilds, so mutating it would append
        # the alias metadata again on every call.
        metadata = [*metadata, *meta]
    return annotation, metadata


def _get_field_metadata(field: FieldInfo) -> list[Any]:
    """Collect a field's metadata, including the outer Annotated metadata of its type alias."""
    return _get_field_annotation_and_metadata(field)[1]


def _annotation_is_complex_inner(annotation: type[Any] | None) -> bool:
    if _lenient_issubclass(annotation, (str, bytes)):
        return False

    return _lenient_issubclass(
        annotation, (BaseModel, Mapping, Sequence, AbstractSet, tuple, set, frozenset, deque)
    ) or is_dataclass(annotation)


def _union_is_complex(
    annotation: type[Any] | None,
    metadata: list[Any],
    init_state: InitState | None = None,
    _seen: tuple[Any, ...] = (),
) -> bool:
    """Check if a union type contains any complex types."""
    for arg in get_args(annotation):
        if arg in _seen:
            continue
        # Track the original member: resolving a generic alias rebuilds its union,
        # but aliases with the same origin and arguments still compare equal.
        seen = (*_seen, arg)
        arg = _resolve_type_alias(arg)
        if _annotation_is_complex(arg, metadata, init_state):
            return True
        # _annotation_is_complex doesn't handle bare Union types, including those
        # exposed by a type alias or Annotated[Union[X, Y], ...]. Recurse, but only
        # if no Annotated metadata suppresses complexity (e.g. Json).
        inner = _unwrap_union_member(arg)
        if is_union_origin(get_origin(inner)) and _union_is_complex(inner, metadata, init_state, seen):
            return True
    return False


def _unwrap_union_member(annotation: Any) -> Any:
    """Strip Annotated layers and the type aliases they wrap from a union member.

    Returns `None` if any layer's metadata suppresses complexity (e.g. Json).
    """
    while typing_objects.is_annotated(get_origin(annotation)):
        annotation, *meta = get_args(annotation)
        if any(isinstance(md, Json) for md in meta):  # type: ignore[misc]
            return None
        annotation = _resolve_type_alias(annotation)
    return annotation


def _union_has_strict_types(annotation: type[Any] | None) -> bool:
    """Check if a union type contains any strict-annotated types."""
    for arg in get_args(annotation):
        if typing_objects.is_annotated(get_origin(arg)):
            _, *meta = get_args(arg)
            if any(isinstance(m, Strict) for m in meta):
                return True
    return False


def _is_subtype_of(annotation: Any, types: tuple[Any, ...]) -> bool:
    """Check if a type annotation is a class that subclasses any of the specified types.

    Text and bytes types never match, since they are sequences themselves, but are treated as
    scalar values by the settings sources.
    """
    return not _lenient_issubclass(annotation, (str, bytes, bytearray)) and _lenient_issubclass(annotation, types)


def _annotation_contains_types(
    annotation: Any,
    types: tuple[Any, ...],
    is_include_origin: bool = True,
    is_strip_annotated: bool = False,
    is_instance: bool = False,
    collect: set[Any] | None = None,
    is_subtype: bool = False,
    _seen_aliases: tuple[Any, ...] = (),
) -> bool:
    """Check if a type annotation contains any of the specified types.

    With `is_subtype`, subclasses of the specified types match as well, so `tuple` matches
    `Sequence`, or `frozenset` matches `Set`.
    """
    if is_strip_annotated:
        annotation = _strip_annotated(annotation)
    resolved = _resolve_type_alias(annotation)
    if resolved is not annotation:
        # An alias already on the current path is recursive, so stop there. Only the current path is
        # tracked, so sibling specializations of the same alias are still inspected.
        return annotation not in _seen_aliases and _annotation_contains_types(
            resolved,
            types,
            is_include_origin=is_include_origin,
            is_strip_annotated=is_strip_annotated,
            is_instance=is_instance,
            collect=collect,
            is_subtype=is_subtype,
            _seen_aliases=(*_seen_aliases, annotation),
        )
    if is_include_origin is True:
        origin = get_origin(annotation)
        if origin in types or (is_subtype and _is_subtype_of(origin, types)):
            if collect is None:
                return True
            collect.add(annotation)
        if is_instance and any(isinstance(origin, type_) for type_ in types):
            if collect is None:
                return True
            collect.add(annotation)
    for type_ in get_args(annotation):
        if (
            _annotation_contains_types(
                type_,
                types,
                is_include_origin=True,
                is_strip_annotated=is_strip_annotated,
                is_instance=is_instance,
                collect=collect,
                is_subtype=is_subtype,
                _seen_aliases=_seen_aliases,
            )
            and collect is None
        ):
            return True
    if is_instance and any(isinstance(annotation, type_) for type_ in types):
        if collect is None:
            return True
        collect.add(annotation)
    if annotation in types or (is_subtype and _is_subtype_of(annotation, types)):
        if collect is not None:
            collect.add(annotation)
        return True
    return False


def _get_union_members(annotation: Any) -> tuple[Any, ...]:
    """Get the members of a union, flattening unions nested inside type aliases or `Annotated`.

    A non-union annotation is returned as its only member.
    """
    resolved = _strip_annotated(_resolve_type_alias(_strip_annotated(annotation)))
    if resolved is not annotation:
        return _get_union_members(resolved)
    if not is_union_origin(get_origin(annotation)):
        return (annotation,)
    return tuple(member for arg in get_args(annotation) for member in _get_union_members(arg))


def _strip_annotated(annotation: Any) -> Any:
    if typing_objects.is_annotated(get_origin(annotation)):
        return annotation.__origin__
    return annotation


def _annotation_enum_val_to_name(annotation: Any, value: Any) -> str | None:
    for type_ in (annotation, get_origin(annotation)):
        if _lenient_issubclass(type_, Enum):
            enum_type = cast('type[Enum]', type_)
            if value in enum_type.__members__.values():
                return enum_type(value).name
    for arg in get_args(annotation):
        enum_name = _annotation_enum_val_to_name(arg, value)
        if enum_name is not None:
            return enum_name
    return None


def _annotation_enum_name_to_val(annotation: Any, name: Any) -> Any:
    for type_ in (annotation, get_origin(annotation)):
        if _lenient_issubclass(type_, Enum):
            enum_type = cast('type[Enum]', type_)
            if name in enum_type.__members__:
                return enum_type[name]
    for arg in get_args(annotation):
        enum_val = _annotation_enum_name_to_val(arg, name)
        if enum_val is not None:
            return enum_val
    return None


def _literal_has_numeric_enum(annotation: type[Any] | None) -> bool:
    """Check if annotation is a Literal type containing numeric Enum members (IntEnum, (int, Enum), (float, Enum))."""
    if typing_objects.is_literal(get_origin(annotation)):
        return any(isinstance(arg, (int, float)) and isinstance(arg, Enum) for arg in get_args(annotation))
    # Handle Annotated wrapping, e.g. Annotated[Literal[IntEnum.member], Field(...)]
    if typing_objects.is_annotated(get_origin(annotation)):
        inner = get_args(annotation)[0]
        return _literal_has_numeric_enum(inner)
    # Handle Union/Optional wrapping, e.g. Optional[Literal[IntEnum.member]]
    if is_union_origin(get_origin(annotation)):
        return any(_literal_has_numeric_enum(arg) for arg in get_args(annotation))
    return False


def _is_model_or_dataclass(annotation: Any) -> bool:
    """Whether the annotation is a pydantic model or a pydantic dataclass, i.e. a type with nested fields."""
    return is_model_class(annotation) or is_pydantic_dataclass(annotation)


def _get_model_fields(model_cls: type[Any]) -> dict[str, FieldInfo]:
    """Get fields from a pydantic model or dataclass."""

    if is_pydantic_dataclass(model_cls) and hasattr(model_cls, '__pydantic_fields__'):
        return model_cls.__pydantic_fields__
    if is_model_class(model_cls):
        return model_cls.model_fields
    raise SettingsError(f'Error: {model_cls.__name__} is not subclass of BaseModel or pydantic.dataclasses.dataclass')


def _annotation_contains_decimal(annotation: Any, _seen: tuple[Any, ...] = ()) -> bool:
    """Whether `annotation` contains `Decimal`, including in the fields of nested models and pydantic dataclasses."""
    annotation = _resolve_type_alias(annotation)
    # Stop on recursive models and aliases, which would otherwise be inspected forever.
    if annotation in _seen:
        return False
    if _lenient_issubclass(annotation, Decimal):
        return True
    _seen = (*_seen, annotation)
    if _is_model_or_dataclass(annotation):
        return any(
            _annotation_contains_decimal(field.annotation, _seen) for field in _get_model_fields(annotation).values()
        )
    return any(_annotation_contains_decimal(arg, _seen) for arg in get_args(annotation))


def _annotation_has_uninspected_fields(annotation: Any, _seen: tuple[Any, ...] = ()) -> bool:
    """Whether `annotation` holds a structure whose fields are not inspected, so values under it are left as parsed."""
    annotation = _resolve_type_alias(annotation)
    if annotation in _seen:
        return False
    if (
        is_typeddict(annotation)
        or typing_objects.is_namedtuple(annotation)
        or (isinstance(annotation, type) and is_dataclass(annotation) and not is_pydantic_dataclass(annotation))
    ):
        return True
    _seen = (*_seen, annotation)
    if _is_model_or_dataclass(annotation):
        return any(
            _annotation_has_uninspected_fields(field.annotation, _seen)
            for field in _get_model_fields(annotation).values()
        )
    return any(_annotation_has_uninspected_fields(arg, _seen) for arg in get_args(annotation))


def _parse_json_float(value: str) -> Decimal | float:
    """`parse_float` for `json.loads` that keeps the precision of numbers bound for `Decimal` fields.

    Numbers outside the float range, or with more digits than Python's int digit limit, are read as floats,
    as when no `Decimal` field is involved, so validating them as `int` can't expand them into huge ints.
    """
    as_float = float(value)
    try:
        number = Decimal(value)
    except DecimalException:  # exponent beyond what `Decimal` supports
        return as_float
    max_digits = sys.get_int_max_str_digits()
    if (
        math.isinf(as_float)
        or (as_float == 0 and not number.is_zero())
        or (max_digits and len(number.as_tuple().digits) > max_digits)
    ):
        return as_float
    return number


def _decimals_to_floats(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, list):
        return [_decimals_to_floats(item) for item in value]
    if isinstance(value, dict):
        return {k: _decimals_to_floats(v) for k, v in value.items()}
    return value


def _expand_decimal_members(annotations: tuple[Any, ...]) -> tuple[Any, ...]:
    members: list[Any] = []
    for ann in annotations:
        if not _annotation_contains_decimal(ann):
            continue
        for member in _get_union_members(ann):
            if not _annotation_contains_decimal(member):
                continue
            if _lenient_issubclass(member, RootModel):
                members.extend(_expand_decimal_members((member.model_fields['root'].annotation,)))
            else:
                members.append(member)
    return tuple(members)


def _match_model_field_key(field_name: str, field_info: FieldInfo, key: str) -> bool:
    if key in (field_name, field_info.alias):
        return True
    validation_alias = field_info.validation_alias
    if isinstance(validation_alias, str):
        return validation_alias == key
    if isinstance(validation_alias, AliasChoices):
        return any(choice == key for choice in validation_alias.choices)
    return False


def _key_starts_alias_path(members: tuple[Any, ...], key: str) -> bool:
    """Whether `key` is the first segment of an `AliasPath` of a field of a model member."""
    for member in members:
        if _is_model_or_dataclass(member):
            for finfo in _get_model_fields(member).values():
                alias = finfo.validation_alias
                choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
                if any(isinstance(choice, AliasPath) and choice.path[0] == key for choice in choices):
                    return True
    return False


def _child_annotations_for_dict_key(members: tuple[Any, ...], key: str) -> tuple[Any, ...]:
    children: list[Any] = []
    for member in members:
        if _is_model_or_dataclass(member):
            for fname, finfo in _get_model_fields(member).items():
                if _match_model_field_key(fname, finfo, key):
                    children.append(finfo.annotation)
        elif _lenient_issubclass(get_origin(member), Mapping):
            children.append(get_args(member)[-1])
    return tuple(children)


def _child_annotations_for_list_index(members: tuple[Any, ...], index: int) -> tuple[Any, ...]:
    children: list[Any] = []
    for member in members:
        origin = get_origin(member)
        args = get_args(member)
        if origin is tuple:
            if len(args) == 2 and args[1] is Ellipsis:
                children.append(args[0])
            elif index < len(args):
                children.append(args[index])
        elif _lenient_issubclass(origin, (Sequence, AbstractSet, deque)):
            children.append(args[0])
    return tuple(children)


def _is_followable_member(member: Any) -> bool:
    """Whether the walk can descend into `member`; values under other shapes are left as parsed to keep precision."""
    origin = get_origin(member)
    return (
        _lenient_issubclass(member, Decimal)
        or _is_model_or_dataclass(member)
        or origin is tuple
        or _lenient_issubclass(origin, (Mapping, Sequence, AbstractSet, deque))
    )


def _restore_non_decimal_floats_for_annotations(value: Any, annotations: tuple[Any, ...]) -> Any:
    if not isinstance(value, (Decimal, list, dict)):
        return value
    members = _expand_decimal_members(annotations)
    if not members:
        if any(_annotation_has_uninspected_fields(ann) for ann in annotations):
            return value
        return _decimals_to_floats(value)
    if not all(_is_followable_member(member) for member in members):
        return value
    if isinstance(value, Decimal):
        return value if any(_lenient_issubclass(member, Decimal) for member in members) else float(value)
    if isinstance(value, list):
        return [
            _restore_non_decimal_floats_for_annotations(item, _child_annotations_for_list_index(members, idx))
            for idx, item in enumerate(value)
        ]
    return {
        k: v
        if _key_starts_alias_path(members, k)
        else _restore_non_decimal_floats_for_annotations(v, _child_annotations_for_dict_key(members, k))
        for k, v in value.items()
    }


def _restore_non_decimal_floats(value: Any, annotation: Any) -> Any:
    """Convert `Decimal` values parsed from JSON back to `float` where `annotation` does not expect `Decimal`."""
    return _restore_non_decimal_floats_for_annotations(value, (annotation,))


def _get_alias_names(
    field_name: str,
    field_info: FieldInfo,
    alias_path_args: dict[str, int | None] | None = None,
    case_sensitive: bool = True,
    populate_by_name: bool = False,
    validate_by_alias: bool = True,
) -> tuple[tuple[str, ...], bool]:
    """Get alias names for a field, handling alias paths and case sensitivity.

    With `validate_by_alias=False` pydantic ignores the aliases, so only the field name is returned.

    The first name is the key that sources pass the value to pydantic under.
    """
    from pydantic import AliasChoices, AliasPath

    alias_names: list[str] = []
    is_alias_path_only: bool = True
    if not validate_by_alias or not any((field_info.alias, field_info.validation_alias)):
        alias_names += [field_name]
        is_alias_path_only = False
    else:
        new_alias_paths: list[AliasPath] = []
        # Pydantic only validates input against `validation_alias` when it is set, so `alias` isn't an input name then
        alias = field_info.validation_alias if field_info.validation_alias is not None else field_info.alias
        if isinstance(alias, str):
            alias_names.append(alias)
            is_alias_path_only = False
        elif isinstance(alias, AliasChoices):
            for name in alias.choices:
                if isinstance(name, str):
                    alias_names.append(name)
                    is_alias_path_only = False
                else:
                    new_alias_paths.append(name)
        else:
            # Can't be `None`, the check above ensures one of the aliases is set
            new_alias_paths.append(cast(AliasPath, alias))
        for alias_path in new_alias_paths:
            name = cast(str, alias_path.path[0])
            name = _get_env_var_key(name, case_sensitive)
            if alias_path_args is not None:
                alias_path_args[name] = (
                    alias_path.path[1] if len(alias_path.path) > 1 and isinstance(alias_path.path[1], int) else None
                )
            if not alias_names and is_alias_path_only:
                alias_names.append(name)
        if populate_by_name and field_name not in alias_names:
            alias_names.append(field_name)
            is_alias_path_only = False
    if not case_sensitive:
        alias_names = [alias_name.lower() for alias_name in alias_names]
    return tuple(dict.fromkeys(alias_names)), is_alias_path_only


def _get_model_config(model: Any) -> Mapping[str, Any]:
    """Get the config of a pydantic model or pydantic dataclass."""
    return getattr(model, 'model_config', None) or getattr(model, '__pydantic_config__', {})


def _validate_by_alias_enabled(config: Mapping[str, Any]) -> bool:
    """Whether fields can be populated by their aliases. pydantic defaults `validate_by_alias` to True."""
    return config.get('validate_by_alias') is not False


def _validate_by_name_enabled(config: Mapping[str, Any]) -> bool:
    """Whether fields can be populated by their name, resolved the same way pydantic resolves its config.

    pydantic < 2.14 wrote the resolved `validate_by_name` back into `model_config`, but newer versions leave
    `model_config` as declared, so the `populate_by_name` fallback and the `validate_by_alias=False` implication
    have to be applied here.
    """
    validate_by_name = config.get('validate_by_name')
    if validate_by_name is not None:
        return validate_by_name
    populate_by_name = config.get('populate_by_name')
    if populate_by_name is not None:
        return populate_by_name
    return config.get('validate_by_alias') is False


def _is_function(obj: Any) -> bool:
    """Check if an object is a function."""
    from types import BuiltinFunctionType, FunctionType

    return isinstance(obj, (FunctionType, BuiltinFunctionType))


__all__ = [
    'InitState',
    '_annotation_contains_decimal',
    '_annotation_contains_types',
    '_annotation_enum_name_to_val',
    '_annotation_enum_val_to_name',
    '_annotation_is_complex',
    '_annotation_is_complex_inner',
    '_as_list',
    '_get_alias_names',
    '_get_env_var_key',
    '_get_model_fields',
    '_get_union_members',
    '_is_function',
    '_is_model_or_dataclass',
    '_literal_has_numeric_enum',
    '_parse_env_none_str',
    '_parse_json_float',
    '_resolve_config_file',
    '_resolve_setting',
    '_resolve_type_alias',
    '_restore_non_decimal_floats',
    '_strip_annotated',
    '_union_has_strict_types',
    '_union_is_complex',
    '_warn_if_field_info_incomplete',
    'parse_env_vars',
]

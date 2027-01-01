import logging
import os
import types
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, NamedTuple, TypeVar, _Final, _GenericAlias  # type: ignore [attr-defined]

from pydantic import ValidationInfo

logger = logging.getLogger('pydantic_settings')

_DEBUG_ENV_VAR = 'PYDANTIC_SETTINGS_DEBUG'

KeyType = TypeVar('KeyType')


class _ValidationCall(NamedTuple):
    options: dict[str, Any]
    target: type[Any] | None = None
    in_init: type[Any] | None = None


_NO_VALIDATION_CALL = _ValidationCall({})

_validation_call: ContextVar[_ValidationCall] = ContextVar('_validation_call', default=_NO_VALIDATION_CALL)


@contextmanager
def _use_validation_call(call: _ValidationCall) -> Iterator[None]:
    token = _validation_call.set(call)
    try:
        yield
    finally:
        _validation_call.reset(token)


def _get_validation_options(settings_cls: type[Any]) -> dict[str, Any]:
    call = _validation_call.get()
    return call.options if call.target is settings_cls else {}


def _validate_settings_field(
    settings_cls: type[Any], value: Any, handler: Callable[[Any], Any], info: ValidationInfo
) -> Any:
    call = _validation_call.get()
    if info.mode != 'python':
        call = _NO_VALIDATION_CALL
    target = None if call.in_init is settings_cls else settings_cls
    with _use_validation_call(_ValidationCall(call.options, target=target)):
        return handler(value)


def _settings_json_schema(ref: str, schema: Any, handler: Callable[[Any], Any]) -> Any:
    return handler(schema if 'ref' in schema else {**schema['schema'], 'ref': ref})


def _effective_strict(settings_cls: type[Any], config: Mapping[str, Any]) -> bool | None:
    return _get_validation_options(settings_cls).get('strict', config.get('strict'))


def _settings_debug_enabled() -> bool:
    """Whether settings source debugging is enabled via the `PYDANTIC_SETTINGS_DEBUG` env var."""
    return os.environ.get(_DEBUG_ENV_VAR, '').strip().lower() in ('1', 'true', 'yes', 'on')


def _debug_logging_enabled() -> bool:
    """Whether settings source debugging is enabled and the `pydantic_settings` logger emits debug records."""
    return _settings_debug_enabled() and logger.isEnabledFor(logging.DEBUG)


_PATH_TYPE_LABELS: tuple[tuple[str, str], ...] = (
    ('is_dir', 'directory'),
    ('is_file', 'file'),
    ('is_mount', 'mount point'),
    ('is_symlink', 'symlink'),
    ('is_block_device', 'block device'),
    ('is_char_device', 'char device'),
    ('is_fifo', 'FIFO'),
    ('is_socket', 'socket'),
)


def path_type_label(p: Path) -> str:
    """
    Find out what sort of thing a path is.
    """
    assert p.exists(), 'path does not exist'
    for method_name, name in _PATH_TYPE_LABELS:
        if getattr(p, method_name)():
            return name

    return 'unknown'  # pragma: no cover


def _lenient_issubclass(cls: Any, class_or_tuple: Any) -> bool:
    return isinstance(cls, type) and issubclass(cls, class_or_tuple)


_WithArgsTypes = (_GenericAlias, types.GenericAlias, types.UnionType)
_typing_base: Any = _Final  # pyright: ignore[reportAttributeAccessIssue]


def deep_update(mapping: dict[KeyType, Any], *updating_mappings: dict[KeyType, Any]) -> dict[KeyType, Any]:
    """Recursively merge `updating_mappings` into a shallow copy of `mapping`.

    Nested dictionaries are merged; any other value from a later mapping replaces the existing one.
    """
    updated_mapping = mapping.copy()
    for updating_mapping in updating_mappings:
        for k, v in updating_mapping.items():
            if k in updated_mapping and isinstance(updated_mapping[k], dict) and isinstance(v, dict):
                updated_mapping[k] = deep_update(updated_mapping[k], v)
            else:
                updated_mapping[k] = v
    return updated_mapping

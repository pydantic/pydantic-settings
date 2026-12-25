import logging
import os
import types
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, TypeVar, _Final, _GenericAlias  # type: ignore [attr-defined]

logger = logging.getLogger('pydantic_settings')

_DEBUG_ENV_VAR = 'PYDANTIC_SETTINGS_DEBUG'

KeyType = TypeVar('KeyType')

_call_validation_options: ContextVar[tuple[type[Any], dict[str, Any]] | None] = ContextVar(
    '_call_validation_options', default=None
)


@contextmanager
def _forward_validation_options(settings_cls: type[Any], **options: Any) -> Iterator[None]:
    forwarded = {key: value for key, value in options.items() if value is not None}
    token = _call_validation_options.set((settings_cls, forwarded))
    try:
        yield
    finally:
        _call_validation_options.reset(token)


def _get_validation_options(settings_cls: type[Any]) -> dict[str, Any]:
    current = _call_validation_options.get()
    if current is None or current[0] is not settings_cls:
        return {}
    return current[1]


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

"""Secrets file settings source."""

from __future__ import annotations as _annotations

import logging
import os
import stat
import warnings
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
)

from pydantic.fields import FieldInfo

from pydantic_settings.utils import _settings_debug_enabled, logger, path_type_label

from ...exceptions import SettingsError
from ..base import PydanticBaseEnvSettingsSource
from ..types import EnvPrefixTarget, PathType
from ..utils import InitState

if TYPE_CHECKING:
    from pydantic_settings.main import BaseSettings


class SecretsSettingsSource(PydanticBaseEnvSettingsSource):
    """
    Source class for loading settings values from secret files.
    """

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        secrets_dir: PathType | None = None,
        case_sensitive: bool | None = None,
        env_prefix: str | None = None,
        env_prefix_target: EnvPrefixTarget | None = None,
        env_ignore_empty: bool | None = None,
        env_parse_none_str: str | None = None,
        env_parse_enums: bool | None = None,
        _init_state: InitState | None = None,
        env_nested_delimiter: str | None = None,
        env_nested_max_split: int | None = None,
    ) -> None:
        super().__init__(
            settings_cls,
            case_sensitive,
            env_prefix,
            env_prefix_target,
            env_ignore_empty,
            env_parse_none_str,
            env_parse_enums,
            _init_state,
        )
        self.secrets_dir = secrets_dir if secrets_dir is not None else self.config.get('secrets_dir')
        # not used by this source, but kept for sources that wrap it, like NestedSecretsSettingsSource
        self.env_nested_delimiter = (
            env_nested_delimiter if env_nested_delimiter is not None else self.config.get('env_nested_delimiter')
        )
        self.env_nested_max_split = (
            env_nested_max_split if env_nested_max_split is not None else self.config.get('env_nested_max_split')
        )

    def __call__(self) -> dict[str, Any]:
        """
        Build fields from "secrets" files.
        """
        secrets: dict[str, str | None] = {}

        if self.secrets_dir is None:
            return secrets

        secrets_dirs = [self.secrets_dir] if isinstance(self.secrets_dir, (str, os.PathLike)) else self.secrets_dir
        secrets_paths = [Path(p).expanduser() for p in secrets_dirs]
        self.secrets_paths = []

        for path in secrets_paths:
            if not path.exists():
                # No `stacklevel`: this source is reached at different depths — via
                # `Settings()` (through `_settings_build_values`) or by instantiating
                # the source directly — so no fixed value attributes the warning to
                # user code in both cases.
                warnings.warn(f'directory "{path}" does not exist')  # noqa: B028
            else:
                self.secrets_paths.append(path)

        if not len(self.secrets_paths):
            return secrets

        for path in self.secrets_paths:
            if not path.is_dir():
                raise SettingsError(f'secrets_dir must reference a directory, not a {path_type_label(path)}')

        # resolved once here, used to check that every secret file stays inside its directory
        self._resolved_secrets_paths = {path: path.resolve() for path in self.secrets_paths}

        return super().__call__()

    @classmethod
    def find_case_path(cls, dir_path: Path, file_name: str, case_sensitive: bool) -> Path | None:
        """
        Find a file within path's directory matching filename, optionally ignoring case.

        Args:
            dir_path: Directory path.
            file_name: File name.
            case_sensitive: Whether to search for file name case sensitively.

        Returns:
            Whether file path or `None` if file does not exist in directory.
        """
        for f in dir_path.iterdir():
            if f.name == file_name or (not case_sensitive and f.name.lower() == file_name.lower()):
                return f
        return None

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        """
        Gets the value for field from secret file and a flag to determine whether value is complex.

        Args:
            field: The field.
            field_name: The field name.

        Returns:
            A tuple that contains the value (`None` if the file does not exist), key, and
                a flag to determine whether value is complex.
        """

        debug = _settings_debug_enabled() and logger.isEnabledFor(logging.DEBUG)

        for field_key, env_name, value_is_complex in self._extract_field_info(field, field_name):
            # paths reversed to match the last-wins behaviour of `env_file`
            for secrets_path in reversed(self.secrets_paths):
                path = self.find_case_path(secrets_path, env_name, self.case_sensitive)
                if not path:
                    # path does not exist, we currently don't return a warning for this
                    if debug:
                        logger.debug('Secret file not found, skipping: %s', (secrets_path / env_name).resolve())
                    continue

                try:
                    # strict: a link that cannot be examined (e.g. through a path longer than
                    # PATH_MAX) must not be taken as a plain name, which would hide its target
                    resolved_path = path.resolve(strict=True)
                except (OSError, RuntimeError) as e:
                    # e.g. a symlink loop, which raises `RuntimeError` on Python < 3.13
                    warnings.warn(
                        f'attempted to load secret file "{path}" but it could not be resolved: {e}',
                        stacklevel=4,
                    )
                    continue

                resolved_secrets_path = self._resolved_secrets_paths[secrets_path]
                if resolved_secrets_path not in resolved_path.parents:
                    warnings.warn(
                        f'attempted to load secret file "{path}" but it resolves outside of "{secrets_path}".',
                        stacklevel=4,
                    )
                    continue
                if resolved_path.is_file():
                    if debug:
                        logger.debug('Loading secret file: %s', resolved_path)
                    # The resolved path is read, so the file read is the file checked above.
                    value = _decode_secret(_read_secret_file(resolved_secrets_path, resolved_path))
                    return value.strip(), field_key, value_is_complex
                warnings.warn(
                    f'attempted to load secret file "{path}" but found a {path_type_label(resolved_path)} instead.',
                    stacklevel=4,
                )

        return None, field_key, value_is_complex

    def __repr__(self) -> str:
        return f'{self.__class__.__name__}(secrets_dir={self.secrets_dir!r})'


# Opening each component below the secrets directory relative to its parent, without following
# links, needs dir_fd support and these flags (POSIX). Elsewhere the resolved path is opened as is.
_OPEN_BENEATH = all(hasattr(os, f) for f in ('O_DIRECTORY', 'O_NOFOLLOW', 'O_NONBLOCK')) and (
    os.open in os.supports_dir_fd
)


def _read_secret_file(root: Path, path: Path, size: int = -1) -> bytes:
    """Read at most `size` bytes (all with -1) of `path`, a resolved file inside the resolved `root`.

    Where supported, `path` is opened one component at a time from `root` without following
    symbolic links, so a component swapped for a link after `path` was resolved makes the open
    fail instead of leading outside `root`.
    """
    if _OPEN_BENEATH:
        *dirs, name = path.relative_to(root).parts
        dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in dirs:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            # O_NONBLOCK: a FIFO swapped in for the file must not block the open
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    else:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
    with open(fd, 'rb') as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SettingsError(f'secret file "{path}" is not a regular file')
        return f.read(size)


def _decode_secret(data: bytes) -> str:
    # Same as `read_text(encoding='utf-8')`: an explicit encoding, as the locale default would
    # corrupt UTF-8 secrets on a non-UTF-8 Windows code page, and universal newlines.
    return data.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')

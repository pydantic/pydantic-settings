import os
import warnings
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Optional

from ...exceptions import SettingsError
from ...utils import path_type_label
from ..base import PydanticBaseSettingsSource
from ..utils import InitState, parse_env_vars
from .env import EnvSettingsSource
from .secrets import SecretsSettingsSource, _decode_secret, _read_secret_file

if TYPE_CHECKING:
    from ...main import BaseSettings
    from ...sources import PathType


SECRETS_DIR_MAX_SIZE = 16 * 2**20  # 16 MiB seems to be a reasonable default
SECRETS_DIR_MAX_ENTRIES = 10_000  # bounds the walk through repeated directory links


class NestedSecretsSettingsSource(EnvSettingsSource):
    def __init__(
        self,
        file_secret_settings: PydanticBaseSettingsSource | SecretsSettingsSource,
        secrets_dir: Optional['PathType'] = None,
        secrets_dir_missing: Literal['ok', 'warn', 'error'] | None = None,
        secrets_dir_max_size: int | None = None,
        secrets_case_sensitive: bool | None = None,
        secrets_prefix: str | None = None,
        secrets_nested_delimiter: str | None = None,
        secrets_nested_subdir: bool | None = None,
        # args for compatibility with SecretsSettingsSource, don't use directly
        case_sensitive: bool | None = None,
        env_prefix: str | None = None,
        _init_state: InitState | None = None,
    ) -> None:
        # We allow the first argument to be settings_cls like original
        # SecretsSettingsSource. However, it is recommended to pass
        # SecretsSettingsSource instance instead (as it is shown in usage examples),
        # otherwise `_secrets_dir` arg passed to Settings() constructor will be ignored.
        settings_cls: type[BaseSettings] = getattr(
            file_secret_settings,
            'settings_cls',
            file_secret_settings,  # type: ignore[arg-type]
        )
        # config options, the wrapped source's (which include those passed to Settings()) taking
        # precedence over model_config
        conf = settings_cls.model_config
        self.secrets_dir: PathType | None = first_not_none(
            secrets_dir,
            getattr(file_secret_settings, 'secrets_dir', None),
            conf.get('secrets_dir'),
        )
        self.secrets_dir_missing: Literal['ok', 'warn', 'error'] = first_not_none(
            secrets_dir_missing,
            conf.get('secrets_dir_missing'),
            'warn',
        )
        if self.secrets_dir_missing not in ('ok', 'warn', 'error'):
            raise SettingsError(f'invalid secrets_dir_missing value: {self.secrets_dir_missing}')
        self.secrets_dir_max_size: int = first_not_none(
            secrets_dir_max_size,
            conf.get('secrets_dir_max_size'),
            SECRETS_DIR_MAX_SIZE,
        )
        self.case_sensitive: bool = first_not_none(
            secrets_case_sensitive,
            conf.get('secrets_case_sensitive'),
            case_sensitive,
            getattr(file_secret_settings, 'case_sensitive', None),
            conf.get('case_sensitive'),
            False,
        )
        self.secrets_prefix: str = first_not_none(
            secrets_prefix,
            conf.get('secrets_prefix'),
            env_prefix,
            getattr(file_secret_settings, 'env_prefix', None),
            conf.get('env_prefix'),
            '',
        )

        # nested options
        self.secrets_nested_delimiter: str | None = first_not_none(
            secrets_nested_delimiter,
            conf.get('secrets_nested_delimiter'),
            getattr(file_secret_settings, 'env_nested_delimiter', None),
            conf.get('env_nested_delimiter'),
        )
        self.secrets_nested_subdir: bool = first_not_none(
            secrets_nested_subdir,
            conf.get('secrets_nested_subdir'),
            False,
        )
        if self.secrets_nested_subdir:
            if secrets_nested_delimiter or conf.get('secrets_nested_delimiter'):
                raise SettingsError('Options secrets_nested_delimiter and secrets_nested_subdir are mutually exclusive')
            self.secrets_nested_delimiter = os.sep

        # ensure valid secrets_path
        if self.secrets_dir is None:
            paths = []
        elif isinstance(self.secrets_dir, (Path, str)):
            paths = [self.secrets_dir]
        else:
            paths = list(self.secrets_dir)
        self.secrets_paths: list[Path] = [Path(p).expanduser().resolve() for p in paths]
        for path in self.secrets_paths:
            self.validate_secrets_path(path)

        # construct parent, inheriting the init state of the wrapped source if not provided
        super().__init__(
            settings_cls,
            case_sensitive=self.case_sensitive,
            env_prefix=self.secrets_prefix,
            env_prefix_target=getattr(file_secret_settings, 'env_prefix_target', None),
            env_nested_delimiter=self.secrets_nested_delimiter,
            env_nested_max_split=getattr(file_secret_settings, 'env_nested_max_split', None),
            env_ignore_empty=False,  # match SecretsSettingsSource behaviour
            env_parse_enums=True,  # we can pass everything here, it will still behave as "True"
            env_parse_none_str=None,  # match SecretsSettingsSource behaviour
            _init_state=_init_state if _init_state is not None else getattr(file_secret_settings, '_init_state', None),
        )
        self.env_parse_none_str = None  # update manually because of None

    def _load_env_vars(self) -> Mapping[str, str | None]:
        # Overridden so that the base implementation never runs: secrets come from files,
        # not ``os.environ``, so the case-insensitivity of the Windows environment must not
        # be applied here. NTFS preserves filename case, and the downgrade would silently
        # ignore ``secrets_case_sensitive=True``. ``DotEnvSettingsSource`` overrides this
        # method for the same reason.
        self.env_parse_none_str = None  # match SecretsSettingsSource behaviour

        # Normalize each directory before merging so that the last directory wins. Merging
        # raw filenames first would keep the earlier key's insertion position, so a later
        # ``TOKEN`` could not displace an earlier ``token`` once names are case-folded.
        secrets: dict[str, str | None] = {}
        for path in self.secrets_paths:
            secrets.update(
                parse_env_vars(
                    self.load_secrets(path, self.secrets_dir_max_size),
                    self.case_sensitive,
                    self.env_ignore_empty,
                    self.env_parse_none_str,
                )
            )
        return secrets

    def validate_secrets_path(self, path: Path) -> None:
        if not path.exists():
            if self.secrets_dir_missing == 'ok':
                pass
            elif self.secrets_dir_missing == 'warn':
                warnings.warn(f'directory "{path}" does not exist', stacklevel=2)
            elif self.secrets_dir_missing == 'error':
                raise SettingsError(f'directory "{path}" does not exist')
            else:  # pragma: no cover
                raise ValueError  # unreachable, checked before
        else:
            if not path.is_dir():
                raise SettingsError(f'secrets_dir must reference a directory, not a {path_type_label(path)}')
            secrets_dir_size = 0
            for _, resolved in self._iter_secret_files(path):
                secrets_dir_size += resolved.stat().st_size
                if secrets_dir_size > self.secrets_dir_max_size:
                    raise SettingsError(f'secrets_dir size is above {self.secrets_dir_max_size} bytes')

    @staticmethod
    def _iter_secret_files(path: Path) -> Iterator[tuple[Path, Path]]:
        """Yield the secret files contained in ``path``, as ``(entry, resolved)`` pairs.

        ``path`` is expected to already be resolved. The directory tree is walked
        explicitly so that symbolic links are handled safely:

        * a file is only yielded if its real location stays within ``path``; entries
          that resolve outside of it (e.g. through a symbolic link), or that cannot be
          resolved strictly, are skipped, so they neither contribute to the
          ``secrets_dir_max_size`` accounting nor get loaded. ``entry`` names the
          secret, but callers must stat and read ``resolved``, the path that was checked;
        * a symbolic link back to a directory on the current recursion path is not
          followed, so cyclic symlinks cannot make the walk loop. A directory reached
          through several links (e.g. the ``..data`` link of a Kubernetes secret
          volume) is walked under each of its names;
        * hidden entries (names starting with ``.``) are skipped, as the recursive
          glob used before did, so Kubernetes' ``..data`` and ``..<timestamp>``
          directories are not loaded as secrets;
        * at most ``SECRETS_DIR_MAX_ENTRIES`` listed names, hidden ones included, are
          examined, so a tree of links that multiplies the walk cannot make it run
          unbounded, even when it holds no data for ``secrets_dir_max_size`` to catch;
        * an entry the OS cannot ``stat`` (e.g. a chain of more links than it follows)
          is skipped before it is resolved, as ``Path.resolve()`` follows any number
          of links.

        Because the size check and the loader share this iterator, they always see
        the same set of files.
        """
        entries_seen = 0

        def walk(directory: Path, ancestors: frozenset[Path]) -> Iterator[tuple[Path, Path]]:
            nonlocal entries_seen
            try:
                entries = sorted(directory.iterdir())
            except OSError:
                return
            for entry in entries:
                # counted before the hidden-name skip: a directory of hidden names reached
                # through many links is still listed under each of them
                entries_seen += 1
                if entries_seen > SECRETS_DIR_MAX_ENTRIES:
                    raise SettingsError(f'secrets_dir has more than {SECRETS_DIR_MAX_ENTRIES} entries')
                if entry.name.startswith('.'):
                    continue
                try:
                    # the OS bounds the links it follows, Path.resolve() does not
                    entry.stat()
                    # strict: a link that cannot be examined (e.g. through a path longer than
                    # PATH_MAX) must not be taken as a plain name, which would hide its target
                    resolved = entry.resolve(strict=True)
                except (OSError, RuntimeError):
                    # Python < 3.13 raises RuntimeError on a symlink loop
                    continue
                if resolved.is_dir():
                    # Only descend into directories that stay within secrets_dir.
                    # A symlinked directory pointing outside of ``path`` is not
                    # followed at all, so we never walk (potentially large) external
                    # trees and never read files from outside secrets_dir.
                    if (resolved == path or path in resolved.parents) and resolved not in ancestors:
                        yield from walk(entry, ancestors | {resolved})
                elif resolved.is_file() and path in resolved.parents:
                    # Defense in depth: a file whose real location escapes
                    # secrets_dir (e.g. a symlink pointing outside of ``path``) is
                    # skipped from both the size accounting and the load.
                    yield entry, resolved

        yield from walk(path, frozenset({path}))

    @classmethod
    def load_secrets(cls, path: Path, max_size: int | None = None) -> dict[str, str]:
        # ``max_size`` is enforced on the bytes actually read: files can change after
        # ``validate_secrets_path`` measured them.
        secrets: dict[str, str] = {}
        remaining = max_size
        for entry, resolved in cls._iter_secret_files(path):
            data = _read_secret_file(path, resolved, -1 if remaining is None else remaining + 1)
            if remaining is not None:
                remaining -= len(data)
                if remaining < 0:
                    raise SettingsError(f'secrets_dir size is above {max_size} bytes')
            secrets[str(entry.relative_to(path))] = _decode_secret(data).strip()
        return secrets

    def __repr__(self) -> str:
        return f'NestedSecretsSettingsSource(secrets_dir={self.secrets_dir!r})'


def first_not_none(*objs: Any) -> Any:
    return next(filter(lambda o: o is not None, objs), None)

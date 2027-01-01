from __future__ import annotations as _annotations

import asyncio
import inspect
import re
import threading
import warnings
from argparse import Namespace
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, ClassVar, Literal, Self, TextIO, TypeVar, cast, get_args, get_origin
from weakref import WeakKeyDictionary

from pydantic import AliasChoices, AliasPath, ConfigDict
from pydantic._internal._config import config_keys
from pydantic._internal._utils import is_model_class
from pydantic.dataclasses import is_pydantic_dataclass
from pydantic.fields import FieldInfo
from pydantic.main import BaseModel

from .exceptions import SettingsError
from .sources import (
    ENV_FILE_SENTINEL,
    CliSettingsSource,
    ConfigFileSourceType,
    DefaultSettingsSource,
    DotenvFiltering,
    DotEnvSettingsSource,
    DotenvType,
    EnvPrefixTarget,
    EnvSettingsSource,
    InitSettingsSource,
    JsonConfigSettingsSource,
    NestedSecretsSettingsSource,
    PathType,
    PydanticBaseSettingsSource,
    PydanticModel,
    PyprojectTomlConfigSettingsSource,
    SecretsSettingsSource,
    TomlConfigSettingsSource,
    YamlConfigSettingsSource,
    get_subcommand,
)
from .sources.base import _unwrap_optional_annotation
from .sources.utils import (
    InitState,
    _get_alias_names,
    _get_model_config,
    _get_model_fields,
    _is_model_or_dataclass,
    _resolve_setting,
    _resolve_type_alias,
    _strip_annotated,
    _validate_by_alias_enabled,
    _validate_by_name_enabled,
    _warn_if_field_info_incomplete,
)
from .utils import _debug_logging_enabled, _lenient_issubclass, deep_update, logger

T = TypeVar('T')

_settings_cache: WeakKeyDictionary[type[BaseSettings], BaseSettings] = WeakKeyDictionary()
_settings_cache_locks: WeakKeyDictionary[type[BaseSettings], threading.Lock] = WeakKeyDictionary()
_settings_cache_guard = threading.Lock()


class SettingsConfigDict(ConfigDict, total=False):
    case_sensitive: bool
    nested_model_default_partial_update: bool | None
    env_prefix: str
    env_prefix_target: EnvPrefixTarget
    env_file: DotenvType | None
    env_file_encoding: str | None
    dotenv_filtering: DotenvFiltering | None
    env_ignore_empty: bool
    env_nested_delimiter: str | None
    env_nested_max_split: int | None
    env_parse_none_str: str | None
    env_parse_enums: bool | None
    cli_prog_name: str | None
    cli_parse_args: bool | list[str] | tuple[str, ...] | None
    cli_parse_none_str: str | None
    cli_hide_none_type: bool
    cli_avoid_json: bool
    cli_enforce_required: bool
    cli_use_class_docs_for_groups: bool
    cli_show_env_vars: bool
    cli_exit_on_error: bool
    cli_prefix: str
    cli_flag_prefix_char: str
    cli_implicit_flags: bool | Literal['dual', 'toggle'] | None
    cli_ignore_unknown_args: bool | None
    cli_kebab_case: bool | Literal['all', 'no_enums'] | None
    cli_shortcuts: Mapping[str, str | list[str]] | None
    secrets_dir: PathType | None
    secrets_dir_missing: Literal['ok', 'warn', 'error'] | None
    secrets_dir_max_size: int | None
    secrets_case_sensitive: bool | None
    secrets_prefix: str | None
    secrets_nested_delimiter: str | None
    secrets_nested_subdir: bool | None
    json_file: ConfigFileSourceType | None
    json_file_encoding: str | None
    yaml_file: ConfigFileSourceType | None
    yaml_file_encoding: str | None
    yaml_config_section: str | None
    """
    Specifies the section in a YAML file from which to load the settings.
    Supports dot-notation for nested paths (e.g., 'config.app.settings').
    If provided, the settings will be loaded from the specified section.
    This is useful when the YAML file contains multiple configuration sections
    and you only want to load a specific subset into your settings model.
    """

    env_file_depth: int
    """
    Number of levels **up** from the current working directory to attempt to find the env file.

    This is only used when the env file is not found in the current working directory.
    """

    pyproject_toml_depth: int
    """
    Number of levels **up** from the current working directory to attempt to find a pyproject.toml
    file.

    This is only used when a pyproject.toml file is not found in the current working directory.
    """

    pyproject_toml_table_header: tuple[str, ...]
    """
    Header of the TOML table within a pyproject.toml file to use when filling variables.
    This is supplied as a `tuple[str, ...]` instead of a `str` to accommodate for headers
    containing a `.`.

    For example, `toml_table_header = ("tool", "my.tool", "foo")` can be used to fill variable
    values from a table with header `[tool."my.tool".foo]`.

    To use the root table, exclude this config setting or provide an empty tuple.
    """

    toml_file: ConfigFileSourceType | None

    toml_table_header: tuple[str, ...]
    """
    Header of the TOML table in a TOML file to use when filling variables.
    Similar to `pyproject_toml_table_header`, but for generic TOML file handling.

    Default is to use the root table, i.e. no table header.
    """
    enable_decoding: bool


# Extend `config_keys` by pydantic settings config keys to
# support setting config through class kwargs.
# Pydantic uses `config_keys` in `pydantic._internal._config.ConfigWrapper.for_model`
# to extract config keys from model kwargs, So, by adding pydantic settings keys to
# `config_keys`, they will be considered as valid config keys and will be collected
# by Pydantic.
config_keys |= set(SettingsConfigDict.__annotations__.keys())


class BaseSettings(BaseModel):
    """
    Base class for settings, allowing values to be overridden by environment variables.

    This is useful in production for secrets you do not wish to save in code, it plays nicely with docker(-compose),
    Heroku and any 12 factor app design.

    All the below attributes can be set via `model_config`.

    Args:
        _case_sensitive: Whether environment and CLI variable names should be read with case-sensitivity.
            Defaults to `None`.
        _nested_model_default_partial_update: Whether to allow partial updates on nested model default object fields.
            Defaults to `False`.
        _env_prefix: Prefix for all environment variables. Defaults to `None`.
        _env_prefix_target: Targets to which `_env_prefix` is applied. Default: `variable`.
        _env_file: The env file(s) to load settings values from. Defaults to `Path('')`, which
            means that the value from `model_config['env_file']` should be used. You can also pass
            `None` to indicate that environment variables should not be loaded from an env file.
        _env_file_encoding: The env file encoding, e.g. `'latin-1'`. Defaults to `None`.
        _env_file_depth: The number of parent directories of the current working directory to
            search for the env file if it is not found there. Defaults to `0` (no search).
        _env_ignore_empty: Ignore environment variables where the value is an empty string. Default to `False`.
        _env_nested_delimiter: The nested env values delimiter. Defaults to `None`.
        _env_nested_max_split: The nested env values maximum nesting. Defaults to `None`, which means no limit.
        _env_parse_none_str: The env string value that should be parsed (e.g. "null", "void", "None", etc.)
            into `None` type(None). Defaults to `None` type(None), which means no parsing should occur.
        _env_parse_enums: Parse enum field names to values. Defaults to `None.`, which means no parsing should occur.
        _cli_prog_name: The CLI program name to display in help text. Defaults to `None` if _cli_parse_args is `None`.
            Otherwise, defaults to sys.argv[0].
        _cli_parse_args: The list of CLI arguments to parse. Defaults to None.
            If set to `True`, defaults to sys.argv[1:].
        _cli_settings_source: Override the default CLI settings source with a user defined instance. Defaults to None.
        _cli_parse_none_str: The CLI string value that should be parsed (e.g. "null", "void", "None", etc.) into
            `None` type(None). Defaults to _env_parse_none_str value if set. Otherwise, defaults to "null" if
            _cli_avoid_json is `False`, and "None" if _cli_avoid_json is `True`.
        _cli_hide_none_type: Hide `None` values in CLI help text. Defaults to `False`.
        _cli_avoid_json: Avoid complex JSON objects in CLI help text. Defaults to `False`.
        _cli_enforce_required: Enforce required fields at the CLI. Defaults to `False`.
        _cli_use_class_docs_for_groups: Use class docstrings in CLI group help text instead of field descriptions.
            Defaults to `False`.
        _cli_show_env_vars: Show resolved environment variable names in CLI help text. Defaults to `False`.
        _cli_exit_on_error: Determines whether or not the internal parser exits with error info when an error occurs.
            Defaults to `True`.
        _cli_prefix: The root parser command line arguments prefix. Defaults to "".
        _cli_flag_prefix_char: The flag prefix character to use for CLI optional arguments. Defaults to '-'.
        _cli_implicit_flags: Controls how `bool` fields are exposed as CLI flags.

            - False (default): no implicit flags are generated; booleans must be set explicitly (e.g. --flag=true).
            - True / 'dual': optional boolean fields generate both positive and negative forms (--flag and --no-flag).
            - 'toggle': required boolean fields remain in 'dual' mode, while optional boolean fields generate a single
              flag aligned with the default value (if default=False, expose --flag; if default=True, expose --no-flag).
        _cli_ignore_unknown_args: Whether to ignore unknown CLI args and parse only known ones. Defaults to `False`.
        _cli_kebab_case: CLI args use kebab case. Defaults to `False`.
        _cli_shortcuts: Mapping of target field name to alias names. Defaults to `None`.
        _secrets_dir: The secret files directory or a sequence of directories. Defaults to `None`.
        _build_sources: Pre-initialized sources and init kwargs to use for building instantiation values.
            Defaults to `None`.
    """

    # Note: when adding new parameters, make sure to use `object` instead of `Any` to avoid issues with the Mypy plugin
    # when used with `--disallow-any-explicit`. If `Any` needs to be used as a generic parameter for variance (e.g. in `_build_sources`),
    # make sure to update the Pydantic Mypy plugin accordingly.
    def __init__(
        __pydantic_self__,
        _case_sensitive: bool | None = None,
        _nested_model_default_partial_update: bool | None = None,
        _env_prefix: str | None = None,
        _env_prefix_target: EnvPrefixTarget | None = None,
        _env_file: DotenvType | None = ENV_FILE_SENTINEL,
        _env_file_encoding: str | None = None,
        _env_file_depth: int | None = None,
        _env_ignore_empty: bool | None = None,
        _env_nested_delimiter: str | None = None,
        _env_nested_max_split: int | None = None,
        _env_parse_none_str: str | None = None,
        _env_parse_enums: bool | None = None,
        _cli_prog_name: str | None = None,
        _cli_parse_args: bool | list[str] | tuple[str, ...] | None = None,
        _cli_settings_source: CliSettingsSource[Any] | None = None,
        _cli_parse_none_str: str | None = None,
        _cli_hide_none_type: bool | None = None,
        _cli_avoid_json: bool | None = None,
        _cli_enforce_required: bool | None = None,
        _cli_use_class_docs_for_groups: bool | None = None,
        _cli_show_env_vars: bool | None = None,
        _cli_exit_on_error: bool | None = None,
        _cli_prefix: str | None = None,
        _cli_flag_prefix_char: str | None = None,
        _cli_implicit_flags: bool | Literal['dual', 'toggle'] | None = None,
        _cli_ignore_unknown_args: bool | None = None,
        _cli_kebab_case: bool | Literal['all', 'no_enums'] | None = None,
        _cli_shortcuts: Mapping[str, str | list[str]] | None = None,
        _secrets_dir: PathType | None = None,
        _build_sources: tuple[tuple[PydanticBaseSettingsSource, ...], dict[str, Any]] | None = None,
        **values: Any,
    ) -> None:
        sources, init_kwargs = (
            _build_sources
            if _build_sources is not None
            else __pydantic_self__.__class__._settings_init_sources(
                _case_sensitive=_case_sensitive,
                _nested_model_default_partial_update=_nested_model_default_partial_update,
                _env_prefix=_env_prefix,
                _env_prefix_target=_env_prefix_target,
                _env_file=_env_file,
                _env_file_encoding=_env_file_encoding,
                _env_file_depth=_env_file_depth,
                _env_ignore_empty=_env_ignore_empty,
                _env_nested_delimiter=_env_nested_delimiter,
                _env_nested_max_split=_env_nested_max_split,
                _env_parse_none_str=_env_parse_none_str,
                _env_parse_enums=_env_parse_enums,
                _cli_prog_name=_cli_prog_name,
                _cli_parse_args=_cli_parse_args,
                _cli_settings_source=_cli_settings_source,
                _cli_parse_none_str=_cli_parse_none_str,
                _cli_hide_none_type=_cli_hide_none_type,
                _cli_avoid_json=_cli_avoid_json,
                _cli_enforce_required=_cli_enforce_required,
                _cli_use_class_docs_for_groups=_cli_use_class_docs_for_groups,
                _cli_show_env_vars=_cli_show_env_vars,
                _cli_exit_on_error=_cli_exit_on_error,
                _cli_prefix=_cli_prefix,
                _cli_flag_prefix_char=_cli_flag_prefix_char,
                _cli_implicit_flags=_cli_implicit_flags,
                _cli_ignore_unknown_args=_cli_ignore_unknown_args,
                _cli_kebab_case=_cli_kebab_case,
                _cli_shortcuts=_cli_shortcuts,
                _secrets_dir=_secrets_dir,
                _init_kwargs=values,
            )
        )

        super().__init__(
            **__pydantic_self__.__class__._settings_build_values(sources, init_kwargs, _case_sensitive=_case_sensitive)
        )

    @classmethod
    def settings_cached(cls) -> Self:
        """Return the cached default settings instance for this settings class.

        The instance is constructed on first use and reused afterwards. Subclasses are cached
        separately, so caching a class does not affect its parents or children.
        """
        with _settings_cache_guard:
            settings = _settings_cache.get(cls)
            if settings is not None:
                return cast(Self, settings)
            lock = _settings_cache_locks.get(cls)
            if lock is None:
                lock = _settings_cache_locks.setdefault(cls, threading.Lock())

        # The settings are constructed without holding `_settings_cache_guard` so that sources
        # which wait on other threads, e.g. cloud secret managers, cannot deadlock the cache,
        # and so that unrelated settings classes can be loaded concurrently. The per-class lock
        # keeps a class from being built more than once.
        with lock:
            with _settings_cache_guard:
                settings = _settings_cache.get(cls)
            if settings is None:
                settings = cls()
                with _settings_cache_guard:
                    _settings_cache[cls] = settings
            return cast(Self, settings)

    @classmethod
    def settings_clear_cache(cls) -> None:
        """Remove the cached default settings instance for this settings class, if any.

        Only the cache entry for this exact class is removed. Subclasses keep their own cached
        instances and must be cleared individually.

        A `settings_cached()` call already in flight may still return the instance it was
        building, so clearing does not retroactively invalidate references other threads hold.
        """
        with _settings_cache_guard:
            _settings_cache.pop(cls, None)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """
        Define the sources and their order for loading the settings values.

        Args:
            settings_cls: The Settings class.
            init_settings: The `InitSettingsSource` instance.
            env_settings: The `EnvSettingsSource` instance.
            dotenv_settings: The `DotEnvSettingsSource` instance.
            file_secret_settings: The `SecretsSettingsSource` instance.

        Returns:
            A tuple containing the sources and their order for loading the settings values.
        """
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    @classmethod
    def _settings_init_sources(
        cls,
        _case_sensitive: bool | None = None,
        _nested_model_default_partial_update: bool | None = None,
        _env_prefix: str | None = None,
        _env_prefix_target: EnvPrefixTarget | None = None,
        _env_file: DotenvType | None = ENV_FILE_SENTINEL,
        _env_file_encoding: str | None = None,
        _env_file_depth: int | None = None,
        _env_ignore_empty: bool | None = None,
        _env_nested_delimiter: str | None = None,
        _env_nested_max_split: int | None = None,
        _env_parse_none_str: str | None = None,
        _env_parse_enums: bool | None = None,
        _cli_prog_name: str | None = None,
        _cli_parse_args: bool | list[str] | tuple[str, ...] | None = None,
        _cli_settings_source: CliSettingsSource[Any] | None = None,
        _cli_parse_none_str: str | None = None,
        _cli_hide_none_type: bool | None = None,
        _cli_avoid_json: bool | None = None,
        _cli_enforce_required: bool | None = None,
        _cli_use_class_docs_for_groups: bool | None = None,
        _cli_show_env_vars: bool | None = None,
        _cli_exit_on_error: bool | None = None,
        _cli_prefix: str | None = None,
        _cli_flag_prefix_char: str | None = None,
        _cli_implicit_flags: bool | Literal['dual', 'toggle'] | None = None,
        _cli_ignore_unknown_args: bool | None = None,
        _cli_kebab_case: bool | Literal['all', 'no_enums'] | None = None,
        _cli_shortcuts: Mapping[str, str | list[str]] | None = None,
        _secrets_dir: PathType | None = None,
        _init_kwargs: dict[str, Any] | None = None,
    ) -> tuple[tuple[PydanticBaseSettingsSource, ...], dict[str, Any]]:
        # Determine settings config values
        config = cls.model_config
        case_sensitive = _resolve_setting(_case_sensitive, config, 'case_sensitive')
        env_prefix = _resolve_setting(_env_prefix, config, 'env_prefix')
        env_prefix_target = _resolve_setting(_env_prefix_target, config, 'env_prefix_target')
        nested_model_default_partial_update = _resolve_setting(
            _nested_model_default_partial_update, config, 'nested_model_default_partial_update'
        )
        env_file = _env_file if _env_file != ENV_FILE_SENTINEL else config.get('env_file')
        env_file_encoding = _resolve_setting(_env_file_encoding, config, 'env_file_encoding')
        env_file_depth = _resolve_setting(_env_file_depth, config, 'env_file_depth')
        env_ignore_empty = _resolve_setting(_env_ignore_empty, config, 'env_ignore_empty')
        env_nested_delimiter = _resolve_setting(_env_nested_delimiter, config, 'env_nested_delimiter')
        env_nested_max_split = _resolve_setting(_env_nested_max_split, config, 'env_nested_max_split')
        env_parse_none_str = _resolve_setting(_env_parse_none_str, config, 'env_parse_none_str')
        env_parse_enums = _resolve_setting(_env_parse_enums, config, 'env_parse_enums')

        cli_prog_name = _resolve_setting(_cli_prog_name, config, 'cli_prog_name')
        cli_parse_args = _resolve_setting(_cli_parse_args, config, 'cli_parse_args')
        cli_settings_source = _resolve_setting(_cli_settings_source, config, 'cli_settings_source')
        cli_parse_none_str = _resolve_setting(_cli_parse_none_str, config, 'cli_parse_none_str')
        cli_parse_none_str = cli_parse_none_str if not env_parse_none_str else env_parse_none_str
        cli_hide_none_type = _resolve_setting(_cli_hide_none_type, config, 'cli_hide_none_type')
        cli_avoid_json = _resolve_setting(_cli_avoid_json, config, 'cli_avoid_json')
        cli_enforce_required = _resolve_setting(_cli_enforce_required, config, 'cli_enforce_required')
        cli_use_class_docs_for_groups = _resolve_setting(
            _cli_use_class_docs_for_groups, config, 'cli_use_class_docs_for_groups'
        )
        cli_show_env_vars = _resolve_setting(_cli_show_env_vars, config, 'cli_show_env_vars')
        cli_exit_on_error = _resolve_setting(_cli_exit_on_error, config, 'cli_exit_on_error')
        cli_prefix = _resolve_setting(_cli_prefix, config, 'cli_prefix')
        cli_flag_prefix_char = _resolve_setting(_cli_flag_prefix_char, config, 'cli_flag_prefix_char')
        cli_implicit_flags = _resolve_setting(_cli_implicit_flags, config, 'cli_implicit_flags')
        cli_ignore_unknown_args = _resolve_setting(_cli_ignore_unknown_args, config, 'cli_ignore_unknown_args')
        cli_kebab_case = _resolve_setting(_cli_kebab_case, config, 'cli_kebab_case')
        cli_shortcuts = _resolve_setting(_cli_shortcuts, config, 'cli_shortcuts')

        secrets_dir = _resolve_setting(_secrets_dir, config, 'secrets_dir')

        # Configure built-in sources, sharing the same init state so that incomplete
        # fields are only warned about once per settings resolution.
        init_state: InitState = {'field_info_ids': set()}
        default_settings = DefaultSettingsSource(
            cls, nested_model_default_partial_update=nested_model_default_partial_update, _init_state=init_state
        )
        init_settings = InitSettingsSource(
            cls,
            init_kwargs=_init_kwargs if _init_kwargs is not None else {},
            nested_model_default_partial_update=nested_model_default_partial_update,
            _init_state=default_settings._init_state,
        )
        env_settings = EnvSettingsSource(
            cls,
            case_sensitive=case_sensitive,
            env_prefix=env_prefix,
            env_prefix_target=env_prefix_target,
            env_nested_delimiter=env_nested_delimiter,
            env_nested_max_split=env_nested_max_split,
            env_ignore_empty=env_ignore_empty,
            env_parse_none_str=env_parse_none_str,
            env_parse_enums=env_parse_enums,
            _init_state=init_settings._init_state,
        )
        dotenv_settings = DotEnvSettingsSource(
            cls,
            env_file=env_file,
            env_file_encoding=env_file_encoding,
            env_file_depth=env_file_depth,
            case_sensitive=case_sensitive,
            env_prefix=env_prefix,
            env_prefix_target=env_prefix_target,
            env_nested_delimiter=env_nested_delimiter,
            env_nested_max_split=env_nested_max_split,
            env_ignore_empty=env_ignore_empty,
            env_parse_none_str=env_parse_none_str,
            env_parse_enums=env_parse_enums,
            _init_state=env_settings._init_state,
        )

        file_secret_settings = SecretsSettingsSource(
            cls,
            secrets_dir=secrets_dir,
            case_sensitive=case_sensitive,
            env_prefix=env_prefix,
            env_prefix_target=env_prefix_target,
            _init_state=dotenv_settings._init_state,
            env_nested_delimiter=env_nested_delimiter,
            env_nested_max_split=env_nested_max_split,
        )
        # Provide a hook to set built-in sources priority and add / remove sources
        sources = cls.settings_customise_sources(
            cls,
            init_settings=init_settings,
            env_settings=env_settings,
            dotenv_settings=dotenv_settings,
            file_secret_settings=file_secret_settings,
        ) + (default_settings,)
        custom_cli_sources = [source for source in sources if isinstance(source, CliSettingsSource)]
        if not any(custom_cli_sources):
            if isinstance(cli_settings_source, CliSettingsSource):
                sources = (cli_settings_source,) + sources
            elif cli_parse_args is not None:
                cli_settings = CliSettingsSource[Any](
                    cls,
                    _init_state=file_secret_settings._init_state,
                    cli_prog_name=cli_prog_name,
                    cli_parse_args=cli_parse_args,
                    cli_parse_none_str=cli_parse_none_str,
                    cli_hide_none_type=cli_hide_none_type,
                    cli_avoid_json=cli_avoid_json,
                    cli_enforce_required=cli_enforce_required,
                    cli_use_class_docs_for_groups=cli_use_class_docs_for_groups,
                    cli_show_env_vars=cli_show_env_vars,
                    cli_exit_on_error=cli_exit_on_error,
                    cli_prefix=cli_prefix,
                    cli_flag_prefix_char=cli_flag_prefix_char,
                    cli_implicit_flags=cli_implicit_flags,
                    cli_ignore_unknown_args=cli_ignore_unknown_args,
                    cli_kebab_case=cli_kebab_case,
                    cli_shortcuts=cli_shortcuts,
                    case_sensitive=case_sensitive,
                    _env_settings_source=env_settings,
                )
                sources = (cli_settings,) + sources
        # We ensure that if command line arguments haven't been parsed yet, we do so.
        elif cli_parse_args not in (None, False) and not custom_cli_sources[0].env_vars:
            custom_cli_sources[0](args=cli_parse_args)

        cls._settings_warn_unused_config_keys(sources, cls.model_config)

        return sources, _init_kwargs if _init_kwargs is not None else {}

    @classmethod
    def _normalize_nested_model_value(
        cls,
        annotation: Any,
        val: Any,
        init_state: InitState,
        case_sensitive: bool,
    ) -> Any:
        nested_annotation = _strip_annotated(_unwrap_optional_annotation(_resolve_type_alias(annotation)))
        if _is_model_or_dataclass(nested_annotation) and isinstance(val, dict):
            return cls._settings_normalize_source_keys(
                nested_annotation, val, init_state, case_sensitive=case_sensitive
            )
        if isinstance(val, list):
            origin = get_origin(nested_annotation)
            args = get_args(nested_annotation)
            if (_lenient_issubclass(origin, list) or origin is list) and args:
                item_annotation = _strip_annotated(_unwrap_optional_annotation(_resolve_type_alias(args[0])))
                if _is_model_or_dataclass(item_annotation):
                    return [
                        cls._settings_normalize_source_keys(
                            item_annotation, item, init_state, case_sensitive=case_sensitive
                        )
                        if isinstance(item, dict)
                        else item
                        for item in val
                    ]
        return val

    @staticmethod
    def _get_field_matchable_names(
        field_name: str,
        field_info: FieldInfo,
        validate_by_alias: bool,
        validate_by_name: bool,
    ) -> tuple[str, list[str]]:
        alias_names, is_alias_path_only = _get_alias_names(field_name, field_info, validate_by_alias=validate_by_alias)
        canonical_key = alias_names[0] if alias_names and not is_alias_path_only else field_name

        matchable_names: list[str] = []
        if validate_by_alias and not is_alias_path_only:
            matchable_names.extend(alias_names)
        if validate_by_name and field_name not in matchable_names:
            matchable_names.append(field_name)

        return canonical_key, matchable_names

    @classmethod
    def _build_field_key_index(
        cls,
        model_fields: dict[str, FieldInfo],
        validate_by_alias: bool,
        validate_by_name: bool,
        is_case_sensitive: bool,
        init_state: InitState,
    ) -> tuple[list[tuple[str, FieldInfo, str, list[str]]], dict[str, list[str]], dict[str, int]]:
        field_specs: list[tuple[str, FieldInfo, str, list[str]]] = []
        exact_owners: dict[str, list[str]] = {}
        canonical_counts: dict[str, int] = {}

        for field_name, field_info in model_fields.items():
            _warn_if_field_info_incomplete(field_info, field_name, init_state)
            canonical_key, matchable_names = cls._get_field_matchable_names(
                field_name, field_info, validate_by_alias, validate_by_name
            )
            field_specs.append((field_name, field_info, canonical_key, matchable_names))
            ck_norm = canonical_key if is_case_sensitive else canonical_key.lower()
            canonical_counts[ck_norm] = canonical_counts.get(ck_norm, 0) + 1
            for m in matchable_names:
                exact_owners.setdefault(m, []).append(field_name)

        return field_specs, exact_owners, canonical_counts

    @staticmethod
    def _collect_matched_keys(
        field_name: str,
        matchable_names: list[str],
        remaining: dict[str, Any],
        exact_owners: dict[str, list[str]],
        is_case_sensitive: bool,
    ) -> list[str]:
        matched_keys: list[str] = []
        for m in matchable_names:
            if m in remaining and exact_owners.get(m) == [field_name] and m not in matched_keys:
                matched_keys.append(m)
            if not is_case_sensitive:
                matched_keys.extend(
                    k for k in remaining if k not in exact_owners and k.lower() == m.lower() and k not in matched_keys
                )
        return matched_keys

    @classmethod
    def _settings_normalize_source_keys(
        cls,
        model_cls: type[Any],
        data: dict[str, Any],
        init_state: InitState,
        case_sensitive: bool | None = None,
    ) -> dict[str, Any]:
        """Normalize keys in a source's data dict to canonical field keys so sources merge consistently."""
        model_config = _get_model_config(model_cls)
        if case_sensitive is not None and model_cls is cls:
            is_case_sensitive = case_sensitive
        else:
            config_case_sensitive = model_config.get('case_sensitive')
            if isinstance(config_case_sensitive, bool):
                is_case_sensitive = config_case_sensitive
            else:
                is_case_sensitive = case_sensitive if case_sensitive is not None else False

        field_specs, exact_owners, canonical_counts = cls._build_field_key_index(
            _get_model_fields(model_cls),
            _validate_by_alias_enabled(model_config),
            _validate_by_name_enabled(model_config),
            is_case_sensitive,
            init_state,
        )

        remaining = data.copy()
        normalized_output: dict[str, Any] = {}

        for field_name, field_info, canonical_key, matchable_names in field_specs:
            ck_norm = canonical_key if is_case_sensitive else canonical_key.lower()
            if canonical_counts[ck_norm] > 1 or any(
                other != field_name for other in exact_owners.get(canonical_key, ())
            ):
                for m in matchable_names:
                    if m in remaining and exact_owners.get(m) == [field_name]:
                        remaining[m] = cls._normalize_nested_model_value(
                            field_info.annotation, remaining[m], init_state, is_case_sensitive
                        )
                continue

            matched_keys = cls._collect_matched_keys(
                field_name, matchable_names, remaining, exact_owners, is_case_sensitive
            )
            if not matched_keys:
                continue

            val = remaining.pop(matched_keys[0])
            for other_key in matched_keys[1:]:
                other_val = remaining.pop(other_key)
                if isinstance(val, dict) and isinstance(other_val, dict):
                    val = deep_update(other_val, val)
                elif val is None and other_val is not None:
                    val = other_val

            normalized_output[canonical_key] = cls._normalize_nested_model_value(
                field_info.annotation, val, init_state, is_case_sensitive
            )

        return {**remaining, **normalized_output}

    @classmethod
    def _settings_build_values(
        cls,
        sources: tuple[PydanticBaseSettingsSource, ...],
        init_kwargs: dict[str, Any],
        _case_sensitive: bool | None = None,
    ) -> dict[str, Any]:
        if sources:
            state: dict[str, Any] = {}
            defaults: dict[str, Any] = {}
            default_objects: dict[str, Any] = {}
            states: dict[str, dict[str, Any]] = {}
            last_source = sources[-1]
            init_state = last_source._init_state if isinstance(last_source, PydanticBaseSettingsSource) else InitState()
            default_case_sensitive = _resolve_setting(_case_sensitive, cls.model_config, 'case_sensitive', False)
            for source in sources:
                if isinstance(source, PydanticBaseSettingsSource):
                    source._set_current_state(state)
                    source._set_settings_sources_data(states)

                source_name = source.__name__ if hasattr(source, '__name__') else type(source).__name__
                source_state = source()

                if isinstance(source, DefaultSettingsSource):
                    defaults = source_state
                    default_objects = source._default_objects

                states[source_name] = source_state
                source_case_sensitive = getattr(source, 'case_sensitive', None)
                effective_case_sensitive = (
                    source_case_sensitive if isinstance(source_case_sensitive, bool) else default_case_sensitive
                )
                normalized_source_state = cls._settings_normalize_source_keys(
                    cls, source_state, init_state, case_sensitive=effective_case_sensitive
                )
                state = deep_update(normalized_source_state, state)

            # Strip any default values not explicitly set before returning final state
            for key in defaults.keys() & default_objects.keys():
                if state[key] != defaults[key]:
                    state[key] = _strip_unset_defaults(state[key], defaults[key], default_objects[key])
            state = {key: val for key, val in state.items() if key not in defaults or defaults[key] != val}

            if _debug_logging_enabled():
                cls._settings_log_debug(states)
            cls._settings_restore_init_kwarg_names(cls, init_kwargs, state, init_state)

            return state
        # no one should mean to do this, but I think returning an empty dict is marginally preferable
        # to an informative error and much better than a confusing error
        return {}

    @classmethod
    def _settings_log_debug(cls, states: dict[str, dict[str, Any]]) -> None:
        """Log the data collected by each settings source in priority order.

        Enabled by setting the ``PYDANTIC_SETTINGS_DEBUG`` environment variable to a truthy value.
        This is emitted at ``DEBUG`` level on the ``pydantic_settings`` logger.

        Warning: the output may contain sensitive values loaded from the environment, dotenv
        files, or secret files. Only enable it in a trusted debugging context.
        """
        lines = [f'Resolving settings for {cls.__name__!r} (sources in priority order, highest first):']
        for name, source_state in states.items():
            lines.append(f'  {name}: {source_state!r}')
        logger.debug('\n'.join(lines))

    @staticmethod
    def _settings_restore_init_kwarg_names(
        settings_cls: type[BaseSettings],
        init_kwargs: dict[str, Any],
        state: dict[str, Any],
        init_state: InitState,
    ) -> None:
        """
        Restore the init_kwarg key names to the final merged state dictionary.

        This function renames keys in state to match the original init_kwargs key names,
        preserving the merged values from the source priority order.
        """
        if init_kwargs and state:
            state_kwarg_names = set(state.keys())
            init_kwarg_names = set(init_kwargs.keys())
            validate_by_alias = _validate_by_alias_enabled(settings_cls.model_config)
            for field_name, field_info in settings_cls.model_fields.items():
                _warn_if_field_info_incomplete(field_info, field_name, init_state)
                alias_names, *_ = _get_alias_names(field_name, field_info, validate_by_alias=validate_by_alias)
                matchable_names = set(alias_names)
                if _validate_by_name_enabled(settings_cls.model_config):
                    matchable_names.add(field_name)
                init_kwarg_name = init_kwarg_names & matchable_names
                state_kwarg_name = state_kwarg_names & matchable_names
                if init_kwarg_name and state_kwarg_name:
                    # Use deterministic selection for both keys.
                    # Target key: the key from init_kwargs that should be used in the final state.
                    target_key = next(iter(init_kwarg_name))
                    # Source key: prefer the alias (first in alias_names) if present in state,
                    # as InitSettingsSource normalizes to the preferred alias.
                    # This ensures we get the highest-priority value for this field.
                    source_key = next((alias for alias in alias_names if alias in state_kwarg_name), None)
                    if source_key is None:  # pragma: no cover
                        # Unreachable in practice: `InitSettingsSource` normalizes every matched
                        # init kwarg to the preferred alias, so when `init_kwarg_name` is non-empty
                        # that alias is always present in the state. Kept as a defensive fallback.
                        source_key = field_name if field_name in state_kwarg_name else next(iter(state_kwarg_name))
                    # Get the value from the source key and remove all matching keys
                    value = state.pop(source_key)
                    for key in state_kwarg_name - {source_key}:  # pragma: no cover
                        state.pop(key, None)
                    state[target_key] = value

    @staticmethod
    def _settings_warn_unused_config_keys(sources: tuple[object, ...], model_config: SettingsConfigDict) -> None:
        """
        Warns if any values in model_config were set but the corresponding settings source has not been initialised.

        The list of alternative sources and their config keys can be found here:
        https://docs.pydantic.dev/latest/concepts/pydantic_settings/#other-settings-source

        Args:
            sources: The tuple of configured sources
            model_config: The model config to check for unused config keys
        """

        def warn_if_not_used(source_type: type[PydanticBaseSettingsSource], keys: tuple[str, ...]) -> None:
            if not any(isinstance(source, source_type) for source in sources):
                for key in keys:
                    if model_config.get(key) is not None:
                        warnings.warn(
                            f'Config key `{key}` is set in model_config but will be ignored because no '
                            f'{source_type.__name__} source is configured. To use this config key, add a '
                            f'{source_type.__name__} source to the settings sources via the '
                            'settings_customise_sources hook.',
                            UserWarning,
                            stacklevel=3,
                        )

        warn_if_not_used(JsonConfigSettingsSource, ('json_file', 'json_file_encoding'))
        warn_if_not_used(PyprojectTomlConfigSettingsSource, ('pyproject_toml_depth', 'pyproject_toml_table_header'))
        warn_if_not_used(TomlConfigSettingsSource, ('toml_file', 'toml_table_header'))
        warn_if_not_used(YamlConfigSettingsSource, ('yaml_file', 'yaml_file_encoding', 'yaml_config_section'))
        warn_if_not_used(
            NestedSecretsSettingsSource,
            (
                'secrets_dir_missing',
                'secrets_dir_max_size',
                'secrets_case_sensitive',
                'secrets_prefix',
                'secrets_nested_delimiter',
                'secrets_nested_subdir',
            ),
        )

    model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
        extra='forbid',
        arbitrary_types_allowed=True,
        validate_default=True,
        case_sensitive=False,
        env_prefix='',
        env_prefix_target='variable',
        nested_model_default_partial_update=False,
        env_file=None,
        env_file_encoding=None,
        env_file_depth=0,
        env_ignore_empty=False,
        env_nested_delimiter=None,
        env_nested_max_split=None,
        env_parse_none_str=None,
        env_parse_enums=None,
        cli_prog_name=None,
        cli_parse_args=None,
        cli_parse_none_str=None,
        cli_hide_none_type=False,
        cli_avoid_json=False,
        cli_enforce_required=False,
        cli_use_class_docs_for_groups=False,
        cli_show_env_vars=False,
        cli_exit_on_error=True,
        cli_prefix='',
        cli_flag_prefix_char='-',
        cli_implicit_flags=False,
        cli_ignore_unknown_args=False,
        cli_kebab_case=False,
        cli_shortcuts=None,
        json_file=None,
        json_file_encoding=None,
        yaml_file=None,
        yaml_file_encoding=None,
        yaml_config_section=None,
        toml_file=None,
        secrets_dir=None,
        secrets_dir_missing=None,
        secrets_dir_max_size=None,
        secrets_case_sensitive=None,
        secrets_prefix=None,
        secrets_nested_delimiter=None,
        secrets_nested_subdir=None,
        protected_namespaces=(
            'model_validate',
            'model_dump',
            'settings_cached',
            'settings_clear_cache',
            'settings_customise_sources',
        ),
        enable_decoding=True,
    )


def _strip_unset_defaults(value: Any, default: Any, default_obj: BaseModel) -> Any:
    """Drop the values in `value` that `default_obj` only has from its class defaults.

    A value is dropped when it equals the dumped default, was not set on `default_obj` and is still the class
    default, so the nested `model_fields_set` holds what the sources gave plus what was set on `default_obj`.
    """
    if not isinstance(value, dict) or not isinstance(default, dict) or default_obj.__pydantic_root_model__:
        # Not a dumped model, or a root model, whose keys are not its fields
        return value
    result: dict[str, Any] = {}
    for key, val in value.items():
        field = type(default_obj).model_fields.get(key)
        if field is not None and key in default:
            sub_obj = getattr(default_obj, key)
            # A `default_factory` field has no class default (`field.default` is `PydanticUndefined`), so it is kept
            if (
                key not in default_obj.model_fields_set
                and _is_unchanged(val, default[key])
                and _is_unchanged(sub_obj, field.default)
            ):
                continue
            # Only recurse into a field annotated with the default's own model class: in a union, dropping values
            # could make pydantic pick another member
            if is_model_class(type(sub_obj)) and _unwrap_optional_annotation(field.annotation) is type(sub_obj):
                val = _strip_unset_defaults(val, default[key], sub_obj)
        result[key] = val
    return result


def _is_unchanged(value: Any, default: Any) -> bool:
    """Whether `value` equals `default`, checking identity first like a dict comparison does.

    Values whose `==` fails or has no truth value, like numpy arrays, count as changed.
    """
    try:
        return value is default or bool(value == default)
    except Exception:
        return False


class CliApp:
    """
    A utility class for running Pydantic `BaseSettings`, `BaseModel`, or `pydantic.dataclasses.dataclass` as
    CLI applications.
    """

    _subcommand_stack: ClassVar[dict[int, tuple[CliSettingsSource[Any], Any, str]]] = {}
    _ansi_color: ClassVar[re.Pattern[str]] = re.compile(r'\x1b\[[0-9;]*m')

    @staticmethod
    def _get_base_settings_cls(model_cls: type[Any]) -> type[BaseSettings]:
        if issubclass(model_cls, BaseSettings):
            return model_cls

        # A pydantic dataclass's config is not inherited like a model's, so carry over how its fields are populated
        # and whether validation errors may show the input.
        alias_config = {
            key: value
            for key, value in _get_model_config(model_cls).items()
            if is_pydantic_dataclass(model_cls)
            and key in ('populate_by_name', 'validate_by_alias', 'validate_by_name', 'hide_input_in_errors')
        }

        class CliAppBaseSettings(BaseSettings, model_cls):  # type: ignore
            __doc__ = model_cls.__doc__
            model_config = SettingsConfigDict(
                **alias_config,  # type: ignore[typeddict-item]
                nested_model_default_partial_update=True,
                case_sensitive=True,
                cli_hide_none_type=True,
                cli_avoid_json=True,
                cli_enforce_required=True,
                cli_implicit_flags=True,
                cli_kebab_case=True,
            )

        return CliAppBaseSettings

    @staticmethod
    def _init_kwarg_aliases(
        field_name: str, field_info: FieldInfo, validate_by_alias: bool, validate_by_name: bool
    ) -> list[str | AliasPath]:
        """The inputs a field validates from, in the order pydantic tries them."""
        # `validation_alias` defaults to `alias` when only that is set.
        alias = field_info.validation_alias if validate_by_alias else None
        aliases: list[str | AliasPath] = (
            list(alias.choices) if isinstance(alias, AliasChoices) else [alias] if alias is not None else []
        )
        if alias is None or validate_by_name:
            aliases.append(field_name)
        return aliases

    @staticmethod
    def _find_init_kwarg_alias(aliases: list[str | AliasPath], values: dict[str, Any]) -> str | AliasPath | None:
        """Find the first alias present in `values`, following pydantic's `AliasPath` lookup rules."""
        for alias in aliases:
            path = [alias] if isinstance(alias, str) else alias.path
            value: Any = values
            for key in path:
                if isinstance(value, str):
                    break
                try:
                    value = value[key]
                except (KeyError, IndexError, TypeError):
                    break
            else:
                return alias
        return None

    @staticmethod
    def _run_cli_cmd(model: Any, cli_cmd_method_name: str, is_required: bool) -> Any:
        command = getattr(type(model), cli_cmd_method_name, None)
        if command is None:
            if is_required:
                raise SettingsError(f'Error: {type(model).__name__} class is missing {cli_cmd_method_name} entrypoint')
            return model

        # If the method is asynchronous, we handle its execution based on the current event loop status.
        if inspect.iscoroutinefunction(command):
            # For asynchronous methods, we have two execution scenarios:
            # 1. If no event loop is running in the current thread, run the coroutine directly with asyncio.run().
            # 2. If an event loop is already running in the current thread, run the coroutine in a separate thread to avoid conflicts.
            try:
                # Check if an event loop is currently running in this thread.
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

            if loop and loop.is_running():
                # We're in a context with an active event loop (e.g., Jupyter Notebook).
                # Running asyncio.run() here would cause conflicts, so we use a separate thread.
                exception_container = []

                def run_coro() -> None:
                    try:
                        # Execute the coroutine in a new event loop in this separate thread.
                        asyncio.run(command(model))
                    except Exception as e:
                        exception_container.append(e)

                thread = threading.Thread(target=run_coro)
                thread.start()
                thread.join()
                if exception_container:
                    # Propagate exceptions from the separate thread.
                    raise exception_container[0]
            else:
                # No event loop is running; safe to run the coroutine directly.
                asyncio.run(command(model))
        else:
            # For synchronous methods, call them directly.
            command(model)

        return model

    @staticmethod
    def run(
        model_cls: type[T],
        cli_args: list[str] | Namespace | SimpleNamespace | dict[str, Any] | None = None,
        cli_settings_source: CliSettingsSource[Any] | None = None,
        cli_exit_on_error: bool | None = None,
        cli_show_env_vars: bool | None = None,
        cli_cmd_method_name: str = 'cli_cmd',
        **model_init_data: Any,
    ) -> T:
        """
        Runs a Pydantic `BaseSettings`, `BaseModel`, or `pydantic.dataclasses.dataclass` as a CLI application.
        Running a model as a CLI application requires the `cli_cmd` method to be defined in the model class.

        Args:
            model_cls: The model class to run as a CLI application.
            cli_args: The list of CLI arguments to parse. If `cli_settings_source` is specified, this may
                also be a namespace or dictionary of pre-parsed CLI arguments. Defaults to `sys.argv[1:]`.
            cli_settings_source: Override the default CLI settings source with a user defined instance.
                Defaults to `None`.
            cli_exit_on_error: Determines whether this function exits on error. If model is subclass of
                `BaseSettings`, defaults to BaseSettings `cli_exit_on_error` value. Otherwise, defaults to
                `True`.
            cli_show_env_vars: Show resolved environment variable names in CLI help text. Defaults to `False`.
            cli_cmd_method_name: The CLI command method name to run. Defaults to "cli_cmd".
            model_init_data: The model init data.

        Returns:
            The ran instance of model.

        Raises:
            SettingsError: If model_cls is not subclass of `BaseModel` or `pydantic.dataclasses.dataclass`.
            SettingsError: If model_cls does not have a `cli_cmd` entrypoint defined.
        """

        if not (is_pydantic_dataclass(model_cls) or is_model_class(model_cls)):
            raise SettingsError(
                f'Error: {model_cls.__name__} is not subclass of BaseModel or pydantic.dataclasses.dataclass'
            )

        cli_settings = None
        cli_parse_args = True if cli_args is None else cli_args
        if cli_settings_source is not None:
            if isinstance(cli_parse_args, (Namespace, SimpleNamespace, dict)):
                cli_settings = cli_settings_source(parsed_args=cli_parse_args)
            else:
                cli_settings = cli_settings_source(args=cli_parse_args)
        elif isinstance(cli_parse_args, (Namespace, SimpleNamespace, dict)):
            raise SettingsError('Error: `cli_args` must be list[str] or None when `cli_settings_source` is not used')

        if not issubclass(model_cls, BaseSettings):
            base_settings_cls = CliApp._get_base_settings_cls(model_cls)
            sources, init_kwargs = base_settings_cls._settings_init_sources(
                _cli_parse_args=cli_parse_args,  # type: ignore[arg-type]
                _cli_exit_on_error=cli_exit_on_error,
                _cli_show_env_vars=cli_show_env_vars,
                _cli_settings_source=cli_settings,
                _init_kwargs=model_init_data,
            )
            values = base_settings_cls._settings_build_values(sources, init_kwargs)
            # Validate the built values as `BaseSettings.__init__` does, without loading the sources a second time:
            # values stripped as equal to a nested default would otherwise lose to env, dotenv or secrets.
            model = base_settings_cls.__new__(base_settings_cls)
            super(BaseSettings, model).__init__(**values)
            config = _get_model_config(model_cls)
            validate_by_alias = _validate_by_alias_enabled(config)
            validate_by_name = _validate_by_name_enabled(config)
            model_init_data = {}
            alias_path_roots = []
            for field_name, field_info in base_settings_cls.model_fields.items():
                aliases = CliApp._init_kwarg_aliases(field_name, field_info, validate_by_alias, validate_by_name)
                # The kwargs are passed as a dict, so unlike pydantic's `_field_name_for_signature` the alias
                # does not need to be a valid identifier.
                alias = CliApp._find_init_kwarg_alias(aliases, values)
                if alias is None:
                    # The field was not supplied: pass its value under the first name it validates from, or
                    # leave the default to the model if it only validates from `AliasPath`s.
                    alias = next((alias for alias in aliases if isinstance(alias, str)), None)
                    if alias is None:
                        continue
                if isinstance(alias, AliasPath):
                    alias_path_roots.append(cast(str, alias.path[0]))
                else:
                    model_init_data[alias] = getattr(model, field_name)
            for root in alias_path_roots:
                # Pass the supplied container unchanged so the model reads the same `AliasPath`. A field
                # validating from the root itself takes precedence, as its value already holds the container.
                model_init_data.setdefault(root, values[root])
            command = model_cls(**model_init_data)
        else:
            sources, init_kwargs = model_cls._settings_init_sources(
                _cli_parse_args=cli_parse_args,  # type: ignore[arg-type]
                _cli_exit_on_error=cli_exit_on_error,
                _cli_show_env_vars=cli_show_env_vars,
                _cli_settings_source=cli_settings,
                _init_kwargs=model_init_data,
            )
            command = model_cls(_build_sources=(sources, init_kwargs))

        subcommand_dest = ':subcommand'
        cli_settings_source = next(source for source in sources if isinstance(source, CliSettingsSource))
        CliApp._subcommand_stack[id(command)] = (cli_settings_source, cli_settings_source.root_parser, subcommand_dest)
        try:
            data_model = CliApp._run_cli_cmd(command, cli_cmd_method_name, is_required=False)
        finally:
            del CliApp._subcommand_stack[id(command)]
        return data_model

    @staticmethod
    def run_subcommand(
        model: PydanticModel,
        cli_exit_on_error: bool | None = None,
        cli_show_env_vars: bool | None = None,
        cli_cmd_method_name: str = 'cli_cmd',
    ) -> PydanticModel:
        """
        Runs the model subcommand. Running a model subcommand requires the `cli_cmd` method to be defined in
        the nested model subcommand class.

        Args:
            model: The model to run the subcommand from.
            cli_exit_on_error: Determines whether this function exits with error if no subcommand is found.
                Defaults to model_config `cli_exit_on_error` value if set. Otherwise, defaults to `True`.
            cli_show_env_vars: Show resolved environment variable names in CLI help text. Defaults to `False`.
            cli_cmd_method_name: The CLI command method name to run. Defaults to "cli_cmd".

        Returns:
            The ran subcommand model.

        Raises:
            SystemExit: When no subcommand is found and cli_exit_on_error=`True` (the default).
            SettingsError: When no subcommand is found and cli_exit_on_error=`False`.
        """

        if id(model) in CliApp._subcommand_stack:
            cli_settings_source, parser, subcommand_dest = CliApp._subcommand_stack[id(model)]
        else:
            cli_settings_source = CliSettingsSource[Any](
                CliApp._get_base_settings_cls(type(model)),
                cli_show_env_vars=cli_show_env_vars,
            )
            parser = cli_settings_source.root_parser
            subcommand_dest = ':subcommand'

        cli_exit_on_error = cli_settings_source.cli_exit_on_error if cli_exit_on_error is None else cli_exit_on_error

        errors: list[SettingsError | SystemExit] = []
        subcommand = get_subcommand(
            model, is_required=True, cli_exit_on_error=cli_exit_on_error, _suppress_errors=errors
        )
        if errors:
            err = errors[0]
            if err.__context__ is None and err.__cause__ is None and cli_settings_source._format_help is not None:
                error_message = f'{err}\n{cli_settings_source._format_help(parser)}'
                raise type(err)(error_message) from None
            # Unreachable in practice: `get_subcommand` raises a freshly constructed error (no
            # context/cause) and `_format_help` is never None. Kept as a defensive fallback.
            raise err  # pragma: no cover

        subcommand_cls = cast(type[BaseModel], type(subcommand))
        subcommand_arg = cli_settings_source._parser_map[subcommand_dest][subcommand_cls]
        subcommand_dest = f'{subcommand_arg.dest}.:subcommand'
        subcommand_parser = subcommand_arg.parser
        CliApp._subcommand_stack[id(subcommand)] = (cli_settings_source, subcommand_parser, subcommand_dest)
        try:
            data_model = CliApp._run_cli_cmd(subcommand, cli_cmd_method_name, is_required=True)
        finally:
            del CliApp._subcommand_stack[id(subcommand)]
        return data_model

    @staticmethod
    def serialize(
        model: PydanticModel,
        list_style: Literal['json', 'argparse', 'lazy'] = 'json',
        dict_style: Literal['json', 'env'] = 'json',
        positionals_first: bool = False,
    ) -> list[str]:
        """
        Serializes the CLI arguments for a Pydantic data model.

        Args:
            model: The data model to serialize.
            list_style:
                Controls how list-valued fields are serialized on the command line.
                - 'json' (default):
                  Lists are encoded as a single JSON array.
                  Example: `--tags '["a","b","c"]'`
                - 'argparse':
                  Each list element becomes its own repeated flag, following
                  typical `argparse` conventions.
                  Example: `--tags a --tags b --tags c`
                - 'lazy':
                  Lists are emitted as a single comma-separated string without JSON
                  quoting or escaping.
                  Example: `--tags a,b,c`
            dict_style:
                Controls how dictionary-valued fields are serialized.
                - 'json' (default):
                  The entire dictionary is emitted as a single JSON object.
                  Example: `--config '{"host": "localhost", "port": 5432}'`
                - 'env':
                  The dictionary is flattened into multiple CLI flags using
                  environment-variable-style assignment.
                  Example: `--config host=localhost --config port=5432`
                  Items that `key=value` cannot represent, such as nested containers,
                  `None`, or text containing commas or quotes, are emitted as one-item
                  JSON objects instead.
                  Example: `--config '{"hosts": ["a", "b"]}'`
            positionals_first: Controls whether positional arguments should be serialized
                first compared to optional arguments. Defaults to `False`.

        Returns:
            The serialized CLI arguments for the data model.
        """

        base_settings_cls = CliApp._get_base_settings_cls(type(model))
        serialized_args = CliSettingsSource[Any](base_settings_cls)._serialized_args(
            model,
            list_style=list_style,
            dict_style=dict_style,
            positionals_first=positionals_first,
        )
        return CliSettingsSource._flatten_serialized_args(serialized_args, positionals_first)

    @staticmethod
    def format_help(
        model: PydanticModel | type[T],
        cli_settings_source: CliSettingsSource[Any] | None = None,
        strip_ansi_color: bool = False,
    ) -> str:
        """
        Return a string containing a help message for a Pydantic model.

        Args:
            model: The model or model class.
            cli_settings_source: Override the default CLI settings source with a user defined instance.
                Defaults to `None`.
            strip_ansi_color: Strips ANSI color codes from the help message when set to `True`.

        Returns:
            The help message string for the model.
        """
        model_cls = model if isinstance(model, type) else type(model)
        if cli_settings_source is None:
            if not isinstance(model, type) and id(model) in CliApp._subcommand_stack:
                cli_settings_source, *_ = CliApp._subcommand_stack[id(model)]
            else:
                cli_settings_source = CliSettingsSource(CliApp._get_base_settings_cls(model_cls))
        help_message = cli_settings_source._format_help(cli_settings_source.root_parser)
        return help_message if not strip_ansi_color else CliApp._ansi_color.sub('', help_message)

    @staticmethod
    def print_help(
        model: PydanticModel | type[T],
        cli_settings_source: CliSettingsSource[Any] | None = None,
        file: TextIO | None = None,
        strip_ansi_color: bool = False,
    ) -> None:
        """
        Print a help message for a Pydantic model.

        Args:
            model: The model or model class.
            cli_settings_source: Override the default CLI settings source with a user defined instance.
                Defaults to `None`.
            file: A text stream to which the help message is written. If `None`, the output is sent to sys.stdout.
            strip_ansi_color: Strips ANSI color codes from the help message when set to `True`.
        """
        print(
            CliApp.format_help(
                model,
                cli_settings_source=cli_settings_source,
                strip_ansi_color=strip_ansi_color,
            ),
            file=file,
        )

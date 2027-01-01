"""Command-line interface settings source."""

from __future__ import annotations as _annotations

import copy
import json
import re
import shlex
import sys
import typing
from argparse import (
    SUPPRESS,
    Action,
    ArgumentParser,
    BooleanOptionalAction,
    Namespace,
    RawDescriptionHelpFormatter,
    _SubParsersAction,
)
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import timedelta
from enum import Enum
from functools import cached_property
from itertools import chain
from textwrap import dedent
from types import SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Generic,
    Literal,
    NoReturn,
    TypeVar,
    cast,
    get_args,
    get_origin,
    overload,
)

from pydantic import AliasChoices, AliasPath, BaseModel, Field, PrivateAttr, TypeAdapter, ValidationError
from pydantic._internal._repr import Representation
from pydantic._internal._utils import is_model_class
from pydantic.dataclasses import is_pydantic_dataclass
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined, to_jsonable_python
from typing_inspection import typing_objects
from typing_inspection.introspection import is_union_origin

from ...exceptions import SettingsError
from ...utils import _lenient_issubclass, _typing_base, _WithArgsTypes
from ..types import (
    ForceDecode,
    NoDecode,
    PydanticModel,
    _CliDualFlag,
    _CliExplicitFlag,
    _CliImplicitFlag,
    _CliPositionalArg,
    _CliSubCommand,
    _CliToggleFlag,
    _CliUnknownArgs,
    _CliVariadicArg,
)
from ..utils import (
    InitState,
    _annotation_contains_types,
    _annotation_enum_name_to_val,
    _annotation_enum_val_to_name,
    _get_alias_names,
    _get_field_metadata,
    _get_model_config,
    _get_model_fields,
    _get_union_members,
    _is_function,
    _is_model_or_dataclass,
    _resolve_enum_alias,
    _resolve_setting,
    _strip_annotated,
    _validate_by_alias_enabled,
    _validate_by_name_enabled,
    parse_env_vars,
)
from .env import EnvSettingsSource

if TYPE_CHECKING:
    from pydantic_settings.main import BaseSettings


class _CliInternalArgParser(ArgumentParser):
    def __init__(self, cli_exit_on_error: bool = True, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._cli_exit_on_error = cli_exit_on_error

    def error(self, message: str) -> NoReturn:
        if not self._cli_exit_on_error:
            raise SettingsError(f'error parsing CLI: {message}')
        super().error(message)


# argparse reads args like `-1` or `-.5` as values, not options
_NEGATIVE_NUMBER = re.compile(r'^-\d+$|^-\d*\.\d+$')

# a number as JSON writes it; `float()` also accepts `.5`, `007`, `+1`, `1_000` and `inf`, which JSON rejects
_JSON_NUMBER = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?')


def _count_option_values(action: Action | None) -> int | None:
    """Count the args that `action` takes as values, `None` for any number."""
    if action is None:
        return 0
    if action.nargs is None or action.nargs == '?':
        return 1
    if isinstance(action.nargs, int):
        return action.nargs
    return None


class CliMutuallyExclusiveGroup(BaseModel):
    pass


def _get_model_description(model_cls: type[Any]) -> str | None:
    """Get model description from json_schema_extra or __doc__ fallback.

    ``json_schema_extra.description`` takes precedence over ``__doc__`` to
    match pydantic's own behaviour.  When neither is available (e.g. under
    ``python -OO`` where docstrings are stripped), returns ``None``.
    """
    config: Any = {}
    if is_model_class(model_cls):
        config = model_cls.model_config
    elif is_pydantic_dataclass(model_cls):
        config = getattr(model_cls, '__pydantic_config__', {})
    json_schema_extra = config.get('json_schema_extra')
    if isinstance(json_schema_extra, dict):
        desc = json_schema_extra.get('description')
        if desc is not None:
            return desc
    elif callable(json_schema_extra):
        try:
            desc = None
            if is_model_class(model_cls):
                desc = model_cls.model_json_schema().get('description')
            # Only models and pydantic dataclasses carry a config, so reaching here with a
            # callable `json_schema_extra` means `model_cls` is a pydantic dataclass.
            elif is_pydantic_dataclass(model_cls):  # pragma: no branch
                desc = TypeAdapter(model_cls).json_schema().get('description')
            if desc is not None:
                return desc
        except Exception:
            pass
    if model_cls.__doc__ is not None:
        return dedent(model_cls.__doc__)
    return None


def _escape_argparse_description(description: str | None) -> str | None:
    """Escape bare `%` in a description for argparse.

    argparse only %-formats a description when it contains `%(prog)`, so a bare `%` is fine on its own but breaks
    `--help` once `%(prog)` is present. `%(prog)` and already escaped `%%` are kept as they are.
    """
    if description is None or '%(prog)' not in description:
        return description
    return re.sub(r'%%|%\(prog\)|%', lambda m: '%%' if m.group() == '%' else m.group(), description)


def _collect_sub_models(type_: Any, sub_models: list[type[BaseModel]]) -> None:
    """Recursively collect BaseModel subclasses from possibly nested union types."""
    stripped = _strip_annotated(type_)
    if _is_model_or_dataclass(stripped):
        sub_models.append(stripped)
    elif is_union_origin(get_origin(stripped)):
        for arg in get_args(stripped):
            _collect_sub_models(arg, sub_models)


def _env_style_dict_item(key: str, value: Any) -> str:
    """Format one dict item for `dict_style='env'`, as `key=value` when the CLI parser reads it back unchanged.

    The parser splits items on commas and quotes, splits each item at its first `=` and strips surrounding whitespace,
    so containers, `None` and text it would alter are written as a one-item JSON object, which it accepts alongside
    `key=value` items.
    """
    item = f'{key}={value}'
    if (
        isinstance(value, (str, int, float))
        and not any(char in item for char in ',"')
        and '=' not in key
        and item == item.strip()
        and not item.startswith(('[', '{'))
    ):
        return item
    return json.dumps({key: value})


def _is_mapping_annotation(annotation: Any) -> bool:
    """Check if any union member of an annotation is itself a Mapping, ignoring Mappings nested in collections."""
    return any(_lenient_issubclass(get_origin(member) or member, Mapping) for member in _get_union_members(annotation))


def _is_fixed_length_tuple(annotation: Any) -> bool:
    """Check if an annotation is a fixed-length tuple, like `tuple[int, int]` or a `NamedTuple`."""
    origin = get_origin(annotation)
    if origin is None:
        return _lenient_issubclass(annotation, tuple) and hasattr(annotation, '_fields')
    args = get_args(annotation)
    # `tuple[()]` has no args either, but unlike a bare `typing.Tuple` it is a fixed (empty) tuple
    is_bare_tuple = annotation is typing.Tuple  # noqa: UP006
    return _lenient_issubclass(origin, tuple) and not is_bare_tuple and (not args or args[-1] is not Ellipsis)


def _is_append_action(field_info: FieldInfo) -> bool:
    """Check if a field collects multiple CLI values.

    A fixed-length tuple positional takes a single value unless it is explicitly marked with `CliVariadicArg`.
    """
    collection_types = (Sequence, AbstractSet, Mapping)
    if _CliPositionalArg in field_info.metadata and _CliVariadicArg not in field_info.metadata:
        return any(
            not _is_fixed_length_tuple(member)
            and _annotation_contains_types(member, collection_types, is_strip_annotated=True, is_subtype=True)
            for member in _get_union_members(field_info.annotation)
        )
    return _annotation_contains_types(field_info.annotation, collection_types, is_strip_annotated=True, is_subtype=True)


class _CliArg(BaseModel):
    model: Any
    parser: Any
    field_name: str
    arg_prefix: str
    case_sensitive: bool
    populate_by_name: bool
    validate_by_alias: bool = True
    hide_none_type: bool
    kebab_case: bool | Literal['all', 'no_enums'] | None
    enable_decoding: bool | None
    env_prefix_len: int
    args: list[str] = []
    kwargs: dict[str, Any] = {}

    _alias_names: tuple[str, ...] = PrivateAttr(())
    _alias_paths: dict[str, int | None] = PrivateAttr({})
    _is_alias_path_only: bool = PrivateAttr(False)
    _field_info: FieldInfo = PrivateAttr()

    def __init__(
        self,
        field_info: FieldInfo,
        parser_map: defaultdict[str | FieldInfo, dict[int | str | type[BaseModel] | None, _CliArg]],
        **values: Any,
    ) -> None:
        super().__init__(**values)
        self._field_info = field_info
        self._alias_names, self._is_alias_path_only = _get_alias_names(
            self.field_name,
            self.field_info,
            alias_path_args=self._alias_paths,
            case_sensitive=self.case_sensitive,
            populate_by_name=self.populate_by_name,
            validate_by_alias=self.validate_by_alias,
        )

        alias_path_dests = {f'{self.arg_prefix}{name}': index for name, index in self._alias_paths.items()}
        if self.subcommand_dest:
            for sub_model in self.sub_models:
                subcommand_alias = self.subcommand_alias(sub_model)
                parser_map[self.subcommand_dest][subcommand_alias] = self.model_copy(update={'args': [], 'kwargs': {}})
                parser_map[self.subcommand_dest][sub_model] = parser_map[self.subcommand_dest][subcommand_alias]
                parser_map[self.field_info][subcommand_alias] = parser_map[self.subcommand_dest][subcommand_alias]
        elif self.dest not in alias_path_dests:
            parser_map[self.dest][None] = self
            parser_map[self.field_info][None] = parser_map[self.dest][None]
        for alias_path_dest, index in alias_path_dests.items():
            parser_map[alias_path_dest][index] = self.model_copy(update={'args': [], 'kwargs': {}})
            parser_map[self.field_info][index] = parser_map[alias_path_dest][index]

    @classmethod
    def get_kebab_case(cls, name: str, kebab_case: bool | Literal['all', 'no_enums'] | None) -> str:
        return name.replace('_', '-') if kebab_case not in (None, False) else name

    @classmethod
    def get_enum_names(cls, annotation: Any, kebab_case: bool | Literal['all', 'no_enums'] | None) -> tuple[str, ...]:
        enum_names: tuple[str, ...] = ()
        annotation = _resolve_enum_alias(_strip_annotated(annotation))
        for type_ in get_args(annotation):
            enum_names += cls.get_enum_names(type_, kebab_case)
        if annotation and _lenient_issubclass(annotation, Enum):
            enum_names += tuple(cls.get_kebab_case(name, kebab_case == 'all') for name in annotation.__members__)
        return enum_names

    def subcommand_alias(self, sub_model: type[BaseModel]) -> str:
        return self.get_kebab_case(
            sub_model.__name__ if len(self.sub_models) > 1 else self.case_sensitive_alias, self.kebab_case
        )

    @cached_property
    def field_info(self) -> FieldInfo:
        return self._field_info

    @cached_property
    def subcommand_dest(self) -> str | None:
        return f'{self.arg_prefix}:subcommand' if _CliSubCommand in self.field_info.metadata else None

    @cached_property
    def dest(self) -> str:
        if (
            not self.subcommand_dest
            and self.arg_prefix
            and self.field_info.validation_alias is not None
            and self.validate_by_alias
            and not self.is_parser_submodel
        ):
            # Strip prefix if validation alias is set, is the preferred name (validate_by_alias), and value is not complex.
            # With validate_by_alias=False the field name is used and is looked up with the prefix.
            # Related https://github.com/pydantic/pydantic-settings/pull/25
            return f'{self.arg_prefix}{self.preferred_alias}'[self.env_prefix_len :]
        return f'{self.arg_prefix}{self.preferred_alias}'

    @cached_property
    def preferred_arg_name(self) -> str:
        return self.args[0].replace('_', '-') if self.kebab_case else self.args[0]

    @cached_property
    def sub_models(self) -> list[type[BaseModel]]:
        field_types: tuple[Any, ...] = (
            (self.field_info.annotation,)
            if not get_args(self.field_info.annotation)
            else get_args(self.field_info.annotation)
        )
        if self.hide_none_type:
            field_types = tuple([type_ for type_ in field_types if type_ is not type(None)])

        sub_models: list[type[BaseModel]] = []
        for type_ in field_types:
            if _annotation_contains_types(type_, (_CliSubCommand,), is_include_origin=False):
                raise SettingsError(
                    f'CliSubCommand is not outermost annotation for {self.model.__name__}.{self.field_name}'
                )
            if _annotation_contains_types(type_, (_CliPositionalArg,), is_include_origin=False):
                raise SettingsError(
                    f'CliPositionalArg is not outermost annotation for {self.model.__name__}.{self.field_name}'
                )
            if _annotation_contains_types(type_, (_CliVariadicArg,), is_include_origin=False):
                raise SettingsError(
                    f'CliVariadicArg is not outermost annotation for {self.model.__name__}.{self.field_name}'
                )
            _collect_sub_models(type_, sub_models)
        return sub_models

    @cached_property
    def alias_names(self) -> tuple[str, ...]:
        return self._alias_names

    @cached_property
    def alias_paths(self) -> dict[str, int | None]:
        return self._alias_paths

    @cached_property
    def preferred_alias(self) -> str:
        return self._alias_names[0]

    @cached_property
    def case_sensitive_alias(self) -> str:
        # Subcommands are always case sensitive, so use the declared alias rather than the lowercased one.
        return _get_alias_names(self.field_name, self.field_info, validate_by_alias=self.validate_by_alias)[0][0]

    @cached_property
    def is_alias_path_only(self) -> bool:
        return self._is_alias_path_only

    @cached_property
    def is_append_action(self) -> bool:
        return not self.subcommand_dest and _is_append_action(self.field_info)

    @cached_property
    def is_parser_submodel(self) -> bool:
        return not self.subcommand_dest and bool(self.sub_models) and not self.is_append_action

    @cached_property
    def is_no_decode(self) -> bool:
        metadata = _get_field_metadata(self.field_info)
        return NoDecode in metadata or (self.enable_decoding is False and ForceDecode not in metadata)


T = TypeVar('T')
CliSubCommand = Annotated[T | None, _CliSubCommand]
CliPositionalArg = Annotated[T, _CliPositionalArg]
CliVariadicArg = Annotated[T, _CliVariadicArg]
_CliBoolFlag = TypeVar('_CliBoolFlag', bound=bool)
CliImplicitFlag = Annotated[_CliBoolFlag, _CliImplicitFlag]
CliExplicitFlag = Annotated[_CliBoolFlag, _CliExplicitFlag]
CliToggleFlag = Annotated[_CliBoolFlag, _CliToggleFlag]
CliDualFlag = Annotated[_CliBoolFlag, _CliDualFlag]
CLI_SUPPRESS = SUPPRESS
CliSuppress = Annotated[T, CLI_SUPPRESS]
CliUnknownArgs = Annotated[list[str], Field(default=[]), _CliUnknownArgs, NoDecode]


class CliSettingsSource(EnvSettingsSource, Generic[T]):
    """
    Source class for loading settings values from CLI.

    Note:
        A `CliSettingsSource` connects with a `root_parser` object by using the parser methods to add
        `settings_cls` fields as command line arguments. The `CliSettingsSource` internal parser representation
        is based upon the `argparse` parsing library, and therefore, requires the parser methods to support
        the same attributes as their `argparse` library counterparts.

    Args:
        cli_prog_name: The CLI program name to display in help text. Defaults to `None` if cli_parse_args is `None`.
            Otherwise, defaults to sys.argv[0].
        cli_parse_args: The list of CLI arguments to parse. Defaults to None.
            If set to `True`, defaults to sys.argv[1:].
        cli_parse_none_str: The CLI string value that should be parsed (e.g. "null", "void", "None", etc.) into `None`
            type(None). Defaults to "null" if cli_avoid_json is `False`, and "None" if cli_avoid_json is `True`.
        cli_hide_none_type: Hide `None` values in CLI help text. Defaults to `False`.
        cli_avoid_json: Avoid complex JSON objects in CLI help text. Defaults to `False`.
        cli_enforce_required: Enforce required fields at the CLI. Defaults to `False`.
        cli_use_class_docs_for_groups: Use class docstrings in CLI group help text instead of field descriptions.
            Defaults to `False`.
        cli_show_env_vars: Show resolved environment variable names in CLI help text. Defaults to `False`.
        cli_exit_on_error: Determines whether or not the internal parser exits with error info when an error occurs.
            Defaults to `True`.
        cli_prefix: Prefix for command line arguments added under the root parser. Defaults to "".
        cli_flag_prefix_char: The flag prefix character to use for CLI optional arguments. Defaults to '-'.
        cli_implicit_flags: Controls how `bool` fields are exposed as CLI flags.

            - False (default): no implicit flags are generated; booleans must be set explicitly (e.g. --flag=true).
            - True / 'dual': optional boolean fields generate both positive and negative forms (--flag and --no-flag).
            - 'toggle': required boolean fields remain in 'dual' mode, while optional boolean fields generate a single
              flag aligned with the default value (if default=False, expose --flag; if default=True, expose --no-flag).
        cli_ignore_unknown_args: Whether to ignore unknown CLI args and parse only known ones. Defaults to `False`.
        cli_kebab_case: CLI args use kebab case. Defaults to `False`.
        cli_shortcuts: Mapping of target field name to alias names. Defaults to `None`.
        case_sensitive: Whether CLI "--arg" names should be read with case-sensitivity. Defaults to `True`.
            Note: Case-insensitive matching is only supported on the internal root parser and does not apply to CLI
            subcommands.
        root_parser: The root parser object.
        parse_args_method: The root parser parse args method. Defaults to `argparse.ArgumentParser.parse_args`.
        add_argument_method: The root parser add argument method. Defaults to `argparse.ArgumentParser.add_argument`.
        add_argument_group_method: The root parser add argument group method.
            Defaults to `argparse.ArgumentParser.add_argument_group`.
        add_parser_method: The root parser add new parser (sub-command) method.
            Defaults to `argparse._SubParsersAction.add_parser`.
        add_subparsers_method: The root parser add subparsers (sub-commands) method.
            Defaults to `argparse.ArgumentParser.add_subparsers`.
        format_help_method: The root parser format help method. Defaults to `argparse.ArgumentParser.format_help`.
        formatter_class: A class for customizing the root parser help text. Defaults to `argparse.RawDescriptionHelpFormatter`.
    """

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        cli_prog_name: str | None = None,
        cli_parse_args: bool | list[str] | tuple[str, ...] | None = None,
        cli_parse_none_str: str | None = None,
        cli_hide_none_type: bool | None = None,
        cli_avoid_json: bool | None = None,
        cli_enforce_required: bool | None = None,
        cli_use_class_docs_for_groups: bool | None = None,
        cli_show_env_vars: bool | None = None,
        cli_exit_on_error: bool | None = None,
        cli_prefix: str | None = None,
        cli_flag_prefix_char: str | None = None,
        cli_implicit_flags: bool | Literal['dual', 'toggle'] | None = None,
        cli_ignore_unknown_args: bool | None = None,
        cli_kebab_case: bool | Literal['all', 'no_enums'] | None = None,
        cli_shortcuts: Mapping[str, str | list[str]] | None = None,
        case_sensitive: bool | None = True,
        root_parser: Any = None,
        parse_args_method: Callable[..., Any] | None = None,
        add_argument_method: Callable[..., Any] | None = ArgumentParser.add_argument,
        add_argument_group_method: Callable[..., Any] | None = ArgumentParser.add_argument_group,
        add_parser_method: Callable[..., Any] | None = _SubParsersAction.add_parser,
        add_subparsers_method: Callable[..., Any] | None = ArgumentParser.add_subparsers,
        format_help_method: Callable[..., Any] | None = ArgumentParser.format_help,
        formatter_class: Any = RawDescriptionHelpFormatter,
        _env_settings_source: EnvSettingsSource | None = None,
        _init_state: InitState | None = None,
    ) -> None:
        config = settings_cls.model_config
        # `sys.argv[0]` is only looked up when needed, as `sys.argv` may be empty in an embedded interpreter.
        self.cli_prog_name = cli_prog_name if cli_prog_name is not None else config.get('cli_prog_name', sys.argv[0])
        self.cli_hide_none_type = _resolve_setting(cli_hide_none_type, config, 'cli_hide_none_type', False)
        self.cli_avoid_json = _resolve_setting(cli_avoid_json, config, 'cli_avoid_json', False)
        if not cli_parse_none_str:
            cli_parse_none_str = config.get('env_parse_none_str') or config.get('cli_parse_none_str')
        if not cli_parse_none_str:
            cli_parse_none_str = 'None' if self.cli_avoid_json is True else 'null'
        self.cli_parse_none_str = cli_parse_none_str
        self.cli_enforce_required = _resolve_setting(cli_enforce_required, config, 'cli_enforce_required', False)
        self.cli_use_class_docs_for_groups = _resolve_setting(
            cli_use_class_docs_for_groups, config, 'cli_use_class_docs_for_groups', False
        )
        self.cli_show_env_vars = _resolve_setting(cli_show_env_vars, config, 'cli_show_env_vars', False)
        self.cli_exit_on_error = _resolve_setting(cli_exit_on_error, config, 'cli_exit_on_error', True)
        self.cli_prefix = _resolve_setting(cli_prefix, config, 'cli_prefix', '')
        self.cli_flag_prefix_char = _resolve_setting(cli_flag_prefix_char, config, 'cli_flag_prefix_char', '-')
        self._cli_flag_prefix = self.cli_flag_prefix_char * 2
        if self.cli_prefix:
            if (
                self.cli_prefix.startswith('.')
                or self.cli_prefix.endswith('.')
                or not self.cli_prefix.replace('.', '').isidentifier()
            ):
                raise SettingsError(f'CLI settings source prefix is invalid: {self.cli_prefix}')
            self.cli_prefix += '.'
        self.cli_implicit_flags = _resolve_setting(cli_implicit_flags, config, 'cli_implicit_flags', False)
        self.cli_ignore_unknown_args = _resolve_setting(
            cli_ignore_unknown_args, config, 'cli_ignore_unknown_args', False
        )
        self.cli_kebab_case = _resolve_setting(cli_kebab_case, config, 'cli_kebab_case', False)
        self.cli_shortcuts = _resolve_setting(cli_shortcuts, config, 'cli_shortcuts')
        self._env_settings_source: EnvSettingsSource | None = None
        if self.cli_show_env_vars:
            self._env_settings_source = _env_settings_source or EnvSettingsSource(settings_cls)
        self._env_var_names: dict[str, tuple[str, ...]] = {}

        case_sensitive = case_sensitive if case_sensitive is not None else True
        if not case_sensitive and root_parser is not None:
            raise SettingsError('Case-insensitive matching is only supported on the internal root parser')

        super().__init__(
            settings_cls,
            env_nested_delimiter='.',
            env_parse_none_str=self.cli_parse_none_str,
            env_parse_enums=True,
            env_prefix=self.cli_prefix,
            case_sensitive=case_sensitive,
            # An explicitly empty CLI argument is a value, not an unset one.
            env_ignore_empty=False,
            env_nested_max_split=0,
            _init_state=_init_state,
        )

        root_parser = (
            _CliInternalArgParser(
                cli_exit_on_error=self.cli_exit_on_error,
                prog=self.cli_prog_name,
                description=_escape_argparse_description(_get_model_description(settings_cls)),
                formatter_class=formatter_class,
                prefix_chars=self.cli_flag_prefix_char,
                allow_abbrev=False,
                add_help=False,
            )
            if root_parser is None
            else root_parser
        )
        self._connect_root_parser(
            root_parser=root_parser,
            parse_args_method=parse_args_method,
            add_argument_method=add_argument_method,
            add_argument_group_method=add_argument_group_method,
            add_parser_method=add_parser_method,
            add_subparsers_method=add_subparsers_method,
            format_help_method=format_help_method,
            formatter_class=formatter_class,
        )

        if cli_parse_args not in (None, False):
            if cli_parse_args is True:
                cli_parse_args = sys.argv[1:]
            elif not isinstance(cli_parse_args, (list, tuple)):
                raise SettingsError(
                    f'cli_parse_args must be a list or tuple of strings, received {type(cli_parse_args)}'
                )
            self._load_env_vars(parsed_args=self._parse_args(self.root_parser, cli_parse_args))

    @property
    def env_var_names(self) -> Mapping[str, tuple[str, ...]]:
        """Resolved environment variable names for CLI arguments."""
        return self._env_var_names.copy()

    @overload
    def __call__(self) -> dict[str, Any]: ...

    @overload
    def __call__(self, *, args: list[str] | tuple[str, ...] | bool) -> CliSettingsSource[T]:
        """
        Parse and load the command line arguments list into the CLI settings source.

        Args:
            args:
                The command line arguments to parse and load. Defaults to `None`, which means do not parse
                command line arguments. If set to `True`, defaults to sys.argv[1:]. If set to `False`, does
                not parse command line arguments.

        Returns:
            CliSettingsSource: The object instance itself.
        """

    @overload
    def __call__(self, *, parsed_args: Namespace | SimpleNamespace | dict[str, Any]) -> CliSettingsSource[T]:
        """
        Loads parsed command line arguments into the CLI settings source.

        Note:
            The parsed args must be in `argparse.Namespace`, `SimpleNamespace`, or vars dictionary
            (e.g., vars(argparse.Namespace)) format.

        Args:
            parsed_args: The parsed args to load.

        Returns:
            CliSettingsSource: The object instance itself.
        """

    def __call__(
        self,
        *,
        args: list[str] | tuple[str, ...] | bool | None = None,
        parsed_args: Namespace | SimpleNamespace | dict[str, list[str] | str] | None = None,
    ) -> dict[str, Any] | CliSettingsSource[T]:
        if args is not None and parsed_args is not None:
            raise SettingsError('`args` and `parsed_args` are mutually exclusive')
        if args is not None:
            # Unknown arguments belong to this parse, including unselected commands.
            for dest in self._cli_unknown_args:
                self._cli_unknown_args[dest] = []
            self._unclaimed_unknown_args.clear()
            if args is False:
                return self._load_env_vars(parsed_args={})
            if args is True:
                args = sys.argv[1:]
            return self._load_env_vars(parsed_args=self._parse_args(self.root_parser, args))
        if parsed_args is not None:
            return self._load_env_vars(parsed_args=copy.copy(parsed_args), reset_unselected=True)
        return super().__call__()

    @overload
    def _load_env_vars(self) -> Mapping[str, str | None]: ...

    @overload
    def _load_env_vars(
        self, *, parsed_args: Namespace | SimpleNamespace | dict[str, Any], reset_unselected: bool = False
    ) -> CliSettingsSource[T]:
        """
        Loads the parsed command line arguments into the CLI environment settings variables.

        Note:
            The parsed args must be in `argparse.Namespace`, `SimpleNamespace`, or vars dictionary
            (e.g., vars(argparse.Namespace)) format.

        Args:
            parsed_args: The parsed args to load.

        Returns:
            CliSettingsSource: The object instance itself.
        """

    def _load_env_vars(
        self,
        *,
        parsed_args: Namespace | SimpleNamespace | dict[str, list[str] | str] | None = None,
        reset_unselected: bool = False,
    ) -> Mapping[str, str | None] | CliSettingsSource[T]:
        if parsed_args is None:
            return {}

        if isinstance(parsed_args, (Namespace, SimpleNamespace)):
            parsed_args = vars(parsed_args)

        selected_subcommands = self._resolve_parsed_args(parsed_args)
        unselected_subcommands = self._unset_unselected_subcommands(parsed_args, selected_subcommands)
        if reset_unselected:
            # External parser calls can leave captures from an unselected command.
            self._reset_unknown_args(tuple(f'{dest}.' for dest in unselected_subcommands))

        parsed_args = {
            key: val
            for key, val in parsed_args.items()
            if not key.endswith(':subcommand') and val is not PydanticUndefined
        }
        if selected_subcommands:
            last_selected_subcommand = max(selected_subcommands, key=len)
            if not any(field_name.startswith(f'{last_selected_subcommand}.') for field_name in parsed_args):
                parsed_args.setdefault(last_selected_subcommand, '{}')
        else:
            last_selected_subcommand = ''

        # parse_known_args lets a subcommand record leftovers. A root token that was
        # not stored on a root CliUnknownArgs field is still an error, including when
        # the selected subcommand accepts unknowns of its own.
        if not self.cli_ignore_unknown_args and self._cli_unknown_args:
            root_dests = set(self._unknown_dests_by_parser.get(id(self._root_parser), ()))
            root_accepts_unknown = any(not self._unknown_dest_prefixes.get(dest) for dest in root_dests)
            if last_selected_subcommand:
                # Match command path components, not substrings of other names.
                selected_accepts_unknown = any(
                    dest.rsplit('.', 1)[0] == last_selected_subcommand
                    or last_selected_subcommand.startswith(f'{dest.rsplit(".", 1)[0]}.')
                    for dest in self._cli_unknown_args
                )
            else:
                selected_accepts_unknown = True

            if self._unclaimed_unknown_args and not root_accepts_unknown:
                pending = self._unclaimed_unknown_args.copy()
            elif not selected_accepts_unknown:
                pending = next((args for args in self._cli_unknown_args.values() if args), [])
            else:
                pending = []
            if pending:
                # Consumed errors must not poison a later external parse.
                self._unclaimed_unknown_args.clear()
                if isinstance(self.root_parser, ArgumentParser):
                    self.root_parser.error(f'unrecognized arguments: {" ".join(pending)}')
                raise SystemExit(2)

        parsed_args.update(self._cli_unknown_args)

        self.env_vars = parse_env_vars(
            cast(Mapping[str, str], parsed_args),
            self.case_sensitive,
            self.env_ignore_empty,
            self.cli_parse_none_str,
        )

        return self

    def _resolve_parsed_args(self, parsed_args: dict[str, list[str] | str]) -> list[str]:
        selected_subcommands: list[str] = []
        for field_name, val in list(parsed_args.items()):
            if isinstance(val, list):
                if self._is_nested_alias_path_only_workaround(parsed_args, field_name, val):
                    # Workaround for nested alias path environment variables not being handled.
                    # See https://github.com/pydantic/pydantic-settings/issues/670
                    continue

                cli_arg = self._parser_map.get(field_name, {}).get(None)
                if cli_arg and cli_arg.is_no_decode:
                    # `nargs='*'` accepts the option with no values. Joining to '' would make the arg
                    # indistinguishable from unset (and dropped entirely under env_ignore_empty), so keep
                    # the empty list intact. A NoDecode value is never JSON decoded, so '[]' is not usable.
                    parsed_args[field_name] = ','.join(val) if val else val
                    continue

                parsed_args[field_name] = self._merge_parsed_list(val, field_name)
            elif field_name.endswith(':subcommand') and val is not None:
                selected_subcommands.append(self._parser_map[field_name][val].dest)
            elif self.cli_kebab_case == 'all' and isinstance(val, str):
                snake_val = val.replace('-', '_')
                cli_arg = self._parser_map.get(field_name, {}).get(None)
                if (
                    cli_arg
                    and cli_arg.field_info.annotation
                    and (snake_val in cli_arg.get_enum_names(cli_arg.field_info.annotation, False))
                ):
                    if '_' in val:
                        raise ValueError(f'Input should be kebab-case "{val.replace("_", "-")}", not "{val}"')
                    parsed_args[field_name] = snake_val

        return selected_subcommands

    def _is_nested_alias_path_only_workaround(
        self, parsed_args: dict[str, list[str] | str], field_name: str, val: list[str]
    ) -> bool:
        """
        Workaround for nested alias path environment variables not being handled.
        See https://github.com/pydantic/pydantic-settings/issues/670
        """
        known_arg = self._parser_map.get(field_name, {}).values()
        if not known_arg:
            return False
        arg = next(iter(known_arg))
        if arg.is_alias_path_only and arg.arg_prefix.endswith('.'):
            del parsed_args[field_name]
            nested_dest = arg.arg_prefix[:-1]
            merged_val = self._merge_parsed_list(val, field_name)
            try:
                # Only splice in one complete JSON value, so it cannot close itself early and inject sibling keys
                # into the parent object. The original text is kept to preserve number precision.
                json.loads(merged_val)
            except ValueError as e:
                raise SettingsError(f'Parsing error encountered for {field_name}: {e}') from e
            nested_val = f'{json.dumps(arg.preferred_alias)}: {merged_val}'
            parsed_args[nested_dest] = (
                f'{{{nested_val}}}'
                if nested_dest not in parsed_args
                else f'{parsed_args[nested_dest][:-1]}, {nested_val}}}'
            )
            return True
        return False

    def _get_merge_parsed_list_types(self, parsed_list: list[str], field_name: str) -> tuple[type | None, type | None]:
        merge_type = self._cli_dict_args.get(field_name, list)
        if merge_type is list or not any(
            type_
            for type_ in _get_union_members(merge_type)
            if type_ is not type(None) and not _is_mapping_annotation(type_)
        ):
            inferred_type = merge_type
        else:
            inferred_type = list if parsed_list and (len(parsed_list) > 1 or parsed_list[0].startswith('[')) else str

        return merge_type, inferred_type

    def _merged_list_to_str(self, merged_list: list[str], field_name: str) -> str:
        if not merged_list:
            # `nargs='*'` accepts the option with no values, which consumes nothing.
            # There is no cli_arg left to infer decoding from, and '' is not decodable.
            return '[]'
        decode_list: list[str] = []
        is_use_decode: bool | None = None
        cli_arg_map = self._parser_map.get(field_name, {})
        try:
            list_adapter: Any = TypeAdapter(cast('Any', next(iter(cli_arg_map.values())).field_info.annotation))
            is_num_type_str = type(next(iter(list_adapter.validate_python(['1'])))) is str
        except Exception:
            is_num_type_str = None
        for index, item in enumerate(merged_list):
            cli_arg = cli_arg_map.get(index)
            is_decode = cli_arg is None or not cli_arg.is_no_decode
            if is_use_decode is None:
                is_use_decode = is_decode
            elif is_use_decode != is_decode:
                raise SettingsError('Mixing Decode and NoDecode across different AliasPath fields is not allowed')
            if is_use_decode:
                # Only a bare number is given a type here; a quoted one was written as a string and stays one.
                if _JSON_NUMBER.fullmatch(item):
                    item = f'"{item}"' if is_num_type_str else item
            elif item.startswith('"') and item.endswith('"'):
                item = item[1:-1]
            decode_list.append(item)
        merged_list_str = ','.join(decode_list)
        return f'[{merged_list_str}]' if is_use_decode else merged_list_str

    def _merge_parsed_list(self, parsed_list: list[str], field_name: str) -> str:
        try:
            merged_list: list[str] = []
            is_last_consumed_a_value = False
            merge_type, inferred_type = self._get_merge_parsed_list_types(parsed_list, field_name)
            for val in parsed_list:
                if not isinstance(val, str):
                    # If val is not a string, it's from an external parser and we can ignore parsing the rest of the
                    # list.
                    break
                val = val.strip()
                is_empty_array = False
                is_json_array = val.startswith('[') and val.endswith(']')
                if is_json_array:
                    val = val[1:-1].strip()
                    is_empty_array = not val
                while val:
                    val = val.strip()
                    if val.startswith(','):
                        val = self._consume_comma(val, merged_list, is_last_consumed_a_value)
                        is_last_consumed_a_value = False
                    else:
                        if val.startswith(('{', '[')):
                            val = self._consume_object_or_array(val, merged_list)
                        else:
                            cli_arg = self._parser_map.get(field_name, {}).get(len(merged_list))
                            decode = cli_arg is None or not cli_arg.is_no_decode
                            try:
                                val = self._consume_string_or_number(
                                    val, merged_list, merge_type, decode, is_json_array
                                )
                            except ValueError:
                                if merge_type is inferred_type:
                                    raise
                                merge_type = inferred_type
                                val = self._consume_string_or_number(
                                    val, merged_list, merge_type, decode, is_json_array
                                )
                        is_last_consumed_a_value = True
                if not is_last_consumed_a_value and not is_empty_array:
                    # An explicitly empty array contributes no items, unlike a missing value.
                    val = self._consume_comma(val, merged_list, is_last_consumed_a_value)

            if merge_type is str:
                return merged_list[0]
            if merge_type is list:
                return self._merged_list_to_str(merged_list, field_name)
            merged_dict: dict[str, str] = {}
            for item in merged_list:
                merged_dict.update(json.loads(item))
            return json.dumps(merged_dict)
        except Exception as e:
            raise SettingsError(f'Parsing error encountered for {field_name}: {e}') from e

    def _consume_comma(self, item: str, merged_list: list[str], is_last_consumed_a_value: bool) -> str:
        if not is_last_consumed_a_value:
            merged_list.append('""')
        return item[1:]

    def _consume_object_or_array(self, item: str, merged_list: list[str]) -> str:
        count = 1
        close_delim = '}' if item.startswith('{') else ']'
        in_str = escaped = False
        for consumed in range(1, len(item)):
            if in_str:
                # A backslash escapes only the next character, so the quote in `"a\\"` still ends the string.
                if escaped:
                    escaped = False
                elif item[consumed] == '\\':
                    escaped = True
                elif item[consumed] == '"':
                    in_str = False
            elif item[consumed] == '"':
                in_str = True
            elif item[consumed] in ('{', '['):
                count += 1
            elif item[consumed] in ('}', ']'):
                count -= 1
                if item[consumed] == close_delim and count == 0:
                    merged_list.append(item[: consumed + 1])
                    return item[consumed + 1 :]
        raise SettingsError(f'Missing end delimiter "{close_delim}"')

    def _consume_string_or_number(
        self, item: str, merged_list: list[str], merge_type: type[Any] | None, decode: bool, is_json_array: bool
    ) -> str:
        if decode and is_json_array and merge_type is list and item.startswith('"'):
            # Inside a JSON array, a quoted value is a JSON string, so its escapes (`\"`, `\n`, `\u00e9`) are decoded.
            _, consumed = json.JSONDecoder().raw_decode(item)
            if item[consumed:].strip() and not item[consumed:].lstrip().startswith(','):
                raise SettingsError('Expected a comma after a quoted list value')
            merged_list.append(item[:consumed])
            return item[consumed:]
        consumed = 0 if merge_type is not str else len(item)
        is_find_end_quote = False
        while consumed < len(item):
            if item[consumed] == '"' and (consumed == 0 or item[consumed - 1] != '\\'):
                is_find_end_quote = not is_find_end_quote
            if not is_find_end_quote and item[consumed] == ',':
                break
            consumed += 1
        if is_find_end_quote:
            raise SettingsError('Mismatched quotes')
        val_string = item[:consumed].strip()
        if merge_type in (list, str):
            if not _JSON_NUMBER.fullmatch(val_string):
                if val_string == self.cli_parse_none_str:
                    val_string = 'null'
                if decode and merge_type is list and len(val_string) > 1 and val_string[0] == val_string[-1] == '"':
                    # Outside a JSON array, quotes only group a value (e.g. one with a comma), so its backslashes are
                    # literal, as in a Windows path like `"C:\temp"`, apart from `\"` for a quote.
                    val_string = json.dumps(val_string[1:-1].replace('\\"', '"'))
                elif val_string not in ('true', 'false', 'null') and not val_string.startswith('"'):
                    val_string = json.dumps(val_string) if decode else f'"{val_string}"'
            merged_list.append(val_string)
        else:
            key, val = (kv for kv in val_string.split('=', 1))
            if key.startswith('"') and not key.endswith('"') and not val.startswith('"') and val.endswith('"'):
                raise ValueError(f'Dictionary key=val parameter is a quoted string: {val_string}')
            key, val = key.strip('"'), val.strip('"')
            merged_list.append(json.dumps({key: val}))
        return item[consumed:]

    def _verify_cli_flag_annotations(self, model: type[BaseModel], field_name: str, field_info: FieldInfo) -> None:
        if _CliImplicitFlag in field_info.metadata:
            cli_flag_name = 'CliImplicitFlag'
        elif _CliExplicitFlag in field_info.metadata:
            cli_flag_name = 'CliExplicitFlag'
        elif _CliToggleFlag in field_info.metadata:
            cli_flag_name = 'CliToggleFlag'
            if not isinstance(field_info.default, bool):
                raise SettingsError(
                    f'{cli_flag_name} argument {model.__name__}.{field_name} must have a default bool value'
                )
        elif _CliDualFlag in field_info.metadata:
            cli_flag_name = 'CliDualFlag'
        else:
            return

        if field_info.annotation is not bool:
            raise SettingsError(f'{cli_flag_name} argument {model.__name__}.{field_name} is not of type bool')

    def _sort_arg_fields(self, model: type[BaseModel]) -> list[tuple[str, FieldInfo]]:
        positional_variadic_arg: list[tuple[str, FieldInfo]] = []
        positional_args, subcommand_args, optional_args = [], [], []
        validate_by_alias = _validate_by_alias_enabled(_get_model_config(model))
        for field_name, field_info in _get_model_fields(model).items():
            if _CliSubCommand in field_info.metadata:
                if not field_info.is_required():
                    raise SettingsError(f'subcommand argument {model.__name__}.{field_name} has a default value')
                alias_names, *_ = _get_alias_names(field_name, field_info, validate_by_alias=validate_by_alias)
                if len(alias_names) > 1:
                    raise SettingsError(f'subcommand argument {model.__name__}.{field_name} has multiple aliases')
                field_types = [type_ for type_ in get_args(field_info.annotation) if type_ is not type(None)]
                for field_type in field_types:
                    if not _is_model_or_dataclass(field_type):
                        raise SettingsError(
                            f'subcommand argument {model.__name__}.{field_name} has type not derived from BaseModel'
                        )
                subcommand_args.append((field_name, field_info))
            elif _CliPositionalArg in field_info.metadata:
                alias_names, *_ = _get_alias_names(field_name, field_info, validate_by_alias=validate_by_alias)
                if len(alias_names) > 1:
                    raise SettingsError(f'positional argument {model.__name__}.{field_name} has multiple aliases')
                if not _is_append_action(field_info):
                    positional_args.append((field_name, field_info))
                else:
                    positional_variadic_arg.append((field_name, field_info))
            else:
                self._verify_cli_flag_annotations(model, field_name, field_info)
                optional_args.append((field_name, field_info))

        if positional_variadic_arg:
            if len(positional_variadic_arg) > 1:
                field_names = ', '.join([name for name, info in positional_variadic_arg])
                raise SettingsError(f'{model.__name__} has multiple variadic positional arguments: {field_names}')
            if subcommand_args:
                field_names = ', '.join([name for name, info in positional_variadic_arg + subcommand_args])
                raise SettingsError(
                    f'{model.__name__} has variadic positional arguments and subcommand arguments: {field_names}'
                )

        return positional_args + positional_variadic_arg + subcommand_args + optional_args

    @property
    def root_parser(self) -> T:
        """The connected root parser instance."""
        return self._root_parser

    def _connect_parser_method(
        self, parser_method: Callable[..., Any] | None, method_name: str, *args: Any, **kwargs: Any
    ) -> Callable[..., Any]:
        if (
            parser_method is not None
            and self.case_sensitive is False
            and method_name == 'parse_args_method'
            and isinstance(self._root_parser, _CliInternalArgParser)
        ):

            def parse_args_insensitive_method(
                root_parser: _CliInternalArgParser,
                args: list[str] | tuple[str, ...] | None = None,
                namespace: Namespace | None = None,
            ) -> Any:
                split_args = shlex.split(shlex.join(args)) if args else []
                insensitive_args = self._lower_option_names(root_parser, split_args)
                return parser_method(root_parser, insensitive_args, namespace)

            return parse_args_insensitive_method

        if parser_method is None:

            def none_parser_method(*args: Any, **kwargs: Any) -> Any:
                raise SettingsError(
                    f'cannot connect CLI settings source root parser: {method_name} is set to `None` but is needed for connecting'
                )

            return none_parser_method

        return parser_method

    def _lower_option_names(self, parser: ArgumentParser, args: list[str]) -> list[str]:
        """Lowercase the options in `args` that `parser` registers, keeping every other arg as typed.

        Args after a subcommand name are matched against that subcommand's parser only.
        """
        subparsers = {
            name: subparser
            for action in parser._actions
            if isinstance(action, _SubParsersAction)
            for name, subparser in action.choices.items()
        }
        flag_prefix = rf'\{self.cli_flag_prefix_char}{{1,2}}'
        lowered: list[str] = []
        # how many of the next args are values of the last option, `None` for any number
        values_left: int | None = 0
        for index, arg in enumerate(args):
            if arg == '--':
                # everything after '--' is a positional value, not an option
                return lowered + args[index:]
            matched = re.match(rf'^({flag_prefix}[^\s=]+)(.*)', arg)
            if not matched or _NEGATIVE_NUMBER.match(arg):
                if values_left != 0:
                    if values_left is not None:
                        values_left -= 1
                elif arg in subparsers:
                    return lowered + [arg] + self._lower_option_names(subparsers[arg], args[index + 1 :])
                lowered.append(arg)
                continue
            arg, action = self._lower_option(matched.group(1), matched.group(2), parser._option_string_actions)
            values_left = _count_option_values(action)
            lowered.append(arg)
        return lowered

    def _lower_option(self, flag: str, rest: str, option_actions: Mapping[str, Action]) -> tuple[str, Action | None]:
        """Lowercase a registered option, or the short options in a token like `-P80` or `-VP80`.

        Returns the arg and, when its value isn't attached, the action that takes the following args as values.
        """
        if flag.lower() in option_actions:
            return flag.lower() + rest, None if rest else option_actions[flag.lower()]
        prefix = self.cli_flag_prefix_char
        arg = flag + rest
        if arg.startswith(prefix * 2):
            # not a registered option, keep the arg as typed
            return arg, None
        for index in range(1, len(arg)):
            action = option_actions.get(prefix + arg[index].lower())
            if action is None:
                # not a registered short option, keep the arg as typed
                return arg, None
            if action.nargs != 0:
                # argparse reads the rest of the arg as the option value
                value = arg[index + 1 :]
                return prefix + arg[1 : index + 1].lower() + value, None if value else action
        # only flags that take no value, e.g. `-VQ`
        return arg.lower(), None

    def _connect_group_method(self, add_argument_group_method: Callable[..., Any] | None) -> Callable[..., Any]:
        add_argument_group = self._connect_parser_method(add_argument_group_method, 'add_argument_group_method')

        def add_group_method(parser: Any, **kwargs: Any) -> Any:
            if not kwargs.pop('_is_cli_mutually_exclusive_group'):
                kwargs.pop('required')
                return add_argument_group(parser, **kwargs)
            main_group_kwargs = {arg: kwargs.pop(arg) for arg in ['title', 'description'] if arg in kwargs}
            main_group_kwargs['title'] += ' (mutually exclusive)'
            group = add_argument_group(parser, **main_group_kwargs)
            if not hasattr(group, 'add_mutually_exclusive_group'):
                raise SettingsError(
                    'cannot connect CLI settings source root parser: '
                    'group object is missing add_mutually_exclusive_group but is needed for connecting'
                )
            return group.add_mutually_exclusive_group(**kwargs)

        return add_group_method

    def _connect_root_parser(
        self,
        root_parser: T,
        parse_args_method: Callable[..., Any] | None,
        add_argument_method: Callable[..., Any] | None = ArgumentParser.add_argument,
        add_argument_group_method: Callable[..., Any] | None = ArgumentParser.add_argument_group,
        add_parser_method: Callable[..., Any] | None = _SubParsersAction.add_parser,
        add_subparsers_method: Callable[..., Any] | None = ArgumentParser.add_subparsers,
        format_help_method: Callable[..., Any] | None = ArgumentParser.format_help,
        formatter_class: Any = RawDescriptionHelpFormatter,
    ) -> None:
        self._cli_unknown_args: dict[str, list[str]] = {}
        self._unknown_dests_by_parser: dict[int, list[str]] = {}
        self._unknown_dest_prefixes: dict[str, set[str]] = {}
        self._unclaimed_unknown_args: list[str] = []
        self._captured_parsers: set[int] = set()

        def _parse_known_args(*args: Any, **kwargs: Any) -> Namespace:
            parsed, unknown_args = ArgumentParser.parse_known_args(*args, **kwargs)
            parser = args[0] if args else None
            self._store_unknown_args(parser, unknown_args)
            return cast(Namespace, parsed)

        self._root_parser = root_parser
        _is_default_parse_args = parse_args_method is None
        if parse_args_method is None:
            parse_args_method = _parse_known_args if self.cli_ignore_unknown_args else ArgumentParser.parse_args
        self._parse_args = self._connect_parser_method(parse_args_method, 'parse_args_method')
        self._add_argument = self._connect_parser_method(add_argument_method, 'add_argument_method')
        self._add_group = self._connect_group_method(add_argument_group_method)
        self._add_parser = self._connect_parser_method(add_parser_method, 'add_parser_method')
        self._add_subparsers = self._connect_parser_method(add_subparsers_method, 'add_subparsers_method')
        self._format_help = self._connect_parser_method(format_help_method, 'format_help_method')
        self._formatter_class = formatter_class
        self._cli_dict_args: dict[str, Any] = {}
        self._parser_map: defaultdict[str | FieldInfo, dict[int | str | type[BaseModel] | None, _CliArg]] = defaultdict(
            dict
        )
        self._add_default_help()
        self._add_parser_args(
            parser=self.root_parser,
            model=self.settings_cls,
            added_args=[],
            arg_prefix=self.env_prefix,
            subcommand_prefix=self.env_prefix,
            group=None,
            alias_prefixes=[],
            model_default=PydanticUndefined,
            model_path=set(),
            env_prefixes=self._root_env_prefixes(),
        )

        # If subcommands registered CliUnknownArgs fields but root does not have
        # cli_ignore_unknown_args=True, upgrade to parse_known_args so that argparse
        # does not error on unknown arguments destined for a subcommand.
        if self._cli_unknown_args and not self.cli_ignore_unknown_args and _is_default_parse_args:
            self._parse_args = self._connect_parser_method(_parse_known_args, 'parse_args_method')

    def _add_default_help(self) -> None:
        if isinstance(self._root_parser, _CliInternalArgParser):
            if not self.cli_prefix:
                validate_by_alias = _validate_by_alias_enabled(self.config)
                for field_name, field_info in _get_model_fields(self.settings_cls).items():
                    alias_names, *_ = _get_alias_names(
                        field_name, field_info, case_sensitive=self.case_sensitive, validate_by_alias=validate_by_alias
                    )
                    if 'help' in alias_names:
                        return

            self._add_argument(
                self.root_parser,
                f'{self._cli_flag_prefix[:1]}h',
                f'{self._cli_flag_prefix[:2]}help',
                action='help',
                default=SUPPRESS,
                help='show this help message and exit',
            )

    def _unset_unselected_subcommands(
        self, parsed_args: dict[str, list[str] | str], selected_subcommands: list[str]
    ) -> list[str]:
        unselected_subcommands: list[str] = []
        for arg_dest, arg_map in self._parser_map.items():
            if isinstance(arg_dest, str) and arg_dest.endswith(':subcommand'):
                for subcommand_dest in [arg.dest for arg in arg_map.values()]:
                    if subcommand_dest not in selected_subcommands:
                        parsed_args[subcommand_dest] = self.cli_parse_none_str
                        unselected_subcommands.append(subcommand_dest)
        return unselected_subcommands

    def _reset_unknown_args(self, prefixes: tuple[str, ...]) -> None:
        for dest in self._cli_unknown_args:
            if dest.startswith(prefixes):
                self._cli_unknown_args[dest] = []

    @staticmethod
    def _is_numeric_cli_token(token: str) -> bool:
        try:
            float(token)
            return True
        except ValueError:
            return False

    def _resolve_unknown_dest(
        self, token: str, nested_dests: list[tuple[str, list[str]]], base_dest: str | None
    ) -> str | None:
        if token.startswith('-') and len(token.lstrip('-')) > 0 and not self._is_numeric_cli_token(token):
            opt_name = token.lstrip('-').split('=', 1)[0]
            for dest, prefixes in nested_dests:
                if any(opt_name.startswith(p) for p in prefixes):
                    return dest
            return base_dest
        return None

    def _store_unknown_args(self, parser: Any, unknown_args: list[str]) -> None:
        dests = self._unknown_dests_by_parser.get(id(parser), ())
        if not dests:
            self._unclaimed_unknown_args = list(unknown_args)
            return

        if len(dests) == 1 and not self._unknown_dest_prefixes.get(dests[0]):
            self._cli_unknown_args[dests[0]] = list(unknown_args)
            if parser is self._root_parser:
                self._unclaimed_unknown_args = []
            return

        base_dest: str | None = None
        nested_dests: list[tuple[str, list[str]]] = []
        for dest in dests:
            prefixes = self._unknown_dest_prefixes.get(dest, set())
            if not prefixes:
                base_dest = dest
            else:
                nested_dests.append((dest, sorted(prefixes, key=len, reverse=True)))

        nested_dests.sort(key=lambda item: max(len(p) for p in item[1]), reverse=True)

        captured: dict[str, list[str]] = {dest: [] for dest in dests}
        unclaimed: list[str] = []
        current_target: str | None = base_dest
        expects_value: bool = False

        for idx, token in enumerate(unknown_args):
            if token == '--':
                remainder = unknown_args[idx:]
                (captured[base_dest] if base_dest is not None else unclaimed).extend(remainder)
                break

            resolved = self._resolve_unknown_dest(token, nested_dests, base_dest)
            is_opt = resolved is not None or (
                token.startswith('-') and len(token.lstrip('-')) > 0 and not self._is_numeric_cli_token(token)
            )

            if is_opt:
                target = resolved if resolved is not None else base_dest
                (captured[target] if target is not None else unclaimed).append(token)
                if '=' in token:
                    expects_value = False
                    current_target = base_dest
                else:
                    expects_value = True
                    current_target = target
            elif expects_value:
                (captured[current_target] if current_target is not None else unclaimed).append(token)
                expects_value = False
                current_target = base_dest
            else:
                (captured[base_dest] if base_dest is not None else unclaimed).append(token)
                current_target = base_dest

        for dest, tokens in captured.items():
            self._cli_unknown_args[dest] = tokens

        if parser is self._root_parser:
            self._unclaimed_unknown_args = unclaimed

    def _install_unknown_args_capture(self, parser: Any) -> None:
        if id(parser) in self._captured_parsers or not hasattr(parser, 'parse_known_args'):
            return
        self._captured_parsers.add(id(parser))
        original = parser.parse_known_args

        # Preserve custom parser positional and keyword parameters.
        def parse_known_args(*args: Any, **kwargs: Any) -> tuple[Namespace, list[str]]:
            parsed, unknown = original(*args, **kwargs)
            self._store_unknown_args(parser, unknown)
            # Keep leftovers on the subparser that failed to recognize them.
            # Returning them to the parent copies one list onto every field.
            if parser is not self._root_parser and id(parser) in self._unknown_dests_by_parser:
                unknown = []
            return parsed, unknown

        try:
            parser.parse_known_args = parse_known_args
        except AttributeError:
            # Slotted or read-only parsers keep returning leftovers to their parent.
            pass

    def _add_parser_args(  # noqa: C901
        self,
        parser: Any,
        model: type[BaseModel],
        added_args: list[str],
        arg_prefix: str,
        subcommand_prefix: str,
        group: Any,
        alias_prefixes: list[str],
        model_default: Any,
        is_model_suppressed: bool = False,
        discriminator_vals: dict[str, set[Any]] | None = None,
        is_last_discriminator: bool = True,
        model_path: set[type[BaseModel]] | None = None,
        env_prefixes: tuple[tuple[str, bool], ...] = (),
    ) -> ArgumentParser:
        if discriminator_vals is None:
            discriminator_vals = {}
        if model_path is None:  # pragma: no cover
            model_path = set()
        model_path = model_path | {model}
        subparsers: Any = None
        alias_path_args: dict[str, int | None] = {}
        # Ignore model default if the default is a model and not a subclass of the current model.
        model_default = (
            None
            if (_is_model_or_dataclass(type(model_default)) and not issubclass(type(model_default), model))
            else model_default
        )
        model_config = _get_model_config(model)
        validate_by_alias = _validate_by_alias_enabled(model_config)
        for field_name, field_info in self._sort_arg_fields(model):
            arg = _CliArg(
                parser=parser,
                field_info=field_info,
                parser_map=self._parser_map,
                model=model,
                field_name=field_name,
                arg_prefix=arg_prefix,
                case_sensitive=self.case_sensitive,
                populate_by_name=_validate_by_name_enabled(self.config),
                validate_by_alias=validate_by_alias,
                hide_none_type=self.cli_hide_none_type,
                kebab_case=self.cli_kebab_case,
                enable_decoding=self.config.get('enable_decoding'),
                env_prefix_len=self.env_prefix_len,
            )
            alias_path_args.update(arg.alias_paths)

            if arg.subcommand_dest:
                for sub_model in arg.sub_models:
                    subcommand_alias = arg.subcommand_alias(sub_model)
                    subcommand_arg = self._parser_map[arg.subcommand_dest][subcommand_alias]
                    subcommand_arg.args = [subcommand_alias]
                    subcommand_arg.kwargs['allow_abbrev'] = False
                    subcommand_arg.kwargs['formatter_class'] = self._formatter_class
                    subcommand_arg.kwargs['description'] = self._description_escape(_get_model_description(sub_model))
                    subcommand_help = None if len(arg.sub_models) > 1 else field_info.description
                    if self.cli_use_class_docs_for_groups:
                        subcommand_help = _get_model_description(sub_model)
                    subcommand_arg.kwargs['help'] = subcommand_help and self._help_escape(subcommand_help)

                    subparsers = (
                        self._add_subparsers(
                            parser,
                            title='subcommands',
                            dest=f'{arg_prefix}:subcommand',
                            description=self._description_escape(field_info.description)
                            if len(arg.sub_models) > 1
                            else None,
                        )
                        if subparsers is None
                        else subparsers
                    )

                    if hasattr(subparsers, 'metavar'):
                        subparsers.metavar = (
                            f'{subparsers.metavar[:-1]},{subcommand_alias}}}'
                            if subparsers.metavar
                            else f'{{{subcommand_alias}}}'
                        )

                    subcommand_arg.parser = self._add_parser(subparsers, *subcommand_arg.args, **subcommand_arg.kwargs)
                    if isinstance(subcommand_arg.parser, _CliInternalArgParser):
                        subcommand_arg.parser._cli_exit_on_error = self.cli_exit_on_error
                    self._add_parser_args(
                        parser=subcommand_arg.parser,
                        model=sub_model,
                        added_args=[],
                        arg_prefix=f'{arg.dest}.',
                        subcommand_prefix=f'{subcommand_prefix}{arg.preferred_alias}.',
                        group=None,
                        alias_prefixes=[],
                        model_default=PydanticUndefined,
                        model_path=model_path,
                        env_prefixes=self._nested_env_prefixes(
                            self._get_field_env_var_names(field_name, field_info, env_prefixes, model_config)
                        ),
                    )
            else:
                flag_prefix: str = self._cli_flag_prefix
                env_var_names = self._get_field_env_var_names(field_name, field_info, env_prefixes, model_config)
                arg.kwargs['dest'] = arg.dest
                arg.kwargs['default'] = CLI_SUPPRESS
                arg.kwargs['help'] = self._help_format(
                    field_name,
                    field_info,
                    model_default,
                    is_model_suppressed,
                    env_var_names,
                )
                arg.kwargs['metavar'] = self._metavar_format(field_info.annotation)
                arg.kwargs['required'] = (
                    self.cli_enforce_required and field_info.is_required() and model_default is PydanticUndefined
                )

                arg_names = self._get_arg_names(
                    arg,
                    subcommand_prefix,
                    alias_prefixes,
                    added_args,
                    discriminator_vals,
                    is_last_discriminator,
                )
                if not arg_names or (arg.kwargs['dest'] in added_args):
                    continue

                self._convert_append_action(arg.kwargs, field_info, arg.is_append_action)

                if _CliPositionalArg in field_info.metadata:
                    arg_names, flag_prefix = self._convert_positional_arg(
                        arg.kwargs, field_info, arg.preferred_alias, model_default
                    )

                self._convert_bool_flag(arg.kwargs, field_info, model_default)

                non_recursive_sub_models = [m for m in arg.sub_models if m not in model_path]
                if (
                    arg.is_parser_submodel
                    and not getattr(field_info.annotation, '__pydantic_root_model__', False)
                    and non_recursive_sub_models
                ):
                    # The nested model's own option takes its value as JSON (registered in _add_parser_submodels)
                    arg.args = [f'{flag_prefix}{name}' for name in arg_names]
                    self._add_parser_submodels(
                        parser,
                        model,
                        non_recursive_sub_models,
                        added_args,
                        arg_prefix,
                        subcommand_prefix,
                        flag_prefix,
                        arg_names,
                        arg.kwargs,
                        field_name,
                        field_info,
                        arg.alias_names,
                        model_default=model_default,
                        is_model_suppressed=is_model_suppressed,
                        model_path=model_path,
                        env_var_names=env_var_names,
                    )
                elif _CliUnknownArgs in field_info.metadata:
                    # Only parsers owning an unknown-argument field need capture.
                    dest = arg.kwargs['dest']
                    self._cli_unknown_args[dest] = []
                    self._unknown_dests_by_parser.setdefault(id(parser), []).append(dest)
                    raw_prefixes = [arg.arg_prefix] + [p for p in alias_prefixes if p.endswith('.')]
                    rel_prefixes: set[str] = set()
                    for p in raw_prefixes:
                        rel = p.replace(subcommand_prefix, '', 1)
                        if rel:
                            rel_prefixes.add(rel)
                            rel_prefixes.add(_CliArg.get_kebab_case(rel, self.cli_kebab_case))
                    self._unknown_dest_prefixes[dest] = rel_prefixes
                    self._install_unknown_args_capture(parser)
                elif not arg.is_alias_path_only:
                    if isinstance(group, dict):  # pragma: no cover
                        group = self._add_group(parser, **group)
                    context = parser if group is None else group
                    if arg.kwargs.get('action') == 'store_false':
                        flag_prefix += 'no-'
                    arg.args = [f'{flag_prefix[: 1 if len(name) == 1 else None]}{name}' for name in arg_names]
                    self._add_env_var_names(arg.dest, arg.kwargs['help'], env_var_names)
                    self._add_argument(context, *arg.args, **arg.kwargs)
                    added_args += list(arg_names)

        self._add_parser_alias_paths(parser, alias_path_args, added_args, arg_prefix, subcommand_prefix, group)
        return parser

    def _convert_append_action(self, kwargs: dict[str, Any], field_info: FieldInfo, is_append_action: bool) -> None:
        if _CliVariadicArg in field_info.metadata and not is_append_action:
            raise SettingsError(f'CliVariadicArg requires a Sequence, Set, or Mapping type for {kwargs["dest"]}')
        if is_append_action:
            if _CliVariadicArg in field_info.metadata:
                # A required variadic option must consume at least one value, otherwise a bare flag would
                # satisfy argparse and silently resolve to an empty list.
                kwargs['nargs'] = '+' if kwargs.get('required') else '*'
            else:
                kwargs['action'] = 'append'
            if _is_mapping_annotation(field_info.annotation):
                self._cli_dict_args[kwargs['dest']] = field_info.annotation

    def _convert_bool_flag(self, kwargs: dict[str, Any], field_info: FieldInfo, model_default: Any) -> None:
        if kwargs['metavar'] == 'bool':
            meta_bool_flags = [
                meta
                for meta in field_info.metadata
                if isinstance(meta, type) and issubclass(meta, _CliImplicitFlag | _CliExplicitFlag)
            ]
            if not meta_bool_flags and self.cli_implicit_flags:
                meta_bool_flags = [_CliImplicitFlag]
            if meta_bool_flags:
                bool_flag = meta_bool_flags.pop()
                if bool_flag is _CliImplicitFlag:
                    bool_flag = (
                        _CliToggleFlag
                        if self.cli_implicit_flags == 'toggle' and isinstance(field_info.default, bool)
                        else _CliDualFlag
                    )
                if bool_flag is _CliDualFlag:
                    del kwargs['metavar']
                    kwargs['action'] = BooleanOptionalAction
                elif bool_flag is _CliToggleFlag:
                    del kwargs['metavar']
                    kwargs['action'] = 'store_false' if field_info.default else 'store_true'

    def _convert_positional_arg(
        self, kwargs: dict[str, Any], field_info: FieldInfo, preferred_alias: str, model_default: Any
    ) -> tuple[list[str], str]:
        flag_prefix = ''
        arg_names = [kwargs['dest']]
        kwargs['default'] = PydanticUndefined
        kwargs['metavar'] = _CliArg.get_kebab_case(preferred_alias.upper(), self.cli_kebab_case)

        # Note: CLI positional args are always strictly required at the CLI. Therefore, use field_info.is_required in
        # conjunction with model_default instead of the derived kwargs['required'].
        is_required = field_info.is_required() and model_default is PydanticUndefined
        is_variadic = (
            kwargs.get('action') == 'append' or kwargs.get('nargs') == '*' or _CliVariadicArg in field_info.metadata
        )
        if is_variadic:
            kwargs.pop('action', None)
            kwargs['nargs'] = '+' if is_required else '*'
        elif not is_required:
            kwargs['nargs'] = '?'

        del kwargs['dest']
        del kwargs['required']
        return arg_names, flag_prefix

    def _get_arg_names(
        self,
        arg: _CliArg,
        subcommand_prefix: str,
        alias_prefixes: list[str],
        added_args: list[str],
        discriminator_vals: dict[str, set[Any]],
        is_last_discriminator: bool,
    ) -> list[str]:
        arg_names: list[str] = []
        for prefix in [arg.arg_prefix] + alias_prefixes:
            for name in arg.alias_names:
                arg_name = _CliArg.get_kebab_case(
                    f'{prefix}{name}'
                    if subcommand_prefix == self.env_prefix
                    else f'{prefix.replace(subcommand_prefix, "", 1)}{name}',
                    self.cli_kebab_case,
                )
                if arg_name not in added_args:
                    arg_names.append(arg_name)

        if self.cli_shortcuts:
            for target, aliases in self.cli_shortcuts.items():
                if target in arg_names:
                    alias_list = [aliases] if isinstance(aliases, str) else aliases
                    arg_names.extend(alias for alias in alias_list if alias not in added_args)

        tags: set[Any] = set()
        discriminators = discriminator_vals.get(arg.dest)
        if discriminators is not None:
            _annotation_contains_types(
                arg.field_info.annotation,
                (Literal,),
                is_include_origin=True,
                collect=tags,
            )
            discriminators.update(chain.from_iterable(get_args(tag) for tag in tags))
            if not is_last_discriminator:
                return []
            arg.kwargs['metavar'] = self._metavar_format(Literal[tuple(sorted(discriminators))])

        return arg_names

    def _add_parser_submodels(
        self,
        parser: Any,
        model: type[BaseModel],
        sub_models: list[type[BaseModel]],
        added_args: list[str],
        arg_prefix: str,
        subcommand_prefix: str,
        flag_prefix: str,
        arg_names: list[str],
        kwargs: dict[str, Any],
        field_name: str,
        field_info: FieldInfo,
        alias_names: tuple[str, ...],
        model_default: Any,
        is_model_suppressed: bool,
        model_path: set[type[BaseModel]] | None = None,
        env_var_names: tuple[str, ...] = (),
    ) -> None:
        if issubclass(model, CliMutuallyExclusiveGroup):
            # Argparse has deprecated "calling add_argument_group() or add_mutually_exclusive_group() on a
            # mutually exclusive group" (https://docs.python.org/3/library/argparse.html#mutual-exclusion).
            # Since nested models result in a group add, raise an exception for nested models in a mutually
            # exclusive group.
            raise SettingsError('cannot have nested models in a CliMutuallyExclusiveGroup')

        model_group_kwargs: dict[str, Any] = {}
        model_group_kwargs['title'] = f'{arg_names[0]} options'
        model_group_kwargs['description'] = field_info.description
        model_group_kwargs['required'] = kwargs['required']
        model_group_kwargs['_is_cli_mutually_exclusive_group'] = any(
            issubclass(model, CliMutuallyExclusiveGroup) for model in sub_models
        )
        if model_group_kwargs['_is_cli_mutually_exclusive_group'] and len(sub_models) > 1:
            raise SettingsError('cannot use union with CliMutuallyExclusiveGroup')
        if self.cli_use_class_docs_for_groups and len(sub_models) == 1:
            model_group_kwargs['description'] = _get_model_description(sub_models[0])

        if model_default is not PydanticUndefined:
            if _is_model_or_dataclass(type(model_default)):
                model_default = getattr(model_default, field_name)
        else:
            if field_info.default is not PydanticUndefined:
                model_default = field_info.default
            elif field_info.default_factory is not None:
                model_default = field_info.default_factory
        if model_default is None:
            desc_header = f'default: {self.cli_parse_none_str} (undefined)'
            if model_group_kwargs['description'] is not None:
                model_group_kwargs['description'] = dedent(f'{desc_header}\n{model_group_kwargs["description"]}')
            else:
                model_group_kwargs['description'] = desc_header

        preferred_alias = alias_names[0]
        is_model_suppressed = self._is_field_suppressed(field_info) or is_model_suppressed
        if is_model_suppressed:
            model_group_kwargs['description'] = CLI_SUPPRESS
        model_group_kwargs['description'] = self._description_escape(model_group_kwargs['description'])
        added_args.append(arg_names[0])
        kwargs['required'] = False
        kwargs['nargs'] = '?'
        kwargs['const'] = '{}'
        kwargs['help'] = (
            CLI_SUPPRESS
            if is_model_suppressed or self.cli_avoid_json
            else self._help_escape(
                self._help_format_env_vars(f'set {arg_names[0]} from JSON string (default: {{}})', env_var_names)
            )
        )
        self._add_env_var_names(kwargs['dest'], kwargs['help'], env_var_names)
        model_group = self._add_group(parser, **model_group_kwargs)
        self._add_argument(model_group, *(f'{flag_prefix}{name}' for name in arg_names), **kwargs)
        discriminator_vals: dict[str, set[Any]] = (
            {f'{arg_prefix}{preferred_alias}.{field_info.discriminator}': set()} if field_info.discriminator else {}
        )
        for sub_model in sub_models:
            self._add_parser_args(
                parser=parser,
                model=sub_model,
                added_args=added_args,
                arg_prefix=f'{arg_prefix}{preferred_alias}.',
                subcommand_prefix=subcommand_prefix,
                group=model_group,
                alias_prefixes=[f'{arg_prefix}{name}.' for name in alias_names[1:]],
                model_default=model_default,
                is_model_suppressed=is_model_suppressed,
                discriminator_vals=discriminator_vals,
                is_last_discriminator=sub_model is sub_models[-1],
                model_path=model_path,
                env_prefixes=self._nested_env_prefixes(env_var_names),
            )

    def _add_parser_alias_paths(
        self,
        parser: Any,
        alias_path_args: dict[str, int | None],
        added_args: list[str],
        arg_prefix: str,
        subcommand_prefix: str,
        group: Any,
    ) -> None:
        if alias_path_args:
            context = parser
            if group is not None:
                context = self._add_group(parser, **group) if isinstance(group, dict) else group
            for name, index in alias_path_args.items():
                dest = f'{arg_prefix}{name}'
                arg_name = (
                    dest
                    if subcommand_prefix == self.env_prefix
                    else f'{arg_prefix.replace(subcommand_prefix, "", 1)}{name}'
                )
                kwargs: dict[str, Any] = {}
                kwargs['dest'] = dest
                kwargs['default'] = CLI_SUPPRESS
                kwargs['help'] = 'pydantic alias path'
                kwargs['action'] = 'append'
                kwargs['metavar'] = 'list'
                if index is None:
                    kwargs['metavar'] = 'dict'
                    self._cli_dict_args[dest] = dict
                args = [f'{self._cli_flag_prefix}{arg_name}']
                for arg in self._parser_map[dest].values():
                    arg.args, arg.kwargs = args, kwargs
                self._add_argument(context, *args, **kwargs)
                added_args.append(arg_name)

    def _get_modified_args(self, obj: Any) -> tuple[str, ...]:
        if not self.cli_hide_none_type:
            return get_args(obj)
        return tuple([type_ for type_ in get_args(obj) if type_ is not type(None)])

    def _metavar_format_choices(self, args: list[str], obj_qualname: str | None = None) -> str:
        if 'JSON' in args:
            args = args[: args.index('JSON') + 1] + [arg for arg in args[args.index('JSON') + 1 :] if arg != 'JSON']
        metavar = ','.join(args)
        if obj_qualname:
            return f'{obj_qualname}[{metavar}]'
        return metavar if len(args) == 1 else f'{{{metavar}}}'

    def _metavar_format_recurse(self, obj: Any) -> str:
        """Pretty metavar representation of a type. Adapts logic from `pydantic._repr.display_as_type`."""
        obj = _resolve_enum_alias(_strip_annotated(obj))
        if _is_function(obj):
            # If function is locally defined use __name__ instead of __qualname__
            return obj.__name__ if '<locals>' in obj.__qualname__ else obj.__qualname__
        if obj is ...:
            return '...'
        if isinstance(obj, Representation):
            return repr(obj)
        if isinstance(obj, typing.ForwardRef) or typing_objects.is_typealiastype(obj):
            return str(obj)

        if not isinstance(obj, (_typing_base, _WithArgsTypes, type)):
            obj = obj.__class__

        origin = get_origin(obj)
        if is_union_origin(origin):
            return self._metavar_format_choices(list(map(self._metavar_format_recurse, self._get_modified_args(obj))))
        if typing_objects.is_literal(origin):
            return self._metavar_format_choices(list(map(str, self._get_modified_args(obj))))
        if _lenient_issubclass(obj, Enum):
            return self._metavar_format_choices(
                [_CliArg.get_kebab_case(name, self.cli_kebab_case == 'all') for name in obj.__members__]
            )
        if isinstance(obj, _WithArgsTypes):
            return self._metavar_format_choices(
                list(map(self._metavar_format_recurse, self._get_modified_args(obj))),
                obj_qualname=obj.__qualname__ if hasattr(obj, '__qualname__') else str(obj),
            )
        if obj is type(None):
            return self.cli_parse_none_str
        if _is_model_or_dataclass(obj):
            return (
                self._metavar_format_recurse(_get_model_fields(obj)['root'].annotation)
                if getattr(obj, '__pydantic_root_model__', False)
                else 'JSON'
            )
        if isinstance(obj, type):
            return obj.__qualname__
        return repr(obj).replace('typing.', '').replace('typing_extensions.', '')

    def _metavar_format(self, obj: Any) -> str:
        return self._metavar_format_recurse(obj).replace(', ', ',')

    def _root_env_prefixes(self) -> tuple[tuple[str, bool], ...]:
        if self._env_settings_source is None:
            return ()
        return ((self._env_settings_source.env_prefix, False),)

    def _nested_env_prefixes(self, env_var_names: tuple[str, ...]) -> tuple[tuple[str, bool], ...]:
        if self._env_settings_source is None or not self._env_settings_source.env_nested_delimiter:
            return ()
        return tuple(
            (f'{env_name}{self._env_settings_source.env_nested_delimiter}', True) for env_name in env_var_names
        )

    def _display_env_var_name(self, env_name: str) -> str:
        if self._env_settings_source is not None and not self._env_settings_source.case_sensitive:
            return env_name.upper()
        return env_name

    def _get_field_env_var_names(
        self,
        field_name: str,
        field_info: FieldInfo,
        env_prefixes: tuple[tuple[str, bool], ...],
        model_config: Mapping[str, Any],
    ) -> tuple[str, ...]:
        if (
            self._env_settings_source is None
            or self._is_field_suppressed(field_info)
            or _CliPositionalArg in field_info.metadata
            or _CliUnknownArgs in field_info.metadata
        ):
            return ()

        env_var_names: list[str] = []
        env_settings_source = copy.copy(self._env_settings_source)
        for env_prefix, force_env_prefix in env_prefixes:
            env_settings_source.env_prefix = env_prefix
            normalized_env_prefix = env_settings_source._apply_case_sensitive(env_prefix)
            for _, env_name, _ in env_settings_source._extract_field_info(field_info, field_name, model_config):
                if force_env_prefix and normalized_env_prefix and not env_name.startswith(normalized_env_prefix):
                    env_name = f'{normalized_env_prefix}{env_name}'
                display_env_name = self._display_env_var_name(env_name)
                if display_env_name and display_env_name not in env_var_names:
                    env_var_names.append(display_env_name)

        return tuple(env_var_names)

    def _help_format_env_vars(self, help_text: str, env_var_names: tuple[str, ...]) -> str:
        if not env_var_names:
            return help_text
        env_help = f'[env: {" | ".join(env_var_names)}]'
        return f'{help_text} {env_help}' if help_text else env_help

    def _add_env_var_names(self, dest: str, help_text: str, env_var_names: tuple[str, ...]) -> None:
        if env_var_names and help_text != CLI_SUPPRESS:
            self._env_var_names[dest] = env_var_names

    def _help_format(
        self,
        field_name: str,
        field_info: FieldInfo,
        model_default: Any,
        is_model_suppressed: bool,
        env_var_names: tuple[str, ...] = (),
    ) -> str:
        _help = field_info.description or ''
        if is_model_suppressed or self._is_field_suppressed(field_info):
            return CLI_SUPPRESS

        if field_info.is_required() and model_default in (PydanticUndefined, None):
            if _CliPositionalArg not in field_info.metadata:
                ifdef = 'ifdef: ' if model_default is None else ''
                _help += f' ({ifdef}required)' if _help else f'({ifdef}required)'
        else:
            default = f'(default: {self.cli_parse_none_str})'
            if _is_model_or_dataclass(type(model_default)):
                default = f'(default: {getattr(model_default, field_name)})'
            elif model_default not in (PydanticUndefined, None) and _is_function(model_default):
                default = f'(default factory: {self._metavar_format(model_default)})'
            elif field_info.default not in (PydanticUndefined, None):
                enum_name = _annotation_enum_val_to_name(field_info.annotation, field_info.default)
                default = f'(default: {field_info.default if enum_name is None else enum_name})'
            elif field_info.default_factory is not None:
                default = f'(default factory: {self._metavar_format(field_info.default_factory)})'

            if _CliToggleFlag not in field_info.metadata:
                _help += f' {default}' if _help else default
        _help = self._help_format_env_vars(_help, env_var_names)
        return self._help_escape(_help)

    def _help_escape(self, help_text: str) -> str:
        return help_text.replace('%', '%%') if issubclass(type(self._root_parser), ArgumentParser) else help_text

    def _description_escape(self, description: str | None) -> str | None:
        if issubclass(type(self._root_parser), ArgumentParser):
            return _escape_argparse_description(description)
        return description

    def _is_field_suppressed(self, field_info: FieldInfo) -> bool:
        _help = field_info.description or ''
        return _help == CLI_SUPPRESS or CLI_SUPPRESS in field_info.metadata

    def _update_alias_path_only_default(
        self, arg_name: str, value: Any, field_info: FieldInfo, alias_path_only_defaults: dict[str, Any]
    ) -> list[Any] | dict[str, Any]:
        alias_path: AliasPath = next(
            alias if isinstance(alias, AliasPath) else cast(AliasPath, alias.choices[0])
            for alias in (field_info.alias, field_info.validation_alias)
            if isinstance(alias, (AliasPath, AliasChoices))
        )

        alias_nested_paths: list[str] = alias_path.path[1:-1]  # type: ignore
        if not alias_nested_paths:
            alias_path_only_defaults.setdefault(arg_name, [])
            alias_default = alias_path_only_defaults[arg_name]
        else:
            alias_path_only_defaults.setdefault(arg_name, {})
            current_path = alias_path_only_defaults[arg_name]

            for nested_path in alias_nested_paths[:-1]:
                current_path.setdefault(nested_path, {})
                current_path = current_path[nested_path]
            current_path.setdefault(alias_nested_paths[-1], [])
            alias_default = current_path[alias_nested_paths[-1]]

        alias_path_index = cast(int, alias_path.path[-1])
        alias_default.extend([''] * max(alias_path_index + 1 - len(alias_default), 0))
        alias_default[alias_path_index] = value
        return alias_path_only_defaults[arg_name]

    def _serialize_value(
        self, value: Any, bytes_mode: Literal['utf8', 'base64', 'hex'], arg: _CliArg | None = None
    ) -> str:
        # Write enum members by value, and convert container items such as enum members,
        # dates or decimals to JSON-compatible values, so the CLI parser can read them back.
        if isinstance(value, Enum):
            # The parser resolves enum names before values and, in kebab-case mode,
            # rejects underscores even when a value matches the member's own name.
            if arg is not None and not arg.is_alias_path_only and isinstance(value.value, str):
                kebab = self.cli_kebab_case == 'all'
                name = value.value.replace('-', '_') if kebab else value.value
                member = _annotation_enum_name_to_val(arg.field_info.annotation, name)
                if member is not None and (member is not value or (kebab and '_' in value.value)):
                    return _CliArg.get_kebab_case(value.name, kebab)
            value = value.value
        if value is None:
            return self.cli_parse_none_str
        if isinstance(value, timedelta) and value < timedelta(0):
            # str() writes a negative duration as a negative day plus a positive time ('-1 day, 23:59:59'), but
            # pydantic applies a leading sign to the whole duration. Write the sign and the magnitude instead, always
            # with a day part, so the space keeps argparse from reading a positional value as a flag.
            magnitude = -value
            return f'-{magnitude.days} days, {magnitude - timedelta(days=magnitude.days)}'
        if isinstance(value, bytes):
            return self._to_jsonable(value, bytes_mode)
        if isinstance(value, (Mapping, Sequence, AbstractSet)) and not isinstance(value, (str, bytes, bytearray)):
            return json.dumps(self._to_jsonable(value, bytes_mode))
        return str(value)

    @staticmethod
    def _to_jsonable(value: Any, bytes_mode: Literal['utf8', 'base64', 'hex']) -> Any:
        try:
            return to_jsonable_python(value, bytes_mode=bytes_mode)
        except UnicodeDecodeError as e:
            raise SettingsError(
                f"cannot serialize bytes that are not valid UTF-8 with val_json_bytes='{bytes_mode}', "
                "set val_json_bytes to 'base64' or 'hex'"
            ) from e

    def _coerce_value_styles(
        self,
        model_default: Any,
        value: str | list[Any] | dict[str, Any],
        list_style: Literal['json', 'argparse', 'lazy'] = 'json',
        dict_style: Literal['json', 'env'] = 'json',
        is_no_decode: bool = False,
    ) -> list[str | list[Any] | dict[str, Any]]:
        values = [value]
        if isinstance(value, str):
            if not is_no_decode and isinstance(model_default, (list, dict)) and not model_default:
                return values
            if isinstance(model_default, list):
                list_values = json.loads(value)
                if not is_no_decode and not all(self._is_plain_list_item(item) for item in list_values):
                    # Keep the whole list as JSON when an item would not survive the requested style, e.g. nested
                    # lists or dicts (Python reprs, lost grouping) or text the parser would split, strip or decode.
                    # NoDecode values are passed through undecoded, so they keep the requested style.
                    return values
                if list_style == 'lazy':
                    values = [','.join(f'{v}' for v in list_values)]
                elif list_style == 'argparse':
                    values = [f'{v}' for v in list_values]
            elif isinstance(model_default, dict) and dict_style == 'env':
                values = [_env_style_dict_item(k, v) for k, v in json.loads(value).items()]
        return values

    def _is_plain_list_item(self, item: Any) -> bool:
        """Whether the CLI parser reads `item` back unchanged when it is written bare, as the argparse and lazy
        list styles do.

        The parser splits list values on commas and quotes, strips surrounding whitespace, parses values starting
        with `[` or `{` as JSON and reads `true`, `false`, `null` and `cli_parse_none_str` as JSON literals.
        """
        if isinstance(item, (dict, list)):
            return False
        if not isinstance(item, str):
            return True
        return (
            not any(char in item for char in ',"')
            and item == item.strip()
            and not item.startswith(('[', '{'))
            and item not in ('true', 'false', 'null', self.cli_parse_none_str)
        )

    @staticmethod
    def _flatten_serialized_args(
        serialized_args: dict[str, list[str]],
        positionals_first: bool,
    ) -> list[str]:
        known = (
            serialized_args['optional'] + serialized_args['positional']
            if not positionals_first
            else serialized_args['positional'] + serialized_args['optional']
        )
        # This level's unknown args are emitted before its subcommand tokens. Everything after a subcommand token
        # is parsed by that subcommand, so unknowns placed there would come back on the wrong field. That ordering
        # also keeps them after the known args of this level, so an unknown positional cannot be consumed as a known
        # one, and an end-of-options marker cannot swallow a known arg that follows it.
        return known + serialized_args['unknown'] + serialized_args['subcommand']

    def _serialize_optional_arg(
        self, arg: _CliArg, arg_name: str, value: str | list[Any] | dict[str, Any]
    ) -> list[str | list[Any] | dict[str, Any]]:
        if arg.kwargs.get('action') in (BooleanOptionalAction, 'store_true', 'store_false'):
            return [arg_name]
        if (
            arg.kwargs.get('nargs') not in ('*', '+')
            and isinstance(value, str)
            and (value == '--' or value.startswith(self.cli_flag_prefix_char))
        ):
            return [f'{arg_name}={value}']
        return [arg_name, value]

    @staticmethod
    def _nested_model_json(field_info: FieldInfo, model: Any) -> Any:
        """The value of a nested model field as JSON, if per-field flags can't represent it.

        Nested values are only written when they differ from the nested class defaults, but parsing starts from the
        field's own default (`None`, an instance or a factory). In that case the whole value is written as JSON, if it
        validates back to the same model (e.g. a field set through a validation-only `AliasPath` does not).
        """
        if field_info.default is PydanticUndefined and field_info.default_factory is None:
            return None
        if any(_CliUnknownArgs in field.metadata for field in _get_model_fields(type(model)).values()):
            # Unknown arguments are written separately, and their capture would overwrite them in the JSON.
            return None
        json_value = to_jsonable_python(model, by_alias=True)
        try:
            return json_value if TypeAdapter(type(model)).validate_python(json_value) == model else None
        except ValidationError:
            return None

    def _serialized_args(
        self,
        model: PydanticModel,
        list_style: Literal['json', 'argparse', 'lazy'] = 'json',
        dict_style: Literal['json', 'env'] = 'json',
        positionals_first: bool = False,
        _is_submodel: bool = False,
    ) -> dict[str, list[str]]:
        alias_path_only_defaults: dict[str, Any] = {}
        optional_args: list[str | list[Any] | dict[str, Any]] = []
        positional_args: list[str | list[Any] | dict[str, Any]] = []
        subcommand_args: list[str] = []
        unknown_args: list[str] = []
        model_cls = type(model) if _is_submodel else self.settings_cls
        # Each nested model validates its own bytes, independently of the root settings.
        bytes_mode = _get_model_config(model_cls).get('val_json_bytes', 'utf8')
        for field_name, field_info in _get_model_fields(model_cls).items():
            model_default = getattr(model, field_name)
            if field_info.default == model_default:
                continue
            if _CliSubCommand in field_info.metadata and model_default is None:
                continue
            if _CliUnknownArgs in field_info.metadata:
                # Unknown args are registered without option names or positional metadata, so there is no parser map
                # entry to serialize from. Replay the captured args verbatim in their own segment.
                unknown_args += model_default
                continue
            arg = next(iter(self._parser_map[field_info].values()))
            if arg.subcommand_dest:
                subcommand_args.append(arg.subcommand_alias(type(model_default)))
                sub_args = self._serialized_args(
                    model_default,
                    list_style=list_style,
                    dict_style=dict_style,
                    positionals_first=positionals_first,
                    _is_submodel=True,
                )
                # Everything after the subcommand token is parsed by the subcommand, so its unknown args stay in its
                # own segment instead of being lifted into this level's. That keeps each level's unknowns with the
                # level that captured them, which is what makes the round trip hold (#1048).
                subcommand_args += self._flatten_serialized_args(sub_args, positionals_first)
                continue
            if _is_model_or_dataclass(type(model_default)):
                json_value = self._nested_model_json(field_info, model_default)
                if json_value is not None:
                    optional_args += [arg.preferred_arg_name, json_value]
                    continue
                sub_args = self._serialized_args(
                    model_default,
                    list_style=list_style,
                    dict_style=dict_style,
                    positionals_first=positionals_first,
                    _is_submodel=True,
                )
                # A required nested model left at its class defaults has no flags, but must still be given.
                optional_args += sub_args['optional'] if any(sub_args.values()) else [arg.preferred_arg_name, '{}']
                positional_args += sub_args['positional']
                subcommand_args += sub_args['subcommand']
                unknown_args += sub_args['unknown']
                continue

            matched = re.match(r'(-*)(.+)', arg.preferred_arg_name)
            flag_chars, arg_name = matched.groups() if matched else ('', '')
            value: str | list[Any] | dict[str, Any] = self._serialize_value(model_default, bytes_mode, arg)

            if arg.is_alias_path_only:
                # For alias path only, we won't know the complete value until we've finished parsing the entire class. In
                # this case, insert value as a non-string reference pointing to the relevant alias_path_only_defaults
                # entry and convert into completed string value later.
                value = self._update_alias_path_only_default(arg_name, value, field_info, alias_path_only_defaults)

            if _CliPositionalArg in field_info.metadata:
                if isinstance(model_default, list) and (model_default or arg.is_no_decode):
                    positional_args += [self._serialize_value(value, bytes_mode) for value in model_default]
                else:
                    # Keep an empty list as '[]' so it is not dropped and replaced by the default when parsed.
                    positional_args.append(self._serialize_value(model_default, bytes_mode, arg))
                continue

            # Note: prepend 'no-' for boolean optional action flag if model_default value is False and flag is not a short option
            if arg.kwargs.get('action') == BooleanOptionalAction and model_default is False and flag_chars == '--':
                flag_chars += 'no-'

            for index, coerced_value in enumerate(
                self._coerce_value_styles(
                    model_default, value, list_style=list_style, dict_style=dict_style, is_no_decode=arg.is_no_decode
                )
            ):
                if index == 0 or arg.kwargs.get('nargs') not in ('*', '+'):
                    optional_args += self._serialize_optional_arg(arg, f'{flag_chars}{arg_name}', coerced_value)
                else:
                    optional_args.append(coerced_value)

        return {
            'optional': [json.dumps(value) if not isinstance(value, str) else value for value in optional_args],
            'positional': [json.dumps(value) if not isinstance(value, str) else value for value in positional_args],
            'subcommand': subcommand_args,
            'unknown': unknown_args,
        }

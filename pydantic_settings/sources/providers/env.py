from __future__ import annotations as _annotations

import copy
import json
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    cast,
    get_args,
    get_origin,
)

from pydantic import AliasChoices, AliasPath, ConfigDict, Json, PydanticUserError, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from typing_inspection import typing_objects
from typing_inspection.introspection import is_union_origin

from ...utils import _lenient_issubclass, deep_update
from ..base import PydanticBaseEnvSettingsSource, _get_discriminator, _get_discriminator_keys
from ..types import EnvNoneType, EnvPrefixTarget, FieldEnvVarNames
from ..utils import (
    InitState,
    _annotation_contains_types,
    _annotation_enum_name_to_val,
    _annotation_is_complex,
    _get_field_annotation_and_metadata,
    _get_model_config,
    _get_model_fields,
    _get_union_members,
    _is_model_or_dataclass,
    _literal_has_numeric_enum,
    _resolve_setting,
    _resolve_type_alias,
    _strip_annotated,
    _union_has_strict_types,
    _union_is_complex,
    _unwrap_union_member,
    _validate_by_alias_enabled,
    parse_env_vars,
)

if TYPE_CHECKING:
    from pydantic_settings.main import BaseSettings


def _environ_is_case_insensitive() -> bool:
    """Whether ``os.environ`` is the OS-backed, case-insensitive mapping (i.e. on Windows).

    When ``os.environ`` has been replaced (e.g. patched to a plain ``dict`` in tests), the
    requested case sensitivity is honored as-is.
    """
    return os.name == 'nt' and isinstance(os.environ, os._Environ)


class EnvSettingsSource(PydanticBaseEnvSettingsSource):
    """
    Source class for loading settings values from environment variables.
    """

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        case_sensitive: bool | None = None,
        env_prefix: str | None = None,
        env_prefix_target: EnvPrefixTarget | None = None,
        env_nested_delimiter: str | None = None,
        env_nested_max_split: int | None = None,
        env_ignore_empty: bool | None = None,
        env_parse_none_str: str | None = None,
        env_parse_enums: bool | None = None,
        _init_state: InitState | None = None,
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
        self.env_nested_delimiter = _resolve_setting(env_nested_delimiter, self.config, 'env_nested_delimiter')
        self.env_nested_max_split = _resolve_setting(env_nested_max_split, self.config, 'env_nested_max_split')
        self.maxsplit = (self.env_nested_max_split or 0) - 1
        self.env_prefix_len = len(self.env_prefix)

        self.env_vars = self._load_env_vars()

    def _load_env_vars(self) -> Mapping[str, str | None]:
        # On Windows, ``os.environ`` is case-insensitive: variable names are normalized to
        # upper-case and looked up regardless of case. Matching environment variables
        # case-sensitively is therefore impossible, so we fall back to case-insensitive
        # matching to avoid spurious "field required" errors (see #295). ``.env`` files do
        # preserve case and are handled by ``DotEnvSettingsSource``, which overrides this method.
        if self.case_sensitive and _environ_is_case_insensitive():
            self.case_sensitive = False
        return self._parse_env_vars(os.environ)

    def _parse_env_vars(self, env_vars: Mapping[str, str | None]) -> Mapping[str, str | None]:
        """Normalize the keys and values of `env_vars` according to this source's env settings."""
        return parse_env_vars(env_vars, self.case_sensitive, self.env_ignore_empty, self.env_parse_none_str)

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        """
        Gets the value for field from environment variables and a flag to determine whether value is complex.

        Args:
            field: The field.
            field_name: The field name.

        Returns:
            A tuple that contains the value (`None` if not found), key, and
                a flag to determine whether value is complex.
        """

        env_val: str | None = None
        # `field_key` and `value_is_complex` are deliberately read after the loop, so B007's
        # "unused loop variable" report doesn't apply here.
        for field_key, env_name, value_is_complex in self._extract_field_info(field, field_name):  # noqa: B007
            env_val = self.env_vars.get(env_name)
            if env_val is not None:
                break

        return env_val, field_key, value_is_complex

    def prepare_field_value(self, field_name: str, field: FieldInfo, value: Any, value_is_complex: bool) -> Any:
        """
        Prepare value for the field.

        * Extract value for nested field.
        * Deserialize value to python object for complex field.

        Args:
            field: The field.
            field_name: The field name.

        Returns:
            A tuple contains prepared value for the field.

        Raises:
            ValuesError: When There is an error in deserializing value for complex field.
        """
        is_complex, allow_parse_failure = self._field_is_complex(field)
        if self.env_parse_enums:
            enum_val = _annotation_enum_name_to_val(field.annotation, value)
            value = value if enum_val is None else enum_val

        if is_complex or value_is_complex:
            if isinstance(value, EnvNoneType):
                return value
            if value is None:
                # field is complex but no value found so far, try explode_env_vars
                env_val_built = self.explode_env_vars(field_name, field, self.env_vars)
                if env_val_built:
                    return env_val_built
            else:
                # field is complex and there's a value, decode that as JSON, then add explode_env_vars
                try:
                    value = self.decode_complex_value(field_name, field, value)
                except ValueError:
                    if not allow_parse_failure:
                        raise

                if self.env_parse_enums:
                    value = self._parse_enum_names(field.annotation, value)
                value = self._coerce_env_val_strict(field, value)

                if isinstance(value, dict):
                    return deep_update(value, self.explode_env_vars(field_name, field, self.env_vars))
                return value
        elif value is not None:
            # simplest case, field is not complex, we only need to add the value if it was found
            return self._coerce_env_val_strict(field, value)

        # No value resolved for this field; `None` tells the caller to skip it.
        return None

    @staticmethod
    def _parse_enum_names(annotation: Any, value: Any) -> Any:
        """
        Replace enum member names in a decoded value with the members, following `annotation` into containers.

        A string that is the name of a member of an enum in `annotation` becomes that member, e.g. `["kiwi"]` for
        `list[Fruit]` or `{"a": ["kiwi"]}` for `dict[str, list[Fruit]]`. Anything that does not match is returned
        unchanged.
        """

        def enum_name_to_val(annotation: Any, value: str) -> Any:
            enum_val = _annotation_enum_name_to_val(annotation, value)
            return value if enum_val is None else enum_val

        return EnvSettingsSource._convert_json_strings(annotation, value, enum_name_to_val, track_enum_changes=True)

    @staticmethod
    def _coerce_json_strings(annotation: Any, value: Any) -> Any:
        """
        Convert the strings in a decoded value to their type in `annotation`, as lax validation would.

        In strict mode, JSON numbers and booleans already have their type, but a string such as `"0.5"` for a
        `float` item is rejected. Such strings come from quoted JSON values and from the CLI, which passes every
        dict value and any list item that is not a JSON number (e.g. `.5` or `007`) as a string.
        """

        def lax_validate(annotation: Any, value: str) -> Any:
            try:
                return EnvSettingsSource._type_adapter(annotation).validate_python(value)
            except ValidationError:
                return value

        return EnvSettingsSource._convert_json_strings(annotation, value, lax_validate)

    @staticmethod
    def _convert_json_strings(
        annotation: Any, value: Any, convert: Callable[[Any, str], Any], *, track_enum_changes: bool = False
    ) -> Any:
        """
        Apply `convert(item_annotation, item)` to each string in a decoded value, following `annotation` into
        list items and dict keys and values, including nested ones. Anything else is returned unchanged.

        Containers whose items are all unchanged are returned as the same object. With `track_enum_changes`, a
        union branch counts as converted when its value is a different object rather than an unequal one, because
        a `str`-based enum member compares equal to its name when the name and value are the same.
        """
        if isinstance(value, Enum):
            # Already converted; a `str`-based member must not be converted again.
            return value
        if isinstance(value, str):
            return convert(annotation, value)
        annotation = _resolve_type_alias(annotation)
        origin = get_origin(annotation)
        args = get_args(annotation)
        if typing_objects.is_annotated(origin):
            return EnvSettingsSource._convert_json_strings(
                args[0], value, convert, track_enum_changes=track_enum_changes
            )
        if is_union_origin(origin):
            for arg in args:
                converted = EnvSettingsSource._convert_json_strings(
                    arg, value, convert, track_enum_changes=track_enum_changes
                )
                # Only pick a branch that the converted value fully matches, so e.g. `["kiwi", "free"]` for
                # `list[Fruit] | list[str]` is left alone instead of being half converted to enum members.
                changed = converted is not value if track_enum_changes else converted != value
                if changed and EnvSettingsSource._matches_annotation(arg, converted):
                    return converted
            return value
        if isinstance(value, list):
            if origin is tuple:
                if len(args) == 2 and args[1] is Ellipsis:
                    item_annotations = [args[0]] * len(value)
                elif len(args) == len(value):
                    item_annotations = list(args)
                else:
                    return value
            elif _lenient_issubclass(origin, (Sequence, set, frozenset)) and len(args) == 1:
                item_annotations = [args[0]] * len(value)
            else:
                return value
            converted_items = [
                EnvSettingsSource._convert_json_strings(
                    item_annotation, item, convert, track_enum_changes=track_enum_changes
                )
                for item_annotation, item in zip(item_annotations, value, strict=True)
            ]
            unchanged = all(new is old for new, old in zip(converted_items, value, strict=True))
            return value if unchanged else converted_items
        if isinstance(value, dict) and _lenient_issubclass(origin, Mapping) and len(args) == 2:
            converted_mapping = {}
            changed = False
            for key, item in value.items():
                new_key = EnvSettingsSource._convert_json_strings(
                    args[0], key, convert, track_enum_changes=track_enum_changes
                )
                new_item = EnvSettingsSource._convert_json_strings(
                    args[1], item, convert, track_enum_changes=track_enum_changes
                )
                converted_mapping[new_key] = new_item
                changed = changed or new_key is not key or new_item is not item
            return converted_mapping if changed else value
        return value

    @staticmethod
    def _matches_annotation(annotation: Any, value: Any, strict: bool = False) -> bool:
        try:
            EnvSettingsSource._type_adapter(annotation).validate_python(value, strict=True if strict else None)
        except ValidationError:
            return False
        return True

    @staticmethod
    def _type_adapter(annotation: Any) -> TypeAdapter[Any]:
        try:
            # The settings model already allows any arbitrary type in its fields, so only validation decides here.
            return TypeAdapter(annotation, config=ConfigDict(arbitrary_types_allowed=True))
        except PydanticUserError:
            # Models, dataclasses and TypedDicts carry their own config and reject one here.
            return TypeAdapter(annotation)

    def _matches_alias_path_head(self, field: FieldInfo | Any | None, key: str) -> bool:
        """
        Whether ``key`` matches the first element of a multi-part ``AliasPath`` on ``field``.

        When a nested field is aliased via e.g. ``AliasPath('path', 0)``, the env value found
        under ``path`` is a container that must be JSON-decoded before pydantic can navigate
        into it (see #670). This mirrors the complexity that ``_extract_field_info`` already
        reports for top-level ``AliasPath`` fields.

        Args:
            field: The field (or raw type) matched for ``key``.
            key: The (case-normalized) env name segment matched for the field.

        Returns:
            Whether ``key`` is the head of a multi-element ``AliasPath``.
        """
        if not isinstance(field, FieldInfo):
            return False
        v_alias = field.validation_alias
        paths: list[tuple[str | int, ...]] = []
        if isinstance(v_alias, AliasPath):
            paths.append(tuple(v_alias.path))
        elif isinstance(v_alias, AliasChoices):
            paths.extend(tuple(choice.path) for choice in v_alias.choices if isinstance(choice, AliasPath))
        for path in paths:
            head = path[0]
            if len(path) > 1 and isinstance(head, str) and self._alias_path_head_env_name(head) == key:
                return True
        return False

    def _alias_path_head_env_name(self, head: str) -> str:
        """The env name segment for an ``AliasPath`` head, as ``_extract_field_info`` would name it."""
        return self._apply_case_sensitive(head)

    def _field_is_complex(self, field: FieldInfo) -> tuple[bool, bool]:
        """
        Find out if a field is complex, and if so whether JSON errors should be ignored
        """
        annotation, metadata = _get_field_annotation_and_metadata(field)
        if self.field_is_complex(field):
            allow_parse_failure = False
        elif is_union_origin(get_origin(annotation)) and _union_is_complex(annotation, metadata, self._init_state):
            allow_parse_failure = True
        else:
            return False, False

        return True, allow_parse_failure

    def _raw_union_is_complex(self, annotation: Any) -> bool:
        """
        Find out if a raw type (e.g. a dict value type) is a union containing complex types.
        """
        union = _unwrap_union_member(_resolve_type_alias(annotation))
        return is_union_origin(get_origin(union)) and _union_is_complex(union, [], self._init_state)

    def _decode_union_value(self, field_name: str, field: FieldInfo, value: str) -> Any:
        """
        Decode a value whose raw type is a union containing complex types, e.g. `list[str] | str`.

        Only JSON arrays and objects are used, any other value is kept as the original string so that
        values like `123` or `true` still validate against the scalar members of the union.
        Decoding follows the `NoDecode`/`ForceDecode` metadata of the containing `field` and the
        `enable_decoding` config.
        """
        try:
            decoded = self.decode_complex_value(field_name, field, value)
        except ValueError:
            return value
        return decoded if isinstance(decoded, (list, dict)) else value

    # Default value of `case_sensitive` is `None`, because we don't want to break existing behavior.
    # We have to change the method to a non-static method and use
    # `self.case_sensitive` instead in V3.
    def next_field(
        self,
        field: FieldInfo | Any | None,
        key: str,
        case_sensitive: bool | None = None,
        _seen: tuple[Any, ...] = (),
    ) -> FieldInfo | None:
        """
        Find the field in a sub model by key(env name)

        By having the following models:

            ```py
            class SubSubModel(BaseSettings):
                dvals: Dict

            class SubModel(BaseSettings):
                vals: list[str]
                sub_sub_model: SubSubModel

            class Cfg(BaseSettings):
                sub_model: SubModel
            ```

        Then:
            next_field(sub_model, 'vals') Returns the `vals` field of `SubModel` class
            next_field(sub_model, 'sub_sub_model') Returns `sub_sub_model` field of `SubModel` class

        Args:
            field: The field.
            key: The key (env name).
            case_sensitive: Whether to search for key case sensitively.

        Returns:
            Field if it finds the next field otherwise `None`.
        """
        if not field:
            return None

        raw_annotation = field.annotation if isinstance(field, FieldInfo) else field
        # Stop on recursive aliases (`type R = list[R]`), which would otherwise be resolved forever.
        if raw_annotation in _seen:
            return None
        seen = (*_seen, raw_annotation)
        annotation = _strip_annotated(_resolve_type_alias(raw_annotation))
        if _lenient_issubclass(get_origin(annotation), dict):
            # get value type if it's a dict
            args = get_args(annotation)
            return args[-1] if args else None
        for type_ in get_args(annotation):
            type_has_key = self.next_field(type_, key, case_sensitive, seen)
            if type_has_key:
                return type_has_key
        if _is_model_or_dataclass(annotation):
            fields = _get_model_fields(annotation)
            model_config = _get_model_config(annotation)
            # `case_sensitive is None` is here to be compatible with the old behavior.
            # Has to be removed in V3.
            for field_name, f in fields.items():
                for _, env_name, _ in self._extract_field_info(f, field_name, model_config):
                    if case_sensitive is None or case_sensitive:
                        if field_name == key or env_name == key:
                            return f
                    elif field_name.lower() == key.lower() or env_name.lower() == key.lower():
                        return f
        return None

    def explode_env_vars(self, field_name: str, field: FieldInfo, env_vars: Mapping[str, str | None]) -> dict[str, Any]:  # noqa: C901
        """
        Process env_vars and extract the values of keys containing env_nested_delimiter into nested dictionaries.

        This is applied to a single field, hence filtering by env_var prefix.

        Args:
            field_name: The field name.
            field: The field.
            env_vars: Environment variables.

        Returns:
            A dictionary contains extracted values from nested env values.
        """
        if not self.env_nested_delimiter:
            return {}

        ann = field.annotation
        is_dict = ann is dict or _lenient_issubclass(get_origin(ann), dict)

        prefixes = [
            f'{env_name}{self.env_nested_delimiter}' for _, env_name, _ in self._extract_field_info(field, field_name)
        ]
        result: dict[str, Any] = {}
        for env_name, env_val in env_vars.items():
            try:
                prefix = next(prefix for prefix in prefixes if env_name.startswith(prefix))
            except StopIteration:
                continue
            # we remove the prefix before splitting in case the prefix has characters in common with the delimiter
            env_name_without_prefix = env_name[len(prefix) :]
            *keys, last_key = env_name_without_prefix.split(self.env_nested_delimiter, self.maxsplit)
            env_var = result
            target_field: FieldInfo | None = field
            # the closest field containing the target, its decoding settings apply to raw types
            parent_field = field
            # the env name prefix of the current level, where a discriminator's value is looked up
            level_prefix = prefix
            for key in keys:
                target_field = self.next_field(
                    self._discriminated_member(target_field, level_prefix, env_vars), key, self.case_sensitive
                )
                level_prefix += f'{key}{self.env_nested_delimiter}'
                if isinstance(target_field, FieldInfo):
                    parent_field = target_field
                if isinstance(env_var, dict):
                    env_var = env_var.setdefault(key, {})

            # get proper field with last_key
            target_field = self.next_field(
                self._discriminated_member(target_field, level_prefix, env_vars), last_key, self.case_sensitive
            )

            # check if env_val maps to a complex field and if so, parse the env_val
            if (target_field or is_dict) and env_val:
                if isinstance(target_field, FieldInfo):
                    is_complex, allow_json_failure = self._field_is_complex(target_field)
                    if not is_complex and self._matches_alias_path_head(target_field, last_key):
                        # The env value sits under an AliasPath head (e.g. AliasPath('path', 0));
                        # decode it so pydantic can navigate into the container (see #670).
                        is_complex, allow_json_failure = True, True
                    if self.env_parse_enums:
                        enum_val = _annotation_enum_name_to_val(target_field.annotation, env_val)
                        env_val = env_val if enum_val is None else enum_val
                elif target_field:
                    # target_field is a raw type (e.g. from dict value type annotation)
                    is_complex = _annotation_is_complex(target_field, [], self._init_state)
                    allow_json_failure = True
                    if not is_complex and self._raw_union_is_complex(target_field):
                        env_val = self._decode_union_value(last_key, parent_field, env_val)
                else:
                    # nested field type is dict
                    is_complex, allow_json_failure = True, True
                if is_complex:
                    try:
                        field_info = target_field if isinstance(target_field, FieldInfo) else None
                        env_val = self.decode_complex_value(last_key, field_info, env_val)  # type: ignore
                    except ValueError:
                        if not allow_json_failure:
                            raise
                if self.env_parse_enums:
                    target_annotation = target_field.annotation if isinstance(target_field, FieldInfo) else target_field
                    env_val = self._parse_enum_names(target_annotation, env_val)
            if isinstance(env_var, dict) and (
                last_key not in env_var or not isinstance(env_val, EnvNoneType) or env_var[last_key] == {}
            ):
                env_var[last_key] = self._coerce_env_val_strict(target_field, env_val)
        return result

    def _discriminated_member(
        self, field: FieldInfo | Any | None, level_prefix: str, env_vars: Mapping[str, str | None]
    ) -> FieldInfo | Any | None:
        """
        Get the member of a discriminated union field that the env var of its discriminator selects.

        `next_field` takes a key's field from the first union member that has it, so without this a value for
        another member would be decoded, enum-parsed and coerced for the first member's field type.

        Args:
            field: The field.
            level_prefix: The env name prefix of the field's own fields, e.g. `cache__`.
            env_vars: Environment variables.

        Returns:
            The selected member, or `field` unchanged if it isn't a discriminated union with a string
            discriminator or its discriminator env var doesn't select exactly one member.
        """
        if not isinstance(field, FieldInfo):
            return field
        discriminator = _get_discriminator(field)
        if not isinstance(discriminator, str):
            return field
        selected = []
        for member in _get_union_members(field.annotation):
            if not _is_model_or_dataclass(member):
                continue
            # pydantic requires each member to have the discriminator field, typed as a `Literal` of its tags.
            # An env value is a string, which pydantic only matches to a string tag.
            tag_annotation = _get_model_fields(member)[discriminator].annotation
            tags = [tag for tag in get_args(tag_annotation) if isinstance(tag, str)]
            keys = _get_discriminator_keys(member, discriminator)
            if any(env_vars.get(f'{level_prefix}{self._apply_case_sensitive(key)}') in tags for key in keys):
                selected.append(member)
        return selected[0] if len(selected) == 1 else field

    def _coerce_env_val_strict(self, field: FieldInfo | None, value: Any) -> Any:
        """
        Coerce environment string values based on field annotation if model config is `strict=True`
        or if the field annotation contains strict-annotated types (e.g. Optional[StrictBool]).

        Args:
            field: The field.
            value: The value to coerce.

        Returns:
            The coerced value if successful, otherwise the original value.
        """
        try:
            should_coerce = self.config.get('strict')
            if isinstance(field, FieldInfo):
                annotation, metadata = _get_field_annotation_and_metadata(field)
                if not should_coerce:
                    should_coerce = (
                        is_union_origin(get_origin(annotation)) and _union_has_strict_types(annotation)
                    ) or _literal_has_numeric_enum(annotation)
            if should_coerce and isinstance(value, (list, dict)) and isinstance(field, FieldInfo):
                # A decoded JSON value: only its strings need converting, and only if it is not valid as it is.
                if not self._matches_annotation(field.annotation, value, strict=True):
                    return self._coerce_json_strings(field.annotation, value)
            elif should_coerce and isinstance(value, str) and isinstance(field, FieldInfo):
                if value == self.env_parse_none_str:
                    return value
                has_json = any(isinstance(md, Json) for md in metadata)  # type: ignore[misc]
                if not has_json and not _annotation_contains_types(annotation, (Json,), is_instance=True):
                    try:
                        return TypeAdapter(cast('Any', field.annotation)).validate_python(value)
                    except ValidationError:
                        pass
                    # Try JSON decoding as fallback (e.g. 'true' -> True for StrictBool). This is done outside the
                    # `except` block so that the validation error above, which holds the input value, is not
                    # chained to an error raised here (e.g. a `RecursionError`) and shown despite `hide_input_in_errors`.
                    decoded = json.loads(value)
                    if not isinstance(decoded, str):
                        return TypeAdapter(cast('Any', field.annotation)).validate_python(decoded)
        except (ValidationError, json.JSONDecodeError, RecursionError):
            # Allow validation error to be raised at time of instantiation. `RecursionError`: a value nested too deeply
            # for `json.loads` is left as is, like any other value that isn't valid JSON.
            pass
        return value

    def get_env_var_names(self) -> list[FieldEnvVarNames]:
        """
        Lists the environment variable names read for each field of the settings class.

        What is listed:

        - the fields of a nested model, after the field holding it, when `env_nested_delimiter` is set
        - down to the depth `env_nested_max_split` allows
        - for a nested field, only the names the delimiter splits back into its path: one whose name or alias holds
          the delimiter is listed without them, unless `env_nested_max_split` stops the split before it
        - not the fields of a nested model under a name taken from an `AliasPath` of several steps
        - a model nested in itself once
        - not the fields of the models held by a `dict` or a `list`

        Returns:
            For each field:

            - its path from the settings class
            - the environment variable names read for it, in the order they are tried
            - the field itself
        """
        root_env_prefixes = ((self.env_prefix, False),)
        return list(self._iter_env_var_names((self.settings_cls,), (), root_env_prefixes, frozenset(), ()))

    def _iter_env_var_names(
        self,
        models: tuple[type[Any], ...],
        path: tuple[str, ...],
        env_prefixes: tuple[tuple[str, bool], ...],
        model_path: frozenset[type[Any]],
        key_paths: tuple[tuple[str, tuple[str, ...]], ...],
    ) -> Iterator[FieldEnvVarNames]:
        # `key_paths`: for the fields of a nested model, each env var name of the field holding it followed by the
        # delimiter, with the keys leading to that field from the field of the settings class.
        # The members of a union share their env var names: as in `next_field`, the first one having a field wins.
        listed_field_names: set[str] = set()
        for model in models:
            model_config = _get_model_config(model)
            nested_model_path = model_path | {model}
            for field_name, field in _get_model_fields(model).items():
                if field_name in listed_field_names:
                    continue
                listed_field_names.add(field_name)
                keys_by_env_var_name = {
                    env_name: keys
                    for env_name in self._resolve_field_env_var_names(field_name, field, env_prefixes, model_config)
                    if (keys := self._nested_keys(env_name, key_paths)) is not None
                }
                env_var_names = tuple(keys_by_env_var_name)
                field_path = (*path, field_name)
                yield FieldEnvVarNames(field_path, env_var_names, field)

                # What follows the name of a field of the settings class is split `env_nested_max_split - 1` times.
                if self.env_nested_max_split and len(field_path) > self.env_nested_max_split:
                    continue
                nested_models = tuple(
                    nested_model
                    for nested_model in self._get_nested_models(field)
                    if nested_model not in nested_model_path
                )
                # Under the head of a multi-part `AliasPath`, the path is followed in the decoded value, not in names.
                holding_env_var_names = tuple(
                    env_name
                    for env_name in env_var_names
                    if not self._is_alias_path_head_env_var(env_name, field, env_prefixes, model_config)
                )
                nested_env_prefixes = self._env_prefixes_under(holding_env_var_names)
                if nested_models and nested_env_prefixes:
                    nested_key_paths = tuple(
                        (self._apply_case_sensitive(env_prefix), keys_by_env_var_name[env_name])
                        for (env_prefix, _), env_name in zip(nested_env_prefixes, holding_env_var_names, strict=True)
                    )
                    yield from self._iter_env_var_names(
                        nested_models, field_path, nested_env_prefixes, nested_model_path, nested_key_paths
                    )

    def _is_alias_path_head_env_var(
        self,
        env_name: str,
        field: FieldInfo,
        env_prefixes: tuple[tuple[str, bool], ...],
        model_config: Mapping[str, Any],
    ) -> bool:
        """Whether the env var name of a field comes from the head of a multi-part `AliasPath`, prefixed or not."""
        if not _validate_by_alias_enabled(model_config):
            return False
        env_name = self._apply_case_sensitive(env_name)
        return any(
            self._matches_alias_path_head(field, env_name.removeprefix(prefix))
            for env_prefix, _ in env_prefixes
            for prefix in (self._apply_case_sensitive(env_prefix), '')
        )

    def _nested_keys(self, env_name: str, key_paths: tuple[tuple[str, tuple[str, ...]], ...]) -> tuple[str, ...] | None:
        """
        The keys `explode_env_vars` splits the env var name of a nested field into, under the field of the settings class.

        `None` when it splits the name otherwise: a name or an alias holding the delimiter is read as a path of its
        own. A field of the settings class has no keys.
        """
        if not key_paths:
            return ()
        assert self.env_nested_delimiter is not None  # `key_paths` are only built when it is set
        env_name = self._apply_case_sensitive(env_name)
        for env_prefix, keys in key_paths:
            if env_name.startswith(env_prefix):
                nested_keys = (*keys, env_name[len(env_prefix) :])
                nested_path = self.env_nested_delimiter.join(nested_keys)
                if nested_path.split(self.env_nested_delimiter, self.maxsplit) == list(nested_keys):
                    return nested_keys
        return None

    def _get_nested_models(self, field: FieldInfo) -> tuple[type[Any], ...]:
        """The models whose fields are read under `field` with `env_nested_delimiter`, a union's members included."""
        return tuple(
            member
            for member in _get_union_members(field.annotation)
            if _is_model_or_dataclass(member) and not getattr(member, '__pydantic_root_model__', False)
        )

    def _env_prefixes_under(self, env_var_names: tuple[str, ...]) -> tuple[tuple[str, bool], ...]:
        """The prefixes the env var names of a nested model's fields start with, one per name of the field holding it."""
        if not self.env_nested_delimiter:
            return ()
        return tuple((f'{env_name}{self.env_nested_delimiter}', True) for env_name in env_var_names)

    def _resolve_field_env_var_names(
        self,
        field_name: str,
        field: FieldInfo,
        env_prefixes: tuple[tuple[str, bool], ...],
        model_config: Mapping[str, Any],
    ) -> tuple[str, ...]:
        """
        The environment variable names read for a field, in the order they are tried.

        Args:
            field_name: The field name.
            field: The field.
            env_prefixes: The prefixes the names start with, each with whether an alias takes it too: the settings
                `env_prefix` for a field of the settings class, the names of the field holding the model otherwise.
            model_config: The config of the model owning the field.

        Returns:
            The names, upper-cased unless the source is case-sensitive, or lower-casing the result gives another name.
        """
        env_var_names: list[str] = []
        env_settings_source = copy.copy(self)
        for env_prefix, force_env_prefix in env_prefixes:
            # A forced prefix is added here to every name: left to `_extract_field_info`, it would reach the
            # names `env_prefix_target` selects only, and an alias starting with it would pass for prefixed.
            env_settings_source.env_prefix = '' if force_env_prefix else env_prefix
            normalized_env_prefix = env_settings_source._apply_case_sensitive(env_prefix)
            for _, env_name, _ in env_settings_source._extract_field_info(field, field_name, model_config):
                if force_env_prefix:
                    env_name = f'{normalized_env_prefix}{env_name}'
                # The reader lower-cases the names: an upper-cased one is listed only when that leads back to it.
                display_env_name = env_name.upper()
                if self.case_sensitive or display_env_name.lower() != env_name:
                    display_env_name = env_name
                if display_env_name and display_env_name not in env_var_names:
                    env_var_names.append(display_env_name)

        return tuple(env_var_names)

    def __repr__(self) -> str:
        return (
            f'{self.__class__.__name__}(env_nested_delimiter={self.env_nested_delimiter!r}, '
            f'env_prefix_len={self.env_prefix_len!r})'
        )


__all__ = ['EnvSettingsSource']

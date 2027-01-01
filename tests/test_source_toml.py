"""
Test pydantic_settings.TomlConfigSettingsSource.
"""

import importlib
import sys
import zipfile
from importlib.resources import files
from pathlib import Path

import pytest
from pydantic import AliasChoices, BaseModel, Field

from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)


def test_repr() -> None:
    source = TomlConfigSettingsSource(BaseSettings, Path('config.toml'))
    assert repr(source) == 'TomlConfigSettingsSource(toml_file=config.toml, toml_table_header=())'


@pytest.mark.parametrize('path_type', [str, Path])
@pytest.mark.parametrize('multiple_files', [False, True])
def test_toml_table_header_home_path(tmp_path, monkeypatch, path_type, multiple_files):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    (tmp_path / 'config.toml').write_text('[app]\nfoobar = "hello"\n', encoding='utf-8')
    path = path_type('~/config.toml')
    paths = [path_type('~/missing.toml'), path] if multiple_files else path

    class Settings(BaseSettings):
        foobar: str

    source = TomlConfigSettingsSource(Settings, toml_file=paths, toml_table_header=('app',))
    assert Settings.model_validate(source()).foobar == 'hello'


def test_toml_table_header_missing_from_home_file(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    (tmp_path / 'config.toml').write_text('foobar = "hello"\n', encoding='utf-8')

    with pytest.raises(KeyError, match='toml_table_header key "app" not found'):
        TomlConfigSettingsSource(BaseSettings, toml_file='~/config.toml', toml_table_header=('app',))


@pytest.mark.parametrize('home_path', [False, True])
@pytest.mark.parametrize('multiple_files', [False, True])
def test_toml_table_header_ignores_directories(tmp_path, monkeypatch, home_path, multiple_files):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    (tmp_path / 'config.toml').mkdir()
    path = '~/config.toml' if home_path else tmp_path / 'config.toml'
    paths = [path, tmp_path / 'missing.toml'] if multiple_files else path

    class Settings(BaseSettings):
        foobar: str = 'default'

    source = TomlConfigSettingsSource(Settings, toml_file=paths, toml_table_header=('app',))
    assert source() == {}
    assert Settings.model_validate(source()).foobar == 'default'


def test_toml_file(tmp_path):
    p = tmp_path / '.env'
    p.write_text(
        """
    foobar = "Hello"

    [nested]
    nested_field = "world!"
    """
    )

    class Nested(BaseModel):
        nested_field: str

    class Settings(BaseSettings):
        foobar: str
        nested: Nested
        model_config = SettingsConfigDict(toml_file=p)

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    s = Settings()
    assert s.foobar == 'Hello'
    assert s.nested.nested_field == 'world!'


def test_toml_no_file():
    class Settings(BaseSettings):
        model_config = SettingsConfigDict(toml_file=None)

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    s = Settings()
    assert s.model_dump() == {}


def test_toml_file_missing(tmp_path):
    p = tmp_path / 'does-not-exist.toml'

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(toml_file=p)

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    s = Settings()
    assert s.model_dump() == {}


def test_multiple_file_toml(tmp_path):
    p1 = tmp_path / '.env.toml1'
    p2 = tmp_path / '.env.toml2'
    p1.write_text(
        """
    toml1=1
    """
    )
    p2.write_text(
        """
    toml2=2
    """
    )

    class Settings(BaseSettings):
        toml1: int
        toml2: int

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls, toml_file=[p1, p2]),)

    s = Settings()
    assert s.model_dump() == {'toml1': 1, 'toml2': 2}


@pytest.mark.parametrize('deep_merge', [False, True])
def test_multiple_file_toml_merge(tmp_path, deep_merge):
    p1 = tmp_path / '.env.toml1'
    p2 = tmp_path / '.env.toml2'
    p1.write_text(
        """
    hello = "world"

    [nested]
    foo=1
    bar=2
    """
    )
    p2.write_text(
        """
    [nested]
    foo=3
    """
    )

    class Nested(BaseModel):
        foo: int
        bar: int = 0

    class Settings(BaseSettings):
        hello: str
        nested: Nested

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls, toml_file=[p1, p2], deep_merge=deep_merge),)

    s = Settings()
    assert s.model_dump() == {'hello': 'world', 'nested': {'foo': 3, 'bar': 2 if deep_merge else 0}}


def test_toml_table_header(tmp_path):
    p = tmp_path / 'test.toml'
    p.write_text(
        """
    [app]
    hello = "world"
    """
    )

    class Settings(BaseSettings):
        hello: str

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls, toml_file=p, toml_table_header=('app',)),)

    s = Settings()
    assert s.model_dump() == {'hello': 'world'}


def test_toml_table_header_from_model_config(tmp_path):
    p = tmp_path / 'test.toml'
    p.write_text(
        """
    [app]
    hello = "world"
    """
    )

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(toml_file=p, toml_table_header=('app',))

        hello: str

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    s = Settings()
    assert s.model_dump() == {'hello': 'world'}


@pytest.mark.parametrize('table_header, expected', [((), 'root'), (('app',), 'nested'), (None, 'nested')])
def test_toml_table_header_override(tmp_path, table_header, expected):
    p = tmp_path / 'test.toml'
    p.write_text('hello = "root"\n[app]\nhello = "nested"\n')

    class Settings(BaseSettings):
        hello: str
        model_config = SettingsConfigDict(toml_file=p, toml_table_header=('app',), extra='ignore')

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls, toml_table_header=table_header),)

    assert Settings().hello == expected


def test_toml_table_header_no_header(tmp_path):
    """If a toml file is read, but the configured table header is missing from the result, raise an error"""
    p = tmp_path / 'test.toml'
    p.write_text(
        """
    [other]
    hello = "world"
    """
    )

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(toml_file=p, toml_table_header=('app',))

        hello: str

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    with pytest.raises(KeyError, match=r'toml_table_header key "app" not found in .*'):
        Settings()


def test_toml_table_header_no_file():
    """If a table header is configured, but the toml file is unset, no error should be raised."""

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(toml_file=None, toml_table_header=('app',))

        hello: str = 'world'

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    s = Settings()
    assert s.model_dump() == {'hello': 'world'}


def test_toml_table_header_file_missing(tmp_path):
    """If a table header is configured, but the configured toml file is missing, no error should be raised."""
    p = tmp_path / 'does-not-exist.toml'

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(toml_file=p, toml_table_header=('app',))

        hello: str = 'world'

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    s = Settings()
    assert s.model_dump() == {'hello': 'world'}


def test_toml_table_header_file_multiple(tmp_path):
    """If multiple files are configured and at least one is available, the table header extraction should work"""
    p1 = tmp_path / 'test.toml'
    p1.write_text(
        """
    [app]
    hello = "world"
    """
    )
    p2 = tmp_path / 'does-not-exist.toml'

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(toml_file=[p1, p2], toml_table_header=('app',))

        hello: str

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    s = Settings()
    assert s.model_dump() == {'hello': 'world'}


def test_toml_table_header_file_multiple_no_header(tmp_path):
    """When multiple files are configured and at least one is available, if the configured table header is missing from the result, an error should be raised"""
    p1 = tmp_path / 'test.toml'
    p1.write_text(
        """
    [other]
    hello = "world"
    """
    )
    p2 = tmp_path / 'does-not-exist.toml'

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(toml_file=[p1, p2], toml_table_header=('app',))

        hello: str

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    with pytest.raises(KeyError, match=r'toml_table_header key "app" not found in .*'):
        Settings()


def test_toml_table_header_file_multiple_no_files(tmp_path):
    """When multiple files are configured but none are available, if the configured table header is missing from the result, no error should be raised"""
    p1 = tmp_path / 'does-not-exist.toml'
    p2 = tmp_path / 'also-does-not-exist.toml'

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(toml_file=[p1, p2], toml_table_header=('app',))

        hello: str = 'world'

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls),)

    s = Settings()
    assert s.model_dump() == {'hello': 'world'}


@pytest.fixture
def zip_traversable(tmp_path):
    """Factory returning a genuine non-Path ``Traversable`` pointing at a resource inside a zip/wheel."""
    created: list[str] = []

    def _make(pkg_name: str, filename: str, content: str):
        zip_path = tmp_path / f'{pkg_name}.zip'
        with zipfile.ZipFile(zip_path, 'w') as zf:
            zf.writestr(f'{pkg_name}/__init__.py', '')
            zf.writestr(f'{pkg_name}/{filename}', content)
        sys.path.insert(0, str(zip_path))
        importlib.invalidate_caches()
        created.append(pkg_name)
        trav = files(pkg_name).joinpath(filename)
        # Sanity check: a zip-packaged resource is not a filesystem ``Path``.
        assert not isinstance(trav, Path)
        return trav

    yield _make

    for pkg_name in created:
        sys.modules.pop(pkg_name, None)
        zip_str = str(tmp_path / f'{pkg_name}.zip')
        if zip_str in sys.path:
            sys.path.remove(zip_str)
    importlib.invalidate_caches()


def test_toml_file_traversable(zip_traversable):
    """A packaged resource passed as a non-Path ``Traversable`` (e.g. from inside a zip/wheel) should load. See #299."""
    trav = zip_traversable('toml_trav_pkg', 'defaults.toml', 'foobar = "Hello"\n')

    class Settings(BaseSettings):
        foobar: str

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls, toml_file=trav),)

    assert Settings().model_dump() == {'foobar': 'Hello'}


def test_toml_table_header_traversable(zip_traversable):
    """``toml_table_header`` relies on ``_any_file_exists``, which must handle a non-Path ``Traversable``. See #299."""
    trav = zip_traversable('toml_trav_header_pkg', 'defaults.toml', '[app]\nfoobar = "Hello"\n')

    class Settings(BaseSettings):
        foobar: str

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls, toml_file=trav, toml_table_header=('app',)),)

    assert Settings().model_dump() == {'foobar': 'Hello'}


@pytest.mark.parametrize(
    'contents,expected',
    [('TIMEOUT = 30\n', (30, 30)), ('READ_TIMEOUT = 10\nTIMEOUT = 30\n', (10, 30))],
)
def test_toml_shared_alias_choices_fallback(tmp_path: Path, contents: str, expected: tuple[int, int]) -> None:
    p = tmp_path / 'config.toml'
    p.write_text(contents)

    class Settings(BaseSettings):
        read_timeout: int = Field(validation_alias=AliasChoices('READ_TIMEOUT', 'TIMEOUT'))
        write_timeout: int = Field(validation_alias=AliasChoices('WRITE_TIMEOUT', 'TIMEOUT'))

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (TomlConfigSettingsSource(settings_cls, toml_file=p),)

    settings = Settings()
    assert (settings.read_timeout, settings.write_timeout) == expected


@pytest.mark.parametrize(
    'toml_content, match',
    [
        ('tool = "my-app"\n', r'cannot be traversed'),
        ('tool = ["app"]\n', r'cannot be traversed'),
        ('tool = 42\n', r'cannot be traversed'),
        ('[tool]\napp = "scalar"\n', r'must be a mapping, got str'),
        ('[tool]\napp = [1, 2]\n', r'must be a mapping, got list'),
    ],
)
def test_toml_table_header_non_mapping(tmp_path: Path, toml_content: str, match: str) -> None:
    toml_file = tmp_path / 'config.toml'
    toml_file.write_text(toml_content, encoding='utf-8')

    with pytest.raises(TypeError, match=match):
        TomlConfigSettingsSource(BaseSettings, toml_file=toml_file, toml_table_header=('tool', 'app'))

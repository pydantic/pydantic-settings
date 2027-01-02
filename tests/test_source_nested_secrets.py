from enum import StrEnum
from os import sep
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import BaseModel, Field

from pydantic_settings import (
    BaseSettings,
    NestedSecretsSettingsSource,
    SecretsSettingsSource,
    SettingsConfigDict,
    SettingsError,
)
from pydantic_settings.sources.providers import env as env_provider
from pydantic_settings.sources.providers import nested_secrets
from pydantic_settings.sources.providers.nested_secrets import SECRETS_DIR_MAX_SIZE


class DbSettings(BaseModel):
    user: str
    passwd: str | None = None


class AppSettings(BaseSettings):
    app_key: str | None = None
    db: DbSettings

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        return (
            init_settings,
            env_settings,
            NestedSecretsSettingsSource(file_secret_settings),
        )


class SampleEnum(StrEnum):
    TEST = 'test'


def test_repr(tmp_path):
    class Settings(BaseSettings):
        model_config = SettingsConfigDict(
            secrets_dir=tmp_path,
        )

    src = NestedSecretsSettingsSource(SecretsSettingsSource(Settings))
    assert f'{src!r}'.startswith(f'{src.__class__.__name__}(')


def test_source_off(env, tmp_files):
    env.set('DB__USER', 'user')
    tmp_files.write(
        {
            'app_key': 'secret1',
            'db__passwd': 'secret2',
        }
    )

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            env_nested_delimiter='__',
        )

    assert Settings().model_dump() == {
        'app_key': None,
        'db': {'user': 'user', 'passwd': None},
    }


def test_delimited_name(env, tmp_files):
    env.set('DB__USER', 'user')
    tmp_files.write(
        {
            'app_key': 'secret1',
            'db___passwd': 'secret2',
        }
    )

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            env_nested_delimiter='__',
            secrets_dir=tmp_files.basedir,
            secrets_nested_delimiter='___',
        )

    assert Settings().model_dump() == {
        'app_key': 'secret1',
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


def test_secrets_dir_as_arg(env, tmp_files):
    env.set('DB__USER', 'user')
    tmp_files.write(
        {
            'app_key': 'secret1',
            'db__passwd': 'secret2',
        }
    )

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            env_nested_delimiter='__',
            secrets_nested_delimiter='__',
        )

    assert Settings(_secrets_dir=tmp_files.basedir).model_dump() == {
        'app_key': 'secret1',
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


@pytest.mark.parametrize('wrap_source', [False, True], ids=['settings-class', 'wrapped-source'])
@pytest.mark.parametrize(
    'make_secrets_dir,expected',
    [
        (lambda base: base / 'explicit', 'explicit'),
        (lambda base: str(base / 'explicit'), 'explicit'),
        (lambda base: [base / 'explicit', base / 'last'], 'last'),
        (lambda base: [], 'default'),
    ],
    ids=['path', 'string', 'list', 'empty'],
)
def test_nested_secrets_explicit_directory_precedence(tmp_path, wrap_source, make_secrets_dir, expected):
    for name in ('config', 'explicit', 'last'):
        (tmp_path / name).mkdir()
        (tmp_path / name / 'value').write_text(name)
    secrets_dir = make_secrets_dir(tmp_path)

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(secrets_dir=tmp_path / 'config')
        value: str = 'default'

        @classmethod
        def settings_customise_sources(
            cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
        ):
            source = file_secret_settings if wrap_source else settings_cls
            return (NestedSecretsSettingsSource(source, secrets_dir=secrets_dir),)

    assert Settings().value == expected


@pytest.mark.parametrize('explicit_wrapper', [False, True])
@pytest.mark.parametrize('runtime_override', [False, True])
def test_nested_secrets_directory_wrapper_and_runtime_precedence(tmp_path, explicit_wrapper, runtime_override):
    directories = [tmp_path / name for name in ('config', 'wrapper', 'runtime')]
    for directory in directories:
        directory.mkdir()
        (directory / 'value').write_text(directory.name)
    configured, wrapper, runtime = directories

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(secrets_dir=configured)
        value: str

        @classmethod
        def settings_customise_sources(
            cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
        ):
            return (
                NestedSecretsSettingsSource(file_secret_settings, secrets_dir=wrapper if explicit_wrapper else None),
            )

    settings = Settings(_secrets_dir=runtime if runtime_override else None)
    assert settings.value == ('wrapper' if explicit_wrapper else 'runtime' if runtime_override else 'config')


def test_secrets_dir_as_non_path_pathlike(env, tmp_files):
    class SecretsDir:
        """An `os.PathLike` that is neither a `Path` nor iterable."""

        def __init__(self, path: Path) -> None:
            self._path = path

        def __fspath__(self) -> str:
            return str(self._path)

    env.set('DB__USER', 'user')
    tmp_files.write(
        {
            'app_key': 'secret1',
            'db__passwd': 'secret2',
        }
    )

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            env_nested_delimiter='__',
            secrets_dir=SecretsDir(tmp_files.basedir),
            secrets_nested_delimiter='__',
        )

    assert Settings().model_dump() == {
        'app_key': 'secret1',
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


@pytest.mark.parametrize(
    'conf,secrets',
    (
        (
            {'secrets_nested_delimiter': '___', 'secrets_prefix': 'prefix_'},
            {'prefix_app_key': 'secret1', 'prefix_db___passwd': 'secret2'},
        ),
        (
            {'secrets_nested_subdir': True, 'secrets_prefix': 'prefix_'},
            {'prefix_app_key': 'secret1', 'prefix_db/passwd': 'secret2'},
        ),
        (
            {'secrets_nested_subdir': True, 'secrets_prefix': f'dir1{sep}dir2{sep}'},
            {'dir1/dir2/app_key': 'secret1', 'dir1/dir2/db/passwd': 'secret2'},
        ),
    ),
)
def test_prefix(conf: SettingsConfigDict, secrets, env, tmp_files):
    env.set('DB__USER', 'user')
    tmp_files.write(secrets)

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            env_nested_delimiter='__',
            secrets_dir=tmp_files.basedir,
            **conf,
        )

    assert Settings().model_dump() == {
        'app_key': 'secret1',
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


class LlmSettings(BaseModel):
    llm_provider: str | None = None


class RuntimeOptionsSettings(BaseSettings):
    port: str | None = None
    host: str | None = Field(None, validation_alias='HostAlias')
    generation: LlmSettings | None = None

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        return (NestedSecretsSettingsSource(file_secret_settings),)


@pytest.mark.parametrize(
    'conf,init_kwargs,secrets,expected',
    (
        (
            {'env_prefix': 'DB_'},
            {'_env_prefix': 'ADMIN_DB_'},
            {'DB_port': 'class-prefix', 'ADMIN_DB_port': 'runtime-prefix'},
            {'port': 'runtime-prefix', 'host': None, 'generation': None},
        ),
        (
            {'env_prefix': 'DB_', 'env_prefix_target': 'variable'},
            {'_env_prefix_target': 'all'},
            {'HostAlias': 'unprefixed', 'DB_HostAlias': 'prefixed'},
            {'port': None, 'host': 'prefixed', 'generation': None},
        ),
        (
            {},
            {'_case_sensitive': True},
            {'hostalias': 'wrong-case'},
            {'port': None, 'host': None, 'generation': None},
        ),
        (
            {},
            {'_env_nested_delimiter': '__'},
            {'generation__llm_provider': 'nested'},
            {'port': None, 'host': None, 'generation': {'llm_provider': 'nested'}},
        ),
        (
            {'env_nested_delimiter': '_'},
            {'_env_nested_max_split': 1},
            {'generation_llm_provider': 'split-once'},
            {'port': None, 'host': None, 'generation': {'llm_provider': 'split-once'}},
        ),
    ),
)
def test_runtime_options_of_wrapped_source_are_used(conf, init_kwargs, secrets, expected, tmp_files):
    """Options passed at instantiation reach the wrapped source, and take precedence over model_config."""
    tmp_files.write(secrets)

    class Settings(RuntimeOptionsSettings):
        model_config = SettingsConfigDict(secrets_dir=tmp_files.basedir, **conf)

    assert Settings(**init_kwargs).model_dump() == expected


def test_subdir(env, tmp_files):
    env.set('DB__USER', 'user')
    tmp_files.write(
        {
            'app_key': 'secret1',
            'db/passwd': 'secret2',  # file in subdir
        }
    )

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            secrets_dir=tmp_files.basedir,
            env_nested_delimiter='__',
            secrets_nested_subdir=True,
        )

    assert Settings().model_dump() == {
        'app_key': 'secret1',
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


@pytest.mark.parametrize(
    ('conf', 'init_kwargs'),
    [
        ({'env_nested_max_split': 1}, {}),
        ({}, {'_env_nested_max_split': 1}),
    ],
    ids=['model-config', 'init-kwarg'],
)
def test_subdir_ignores_env_nested_max_split(conf, init_kwargs, tmp_files):
    """The limit is for delimiters in env names: a secret in a deeper directory must not be dropped."""

    class Pool(BaseModel):
        size: int = 0

    class Db(BaseModel):
        user_name: str = ''
        pool: Pool = Pool()

    class Settings(BaseSettings):
        db: Db = Db()

        model_config = SettingsConfigDict(
            secrets_dir=tmp_files.basedir, secrets_nested_subdir=True, env_nested_delimiter='_', **conf
        )

        @classmethod
        def settings_customise_sources(
            cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
        ):
            return (NestedSecretsSettingsSource(file_secret_settings),)

    tmp_files.write({'db/user_name': 'admin', 'db/pool/size': '5'})

    assert Settings(**init_kwargs).model_dump() == {'db': {'user_name': 'admin', 'pool': {'size': 5}}}


def test_symlink_subdir(env, tmp_files):
    env.set('DB__USER', 'user')
    # fmt: off
    tmp_files.write({
        'app_key': 'secret1',
        'db_random/passwd': 'secret2',  # file in subdir that is not directly referenced in our settings
    })
    tmp_files.basedir.joinpath('db').symlink_to(tmp_files.basedir.joinpath('db_random'))
    # fmt: on

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            secrets_dir=tmp_files.basedir,
            env_nested_delimiter='__',
            secrets_nested_subdir=True,
        )

    assert Settings().model_dump() == {
        'app_key': 'secret1',
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


def test_symlink_dir_escaping_secrets_dir_is_ignored(env, tmp_path):
    """Regression test for GHSA-4xgf-cpjx-pc3j.

    A directory entry inside ``secrets_dir`` that is a symbolic link to a directory
    *outside* of ``secrets_dir`` must not be followed: its files must not leak into
    settings values.
    """
    env.set('DB__USER', 'user')

    secrets_dir = tmp_path / 'secrets'
    secrets_dir.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    outside.joinpath('passwd').write_text('leaked-secret')

    # secrets/db -> ../outside (escapes secrets_dir)
    secrets_dir.joinpath('db').symlink_to(outside)

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            secrets_dir=secrets_dir,
            env_nested_delimiter='__',
            secrets_nested_subdir=True,
        )

    # the out-of-tree file is not read; passwd keeps its default
    assert Settings().model_dump() == {
        'app_key': None,
        'db': {'user': 'user', 'passwd': None},
    }


def test_symlink_file_escaping_secrets_dir_is_ignored(env, tmp_path):
    """Regression test for GHSA-4xgf-cpjx-pc3j (file-level symlink variant)."""
    env.set('DB__USER', 'user')

    secrets_dir = tmp_path / 'secrets'
    (secrets_dir / 'db').mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    outside.joinpath('passwd').write_text('leaked-secret')

    # secrets/db/passwd -> ../../outside/passwd (escapes secrets_dir)
    secrets_dir.joinpath('db', 'passwd').symlink_to(outside / 'passwd')

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            secrets_dir=secrets_dir,
            env_nested_delimiter='__',
            secrets_nested_subdir=True,
        )

    assert Settings().model_dump() == {
        'app_key': None,
        'db': {'user': 'user', 'passwd': None},
    }


def test_symlink_escape_does_not_bypass_max_size(env, tmp_path):
    """Regression test for GHSA-4xgf-cpjx-pc3j (size-limit bypass).

    The ``secrets_dir_max_size`` accounting must see the same files as the loader.
    An out-of-tree file reached through a symlink previously counted as 0 bytes in
    the size check (``Path.glob``) while still being read by the loader
    (``glob.iglob(recursive=True)``). After the fix it is excluded from both, so the
    large out-of-tree file neither trips the size cap nor leaks into settings.
    """
    env.set('DB__USER', 'user')

    secrets_dir = tmp_path / 'secrets'
    secrets_dir.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    # 512 bytes, well above the 100 byte cap below
    outside.joinpath('passwd').write_text('S' * 512)
    secrets_dir.joinpath('db').symlink_to(outside)

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            secrets_dir=secrets_dir,
            env_nested_delimiter='__',
            secrets_nested_subdir=True,
            secrets_dir_max_size=100,
        )

    # No SettingsError, and the out-of-tree payload is not loaded.
    assert Settings().model_dump() == {
        'app_key': None,
        'db': {'user': 'user', 'passwd': None},
    }


def test_cyclic_symlink_does_not_inflate_size(env, tmp_path):
    """Regression test for GHSA-4xgf-cpjx-pc3j (resource-consumption / CWE-400).

    A cyclic (or repeated) symlink inside ``secrets_dir`` must not cause the
    directory walk to loop. Otherwise a single small file gets visited many times,
    inflating the ``secrets_dir_max_size`` accounting (and the number of loaded
    secrets). A link back to a directory being walked must not be followed.
    """
    env.set('DB__USER', 'user')

    secrets_dir = tmp_path / 'secrets'
    (secrets_dir / 'db').mkdir(parents=True)
    secrets_dir.joinpath('db', 'passwd').write_text('secret2')
    # secrets/db/loop -> secrets (cycle): a naive recursive glob would revisit
    # passwd dozens of times.
    secrets_dir.joinpath('db', 'loop').symlink_to(secrets_dir)

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            secrets_dir=secrets_dir,
            env_nested_delimiter='__',
            secrets_nested_subdir=True,
            # passwd is 7 bytes; with the cycle un-guarded the walk would count it
            # many times and exceed this cap.
            secrets_dir_max_size=50,
        )

    # The walk terminates, counts passwd once, and loads it exactly once.
    assert Settings().model_dump() == {
        'app_key': None,
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


def test_file_grown_after_size_check_exceeds_max_size(env, tmp_path, monkeypatch):
    """The size limit is enforced on the bytes read, not only on the sizes measured beforehand."""
    env.set('DB__USER', 'user')
    tmp_path.joinpath('app_key').write_text('small')
    real_validate = NestedSecretsSettingsSource.validate_secrets_path

    def validate_then_grow(self, path):
        real_validate(self, path)
        # the file grows between the size check and the load
        tmp_path.joinpath('app_key').write_text('S' * 512)

    monkeypatch.setattr(NestedSecretsSettingsSource, 'validate_secrets_path', validate_then_grow)

    class Settings(AppSettings):
        model_config = SettingsConfigDict(secrets_dir=tmp_path, secrets_dir_max_size=100)

    with pytest.raises(SettingsError, match='secrets_dir size is above 100 bytes'):
        Settings()


def test_symlinked_dir_escaping_secrets_dir_is_not_walked(tmp_path):
    """A symlinked directory pointing outside ``secrets_dir`` must not be traversed.

    Even though out-of-tree files are filtered out, descending into the external
    tree wastes I/O and contradicts the intent of not following symlinks outside
    ``secrets_dir`` (potential DoS via a large external tree). The walk must not
    ``iterdir`` anything outside of ``secrets_dir``.
    """
    secrets_dir = tmp_path / 'secrets'
    secrets_dir.mkdir()
    secrets_dir.joinpath('legit').write_text('ok')

    external = tmp_path / 'external'
    (external / 'deep').mkdir(parents=True)
    external.joinpath('deep', 'passwd').write_text('leaked')
    secrets_dir.joinpath('link').symlink_to(external)

    resolved_secrets = secrets_dir.resolve()
    walked: list[Path] = []
    original_iterdir = Path.iterdir

    def tracking_iterdir(self):
        walked.append(self.resolve())
        return original_iterdir(self)

    with patch.object(Path, 'iterdir', tracking_iterdir):
        files = list(NestedSecretsSettingsSource._iter_secret_files(resolved_secrets))

    # only the in-tree file is yielded, and nothing outside secrets_dir is walked
    assert [f.name for f, _ in files] == ['legit']
    assert all(d == resolved_secrets or resolved_secrets in d.parents for d in walked), walked


def _link_sorting_after_target(basedir: Path) -> None:
    basedir.joinpath('a_random').mkdir()
    basedir.joinpath('a_random', 'passwd').write_text('secret2')
    basedir.joinpath('db').symlink_to('a_random', target_is_directory=True)


def _kubernetes_volume(basedir: Path) -> None:
    # what the kubelet writes: ..<timestamp>/db/passwd, ..data -> ..<timestamp>, db -> ..data/db
    basedir.joinpath('..2026_10_16_00_00_00.123', 'db').mkdir(parents=True)
    basedir.joinpath('..2026_10_16_00_00_00.123', 'db', 'passwd').write_text('secret2')
    # Windows needs to be told these are directory links, the chained target is not detected as one
    basedir.joinpath('..data').symlink_to('..2026_10_16_00_00_00.123', target_is_directory=True)
    basedir.joinpath('db').symlink_to(Path('..data', 'db'), target_is_directory=True)


@pytest.mark.parametrize('build', [_link_sorting_after_target, _kubernetes_volume])
def test_second_link_to_subdir_is_loaded(build, env, tmp_path):
    """A directory reached through a second link is loaded under that name too (#1061)."""
    env.set('DB__USER', 'user')
    build(tmp_path)

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            secrets_dir=tmp_path,
            env_nested_delimiter='__',
            secrets_nested_subdir=True,
        )

    assert Settings().model_dump() == {
        'app_key': None,
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


def test_second_link_is_loaded_after_unreadable_first_link(env, tmp_path, monkeypatch):
    env.set('DB__USER', 'user')
    _link_sorting_after_target(tmp_path)
    real_iterdir = Path.iterdir

    def iterdir(self: Path):
        # the real directory cannot be listed under its first name, only through the link
        if self == tmp_path / 'a_random':
            raise PermissionError(str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, 'iterdir', iterdir)

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            secrets_dir=tmp_path,
            env_nested_delimiter='__',
            secrets_nested_subdir=True,
        )

    assert Settings().model_dump() == {
        'app_key': None,
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


def test_hidden_entries_are_not_loaded(tmp_path):
    _kubernetes_volume(tmp_path)
    tmp_path.joinpath('.hidden').write_text('x')

    assert NestedSecretsSettingsSource.load_secrets(tmp_path.resolve()) == {f'db{sep}passwd': 'secret2'}


def test_symlink_loop_entry_is_skipped(tmp_path):
    tmp_path.joinpath('token').write_text('secret')
    tmp_path.joinpath('loop').symlink_to('loop')

    assert NestedSecretsSettingsSource.load_secrets(tmp_path.resolve()) == {'token': 'secret'}


def test_unresolvable_symlink_escaping_secrets_dir_is_skipped(tmp_path, plant_unresolvable_link):
    # long enough that the planted link's target passes through a path longer than PATH_MAX
    secrets_dir = tmp_path / ('s' * 150)
    secrets_dir.mkdir()
    plant_unresolvable_link(secrets_dir, 'app_key')

    assert NestedSecretsSettingsSource.load_secrets(secrets_dir.resolve()) == {'decoy': 'decoy-value'}


def test_load_secrets_reads_the_resolved_file(tmp_path, monkeypatch):
    secrets_dir = tmp_path.resolve()
    file_path = secrets_dir / 'app_key'
    file_path.write_text('unchecked-value')
    checked_path = secrets_dir / 'checked'
    checked_path.write_text('checked-value')
    orig_resolve = Path.resolve

    def mock_resolve(self, *args, **kwargs):
        if self == file_path:
            return orig_resolve(checked_path, *args, **kwargs)
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'resolve', mock_resolve)

    # the file whose location was checked is the one that is read
    assert NestedSecretsSettingsSource.load_secrets(secrets_dir) == {
        'app_key': 'checked-value',
        'checked': 'checked-value',
    }


def test_repeated_links_do_not_walk_unbounded(tmp_path, monkeypatch):
    """Each level links twice to the next one, so the number of paths doubles per level.

    The tree holds a single empty file, so ``secrets_dir_max_size`` cannot stop the walk.
    """
    monkeypatch.setattr(nested_secrets, 'SECRETS_DIR_MAX_ENTRIES', 100)
    depth = 10
    for i in range(depth):
        tmp_path.joinpath(f'd{i}').mkdir()
    for i in range(depth - 1):
        for name in ('a', 'b'):
            tmp_path.joinpath(f'd{i}', name).symlink_to(tmp_path / f'd{i + 1}')
    tmp_path.joinpath(f'd{depth - 1}', 'x').write_text('')

    with pytest.raises(SettingsError, match='secrets_dir has more than 100 entries'):
        NestedSecretsSettingsSource.load_secrets(tmp_path.resolve())


def test_hidden_entries_count_towards_max_entries(tmp_path, monkeypatch):
    """A directory holding only hidden names, reached through several links, is listed under each of them."""
    monkeypatch.setattr(nested_secrets, 'SECRETS_DIR_MAX_ENTRIES', 100)
    tmp_path.joinpath('h').mkdir()
    for i in range(30):
        tmp_path.joinpath('h', f'.{i}').write_text('')
    for i in range(5):
        tmp_path.joinpath(f'l{i}').symlink_to('h', target_is_directory=True)

    with pytest.raises(SettingsError, match='secrets_dir has more than 100 entries'):
        NestedSecretsSettingsSource.load_secrets(tmp_path.resolve())


def test_link_chain_longer_than_the_os_follows_is_skipped(tmp_path):
    """``Path.resolve()`` follows any number of links, so an entry the OS cannot open is skipped before it."""
    tmp_path.joinpath('.chain').mkdir()
    tmp_path.joinpath('.chain', 'target').write_text('secret')
    # longer than the OS limit on links followed in one lookup (40 on Linux, 32 on macOS, 63 on Windows)
    hops = 100
    for i in range(hops):
        tmp_path.joinpath('.chain', f'c{i}').symlink_to(f'c{i + 1}' if i + 1 < hops else 'target')
    tmp_path.joinpath('app_key').symlink_to(Path('.chain', 'c0'))

    assert NestedSecretsSettingsSource.load_secrets(tmp_path.resolve()) == {}


@pytest.mark.parametrize(
    'conf,secrets,dirs,expected',
    (
        (
            # when multiple secrets_dir values are given, their values are merged
            {},
            {'dir1/key1': 'a', 'dir1/key2': 'b', 'dir2/key2': 'c'},
            ['dir1', 'dir2'],
            {'key1': 'a', 'key2': 'c'},
        ),
        (
            # when secrets_dir is not a directory, error is raised
            {},
            {'some_file': ''},
            'some_file',
            (SettingsError, 'must reference a directory'),
        ),
        (
            # missing secrets_dir emits warning by default
            {},
            {'key1': 'value'},
            'missing_subdir',
            (UserWarning, 1, 'does not exist', {'key1': None, 'key2': None}),
        ),
        (
            # ...or expect warning explicitly (identical behaviour)
            {'secrets_dir_missing': 'warn'},
            {'key1': 'value'},
            'missing_subdir',
            (UserWarning, 1, 'does not exist', {'key1': None, 'key2': None}),
        ),
        (
            # missing secrets_dir warning can be suppressed
            {'secrets_dir_missing': 'ok'},
            {'key1': 'value'},
            'missing_subdir',
            {'key1': None, 'key2': None},
        ),
        (
            # missing secrets_dir can raise error
            {'secrets_dir_missing': 'error'},
            {'key1': 'value'},
            'missing_subdir',
            (SettingsError, 'does not exist'),
        ),
        (
            # invalid secrets_dir_missing value raises error
            {'secrets_dir_missing': 'uNeXpEcTeD'},
            {'key1': 'value'},
            'missing_subdir',
            (SettingsError, 'invalid secrets_dir_missing value'),
        ),
        (
            # when multiple secrets_dir do not exist, multiple warnings are emitted
            {},
            {'key1': 'value'},
            ['missing_subdir1', 'missing_subdir2'],
            (UserWarning, 2, 'does not exist', {'key1': None, 'key2': None}),
        ),
        (
            # secrets_dir size is limited
            {},
            {'key1': 'x' * SECRETS_DIR_MAX_SIZE},
            '.',
            {'key1': 'x' * SECRETS_DIR_MAX_SIZE, 'key2': None},
        ),
        (
            # ...and raises error if file is larger than the limit
            {},
            {'key1': 'x' * (SECRETS_DIR_MAX_SIZE + 1)},
            '.',
            (SettingsError, 'secrets_dir size'),
        ),
        (
            # secrets_dir size limit can be adjusted
            {'secrets_dir_max_size': 100},
            {'key1': 'x' * 100},
            '.',
            {'key1': 'x' * 100, 'key2': None},
        ),
        (
            # ...and raises error if file is larger than the limit
            {'secrets_dir_max_size': 100},
            {'key1': 'x' * 101},
            '.',
            (SettingsError, 'secrets_dir size'),
        ),
        (
            # ...even if secrets_dir size exceeds limit because of another file
            {'secrets_dir_max_size': 100},
            {'another_file': 'x' * 101},
            '.',
            (SettingsError, 'secrets_dir size'),
        ),
        (
            # when multiple secrets_dir values are given, their sizes are not added
            {'secrets_dir_max_size': 100},
            {'dir1/key1': 'x' * 100, 'dir2/key2': 'y' * 100},
            ['dir1', 'dir2'],
            {'key1': 'x' * 100, 'key2': 'y' * 100},
        ),
    ),
)
def test_multiple_secrets_dirs(conf: SettingsConfigDict, secrets, dirs, expected, tmp_files):
    secrets_dirs = [tmp_files.basedir / d for d in dirs] if isinstance(dirs, list) else tmp_files.basedir / dirs
    tmp_files.write(secrets)

    class Settings(BaseSettings):
        key1: str | None = None
        key2: str | None = None

        model_config = SettingsConfigDict(secrets_dir=secrets_dirs, **conf)

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls,
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
        ):
            return (NestedSecretsSettingsSource(file_secret_settings),)

    # clean execution
    if isinstance(expected, dict):
        assert Settings().model_dump() == expected
    # error
    elif isinstance(expected, tuple) and len(expected) == 2:
        error_type, msg_fragment = expected
        with pytest.raises(error_type, match=msg_fragment):
            Settings()
    # warnings
    elif isinstance(expected, tuple) and len(expected) == 4:
        warning_type, warning_count, msg_fragment, value = expected
        with pytest.warns(warning_type) as warninfo:
            settings = Settings()
        assert len(warninfo) == warning_count
        assert all(msg_fragment in str(w.message) for w in warninfo)
        assert settings.model_dump() == value
    # unexpected
    else:
        raise AssertionError('unreachable')


@pytest.mark.parametrize(
    ('case_sensitive', 'expected'),
    (
        (False, 'third'),
        (True, 'second'),
    ),
)
@pytest.mark.parametrize('environ_is_case_insensitive', (False, True), ids=('posix', 'windows'))
def test_last_directory_wins_when_secret_filenames_differ_by_case(
    tmp_files, case_sensitive, expected, environ_is_case_insensitive
):
    """Last secrets_dir wins when filenames differ only by case (#960).

    Parametrized over the ``os.environ`` case-insensitivity probe to pin that secret files
    are matched on their own terms: the Windows environment rule must not leak in here.
    """
    tmp_files.write(
        {
            'dir1/TOKEN': 'first',
            'dir2/token': 'second',
            'dir3/TOKEN': 'third',
        }
    )
    secrets_dirs = [tmp_files.basedir / name for name in ('dir1', 'dir2', 'dir3')]

    class Settings(BaseSettings):
        token: str

        model_config = SettingsConfigDict(secrets_dir=secrets_dirs, secrets_case_sensitive=case_sensitive)

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls,
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
        ):
            return (NestedSecretsSettingsSource(file_secret_settings),)

    with patch.object(env_provider, '_environ_is_case_insensitive', return_value=environ_is_case_insensitive):
        assert Settings().token == expected


@pytest.mark.parametrize('environ_is_case_insensitive', (False, True), ids=('posix', 'windows'))
def test_secrets_case_sensitive_is_not_downgraded_for_files(tmp_files, environ_is_case_insensitive):
    """``secrets_case_sensitive`` is honored regardless of ``os.environ`` case-insensitivity.

    ``EnvSettingsSource._load_env_vars`` downgrades ``case_sensitive`` on Windows because
    ``os.environ`` cannot be matched case-sensitively (#295). Secrets are files, and NTFS
    preserves filename case, so that downgrade must not reach this source.

    The two names live in separate directories so the fixture works on case-insensitive
    filesystems, where ``TOKEN`` and ``token`` cannot coexist in one directory.
    """
    tmp_files.write({'upper/TOKEN': 'upper', 'lower/token': 'lower'})

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(
            secrets_dir=[tmp_files.basedir / 'upper', tmp_files.basedir / 'lower'],
            secrets_case_sensitive=True,
        )

    with patch.object(env_provider, '_environ_is_case_insensitive', return_value=environ_is_case_insensitive):
        source = NestedSecretsSettingsSource(Settings)

    assert source.case_sensitive is True
    assert dict(source.env_vars) == {'TOKEN': 'upper', 'token': 'lower'}


def test_strip_whitespace(env, tmp_files):
    env.set('DB__USER', 'user')
    tmp_files.write(
        {
            'app_key': ' secret1 ',
            'db__passwd': '\tsecret2\n',
        }
    )

    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            env_nested_delimiter='__',
            secrets_dir=tmp_files.basedir,
            secrets_nested_delimiter='__',
        )

    assert Settings(_secrets_dir=tmp_files.basedir).model_dump() == {
        'app_key': 'secret1',
        'db': {'user': 'user', 'passwd': 'secret2'},
    }


def test_invalid_options(tmp_path):
    class Settings(AppSettings):
        model_config = SettingsConfigDict(
            secrets_dir=tmp_path,
            env_nested_delimiter='__',
            secrets_nested_subdir=True,
            secrets_nested_delimiter='__',
        )

    with pytest.raises(SettingsError, match='mutually exclusive'):
        Settings()


@pytest.mark.parametrize(
    'conf,expected',
    (
        # default settings
        ({}, {'field_empty': '', 'field_none': 'null', 'field_enum': SampleEnum.TEST}),
        # env_ignore_empty has no effect on secrets
        ({'env_ignore_empty': True}, {'field_empty': ''}),
        ({'env_ignore_empty': False}, {'field_empty': ''}),
        # env_parse_none_str has no effect on secrets
        ({'env_parse_none_str': 'null'}, {'field_none': 'null'}),
        # env_parse_enums has no effect on secrets
        ({'env_parse_enums': True}, {'field_enum': SampleEnum.TEST}),
        ({'env_parse_enums': False}, {'field_enum': SampleEnum.TEST}),
    ),
)
def test_env_ignore_empty(conf: SettingsConfigDict, expected, tmp_files):
    tmp_files.write(
        {
            'field_empty': '',
            'field_none': 'null',
            'field_enum': 'test',
        }
    )

    class Settings(BaseSettings):
        field_empty: str | None = None
        field_none: str | None = None
        field_enum: SampleEnum | None = None

    class Original(Settings):
        model_config = SettingsConfigDict(secrets_dir=tmp_files.basedir, **conf)

    class Evaluated(Settings):
        model_config = SettingsConfigDict(secrets_dir=tmp_files.basedir, **conf)

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls,
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
        ):
            return (NestedSecretsSettingsSource(file_secret_settings),)

    original = Original()
    evaluated = Evaluated()
    assert original.model_dump() == evaluated.model_dump()
    for k, v in expected.items():
        assert getattr(original, k) == getattr(evaluated, k) == v


def test_load_secrets_reads_utf8(tmp_path):
    """Secret files are UTF-8 regardless of the platform's locale encoding."""
    (tmp_path / 'token').write_bytes('pässwörd-\U0001f510'.encode('utf-8'))

    assert NestedSecretsSettingsSource.load_secrets(tmp_path) == {'token': 'pässwörd-\U0001f510'}


def test_load_secrets_utf8_under_non_utf8_locale(tmp_path, non_utf8_default_encoding):
    """An implicit read would decode this with the locale encoding and corrupt it silently."""
    (tmp_path / 'token').write_bytes('café-pässwörd'.encode())

    assert NestedSecretsSettingsSource.load_secrets(tmp_path) == {'token': 'café-pässwörd'}

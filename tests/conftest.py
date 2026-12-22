from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import IO, Any


class SetEnv:
    def __init__(self):
        self.envars = set()

    def set(self, name, value):
        self.envars.add(name)
        os.environ[name] = value

    def pop(self, name):
        self.envars.remove(name)
        os.environ.pop(name)

    def clear(self):
        for n in self.envars:
            os.environ.pop(n)


class Dir:
    def __init__(self, basedir: Path) -> None:
        self.basedir = basedir

    def write(self, files: dict[str, str]) -> None:
        for path, content in files.items():
            file_path = self.basedir / path
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(content)


@pytest.fixture
def tmp_files(tmp_path):
    yield Dir(tmp_path)


@pytest.fixture
def cd_tmp_path(tmp_path: Path) -> Iterator[Path]:
    """Change directory into the value of the ``tmp_path`` fixture.

    .. rubric:: Example
    .. code-block:: python

        from typing import TYPE_CHECKING

        if TYPE_CHECKING:
            from pathlib import Path


        def test_something(cd_tmp_path: Path) -> None:
            ...

    Returns:
        Value of the :fixture:`tmp_path` fixture (a :class:`~pathlib.Path` object).

    """
    prev_dir = Path.cwd()
    os.chdir(tmp_path)
    try:
        yield tmp_path
    finally:
        os.chdir(prev_dir)


@pytest.fixture
def non_utf8_default_encoding(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Make an encoding-less text read behave as it does on a non-UTF-8 locale.

    The real lever is the platform locale, which a test cannot portably change: on
    CPython the default encoding for ``open()`` is resolved in C and ignores a patched
    ``locale.getpreferredencoding``. So instead this makes ``Path.read_text()`` and
    ``Path.open()`` fall back to cp1252 (a stand-in for any non-UTF-8 Windows code page)
    when the caller does not pass an encoding, which is exactly the bug's precondition.

    Reads that pass an explicit encoding are untouched, so a source that names its
    encoding is unaffected and one that relies on the default is caught on any platform.
    """
    fallback = 'cp1252'
    real_read_text = Path.read_text
    real_open = Path.open

    def read_text(self: Path, encoding: str | None = None, *args: object, **kwargs: object) -> str:
        return real_read_text(self, encoding or fallback, *args, **kwargs)

    def open_(
        self: Path, mode: str = 'r', buffering: int = -1, encoding: str | None = None, *args: object, **kwargs: object
    ) -> IO[Any]:
        if 'b' not in mode:
            encoding = encoding or fallback
        return real_open(self, mode, buffering, encoding, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', read_text)
    monkeypatch.setattr(Path, 'open', open_)
    yield fallback


@pytest.fixture
def env():
    setenv = SetEnv()

    yield setenv

    setenv.clear()


@pytest.fixture
def docs_test_env():
    # docs examples assign to os.environ directly, so restore all of it afterwards
    saved_environ = dict(os.environ)
    setenv = SetEnv()

    # envs for basic usage example
    setenv.set('my_auth_key', 'xxx')
    setenv.set('my_api_key', 'xxx')

    # envs for parsing environment variable values example
    setenv.set('V0', '0')
    setenv.set('SUB_MODEL', '{"v1": "json-1", "v2": "json-2"}')
    setenv.set('SUB_MODEL__V2', 'nested-2')
    setenv.set('SUB_MODEL__V3', '3')
    setenv.set('SUB_MODEL__DEEP__V4', 'v4')

    # envs for parsing environment variable values example with env_nested_max_split=1
    setenv.set('GENERATION_LLM_PROVIDER', 'anthropic')
    setenv.set('GENERATION_LLM_API_KEY', 'your-api-key')
    setenv.set('GENERATION_LLM_API_VERSION', '2024-03-15')

    # Variables from index.md that need to be cleaned up
    setenv.set('FooAlias', '')
    setenv.set('BAR', '')
    setenv.set('TARGET_BAR', '')
    setenv.set('TARGET_ALL_FooAlias', '')
    setenv.set('TARGET_ALIAS_FooAliase', '')

    yield setenv

    os.environ.clear()
    os.environ.update(saved_environ)


@pytest.fixture
def cli_test_env():
    setenv = SetEnv()

    # envs for reproducible cli tests
    setenv.set('COLUMNS', '80')

    yield setenv

    setenv.clear()


@pytest.fixture
def plant_unresolvable_link(tmp_path: Path) -> Any:
    """Return a function that plants ``secrets_dir/name`` as a link that ``Path.resolve()`` cannot follow.

    The link's target passes through a directory whose absolute path is longer than ``PATH_MAX``,
    so the non-strict ``Path.resolve()`` cannot ``lstat()`` it and folds the rest of the target
    lexically, ending at ``secrets_dir/decoy``. The kernel follows the relative links and opens
    ``tmp_path/outside/decoy`` instead. ``secrets_dir`` must be a direct child of ``tmp_path``.
    """
    if not (hasattr(os, 'pathconf') and os.mkdir in os.supports_dir_fd and os.symlink in os.supports_dir_fd):
        pytest.skip('requires os.pathconf and dir_fd support (POSIX)')

    def plant(secrets_dir: Path, name: str) -> None:
        path_max = os.pathconf(secrets_dir, 'PC_PATH_MAX')
        depth = path_max // 200
        long_name = 'd' * ((path_max - 100) // depth - 1)
        # the long tree's absolute path is too long for os.mkdir(), so build it relative to a directory fd
        fd = os.open(secrets_dir, os.O_RDONLY)
        try:
            for _ in range(depth):
                os.mkdir(long_name, dir_fd=fd)
                next_fd = os.open(long_name, os.O_RDONLY, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            os.symlink('../' * (depth + 1) + '/'.join(['outside'] + ['a'] * (depth + 1)), 'up', dir_fd=fd)
        finally:
            os.close(fd)
        outside = tmp_path / 'outside'
        outside.joinpath(*['a'] * (depth + 1)).mkdir(parents=True)
        outside.joinpath('decoy').write_text('outside-value')
        secrets_dir.joinpath('decoy').write_text('decoy-value')
        secrets_dir.joinpath(name).symlink_to('/'.join([long_name] * depth + ['up'] + ['..'] * (depth + 1) + ['decoy']))
        assert len(str(secrets_dir)) + depth * (len(long_name) + 1) > path_max

    return plant

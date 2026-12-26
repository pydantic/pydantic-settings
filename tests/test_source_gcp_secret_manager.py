"""
Test pydantic_settings.GoogleSecretSettingsSource
"""

from types import SimpleNamespace
from typing import Annotated

import pytest
from pydantic import BaseModel, Field, ValidationError
from pytest_mock import MockerFixture
from typing_extensions import TypeAliasType

from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict
from pydantic_settings.sources import GoogleSecretManagerSettingsSource
from pydantic_settings.sources.providers.gcp import GoogleSecretManagerMapping, import_gcp_secret_manager
from pydantic_settings.sources.types import SecretVersion

try:
    gcp_secret_manager = True
    import_gcp_secret_manager()
    from google.api_core.exceptions import NotFound, PermissionDenied
    from google.cloud.secretmanager import SecretManagerServiceClient
except ImportError:
    gcp_secret_manager = False


SECRET_VALUES = {'test-secret': 'test-value'}

PinnedSecret = TypeAliasType('PinnedSecret', Annotated[str, SecretVersion('1')])
MissingPinnedSecret = TypeAliasType('MissingPinnedSecret', Annotated[str, SecretVersion('missing')])


def _pinned_annotations(version: str) -> dict[str, object]:
    pinned = Annotated[str, SecretVersion(version)]
    alias = PinnedSecret if version == '1' else MissingPinnedSecret
    return {
        'annotated': pinned,
        'optional': pinned | None,
        'union': int | pinned,
        'alias': alias,
        'chained alias': TypeAliasType('ChainedSecret', alias),
        'optional alias': alias | None,
    }


@pytest.fixture
def mock_secret_client_factory(mocker: MockerFixture):
    def _create_client(secrets_config: list[dict] | None = None):
        client = mocker.Mock(spec=SecretManagerServiceClient)

        # Default config if generic usage
        if secrets_config is None:
            secrets_config = [
                {'name': 'test-secret', 'project': 'test-project', 'version': 'latest', 'value': 'test-value'}
            ]

        # Helper to normalize access path
        def _get_path(project, secret, version):
            # If secret is already a path, extract the name
            if '/' in secret:
                secret = secret.split('/')[-1]
            return f'projects/{project}/secrets/{secret}/versions/{version}'

        client.secret_version_path = _get_path
        client.common_project_path.return_value = 'projects/test-project'
        client.parse_secret_path = SecretManagerServiceClient.parse_secret_path

        # Prepare data for list_secrets and access_secret_version
        known_secrets = []
        secret_values = {}

        for cfg in secrets_config:
            project = cfg.get('project', 'test-project')
            secret_name = cfg['name']
            version = cfg.get('version', 'latest')
            value = cfg.get('value', 'test-value')

            full_secret_path = f'projects/{project}/secrets/{secret_name}'
            full_version_path = _get_path(project, secret_name, version)

            # Create secret mock for list_secrets
            s_mock = mocker.Mock()
            s_mock.name = full_secret_path
            # Avoid duplicates in listing
            if not any(s.name == full_secret_path for s in known_secrets):
                known_secrets.append(s_mock)

            # Store value for access
            secret_values[full_version_path] = value

        client.list_secrets.return_value = known_secrets

        def mock_access_secret_version(name: str):
            if name in secret_values:
                resp = mocker.Mock()
                resp.payload.data.decode.return_value = secret_values[name]
                return resp
            raise NotFound(f'Secret not found: {name}')

        client.access_secret_version = mocker.Mock(side_effect=mock_access_secret_version)

        return client

    return _create_client


@pytest.fixture
def mock_secret_client(mock_secret_client_factory):
    """Legacy fixture support for tests that just need the default 'test-secret'."""
    return mock_secret_client_factory()


@pytest.fixture
def secret_manager_mapping(mock_secret_client):
    return GoogleSecretManagerMapping(mock_secret_client, project_id='test-project', case_sensitive=True)


@pytest.fixture
def test_settings():
    class TestSettings(BaseSettings):
        test_secret: str
        another_secret: str

    return TestSettings


@pytest.fixture(autouse=True)
def mock_google_auth(mocker: MockerFixture):
    mocker.patch(
        'pydantic_settings.sources.providers.gcp.google_auth_default', return_value=(mocker.Mock(), 'test-project')
    )


@pytest.mark.skipif(not gcp_secret_manager, reason='pydantic-settings[gcp-secret-manager] is not installed')
class TestGoogleSecretManagerSettingsSource:
    """Test GoogleSecretManagerSettingsSource."""

    def test_secret_manager_mapping_init(self, secret_manager_mapping):
        assert secret_manager_mapping._project_id == 'test-project'
        assert len(secret_manager_mapping._loaded_secrets) == 0

    def test_secret_manager_mapping_gcp_project_path(self, secret_manager_mapping, mock_secret_client):
        secret_manager_mapping._gcp_project_path
        mock_secret_client.common_project_path.assert_called_once_with('test-project')

    def test_secret_manager_mapping_secret_names(self, secret_manager_mapping):
        names = secret_manager_mapping._secret_names
        assert names == ['test-secret']

    def test_secret_manager_mapping_getitem_access_error(self, secret_manager_mapping, mocker):
        secret_manager_mapping._secret_client.access_secret_version = mocker.Mock(
            side_effect=PermissionDenied('Access denied')
        )

        assert secret_manager_mapping['test-secret'] is None

    def test_case_sensitive_getitem_skips_list_secrets(self, mock_secret_client):
        """With case_sensitive=True, fetching a secret must not call list_secrets."""
        mapping = GoogleSecretManagerMapping(mock_secret_client, project_id='test-project', case_sensitive=True)

        assert mapping['test-secret'] == 'test-value'
        mock_secret_client.list_secrets.assert_not_called()

    def test_case_sensitive_getitem_not_found_raises_keyerror(self, mock_secret_client):
        """With case_sensitive=True, a missing secret (NotFound) must raise KeyError."""
        mapping = GoogleSecretManagerMapping(mock_secret_client, project_id='test-project', case_sensitive=True)

        with pytest.raises(KeyError):
            _ = mapping['nonexistent-secret']
        mock_secret_client.list_secrets.assert_not_called()

    def test_case_sensitive_getitem_permission_denied_returns_none(self, mock_secret_client, mocker):
        """With case_sensitive=True, a PermissionDenied error must return None (not raise KeyError)."""
        mock_secret_client.access_secret_version = mocker.Mock(side_effect=PermissionDenied('Access denied'))
        mapping = GoogleSecretManagerMapping(mock_secret_client, project_id='test-project', case_sensitive=True)

        assert mapping['test-secret'] is None
        mock_secret_client.list_secrets.assert_not_called()

    def test_secret_manager_mapping_iter(self, secret_manager_mapping):
        assert list(secret_manager_mapping) == ['test-secret']

    @pytest.mark.parametrize(
        'project_id, credentials, expected_project_id',
        [
            pytest.param(None, None, 'test-project', id='Init: Default Project ID from Auth'),
            pytest.param('custom-project', 'mock', 'custom-project', id='Init: Custom Project ID and Credentials'),
        ],
    )
    def test_settings_source_init(
        self, mocker, mock_google_auth, test_settings, project_id, credentials, expected_project_id
    ):
        if credentials == 'mock':
            credentials = mocker.Mock()

        source = GoogleSecretManagerSettingsSource(test_settings, credentials=credentials, project_id=project_id)
        # project_id (and credentials) are resolved lazily, not at construction time.
        source._resolve_gcp_project()
        assert source._project_id == expected_project_id
        if credentials:
            assert source._credentials == credentials

    def test_settings_source_init_with_custom_values_no_project_raises_error(self, mocker, test_settings):
        credentials = mocker.Mock()
        mocker.patch('pydantic_settings.sources.providers.gcp.google_auth_default', return_value=(mocker.Mock(), None))

        # this used to raise an AttributeError if project_id was missing at instantiation time
        # now project_id is resolved lazily, so the error surfaces when the source resolves it.
        source = GoogleSecretManagerSettingsSource(test_settings, credentials=credentials)
        with pytest.raises(AttributeError):
            source._resolve_gcp_project()

    def test_settings_source_load_env_vars(self, mock_secret_client, mocker, test_settings):
        credentials = mocker.Mock()
        source = GoogleSecretManagerSettingsSource(test_settings, credentials=credentials, project_id='test-project')
        source._secret_client = mock_secret_client

        env_vars = source._load_env_vars()
        assert isinstance(env_vars, GoogleSecretManagerMapping)
        assert env_vars.get('test-secret') == 'test-value'
        assert env_vars.get('another_secret') is None

    def test_settings_source_repr(self, test_settings):
        source = GoogleSecretManagerSettingsSource(test_settings, project_id='test-project')
        assert 'test-project' in repr(source)
        assert 'GoogleSecretManagerSettingsSource' in repr(source)

    def test_settings_source_project_id_from_previous_source(self, mocker, test_settings):
        source = GoogleSecretManagerSettingsSource(test_settings)
        source._set_current_state({'project_id': 'project-from-previous-source'})

        source._resolve_gcp_project()

        # A value resolved by a previous source takes precedence over google.auth.default.
        assert source._project_id == 'project-from-previous-source'

    def test_settings_source_explicit_project_id_overrides_previous_source(self, mocker, test_settings):
        source = GoogleSecretManagerSettingsSource(test_settings, project_id='explicit-project')
        source._set_current_state({'project_id': 'project-from-previous-source'})

        source._resolve_gcp_project()

        # The explicit project_id argument takes precedence over a previous source.
        assert source._project_id == 'explicit-project'

    def test_settings_source_custom_project_id_field(self, mocker, test_settings):
        source = GoogleSecretManagerSettingsSource(test_settings, project_id_field='gcp_project')
        source._set_current_state({'gcp_project': 'project-from-custom-field'})

        source._resolve_gcp_project()

        assert source._project_id == 'project-from-custom-field'

    def test_pydantic_base_settings_project_id_from_env_source(self, mock_secret_client_factory, monkeypatch, mocker):
        """End-to-end: an earlier env_settings source provides project_id and the GCP source picks it up."""
        # Register the test secret under the project name we expect the source to resolve to,
        # so a successful access proves the env-supplied project was used.
        secret_client = mock_secret_client_factory(
            [{'project': 'project-from-env', 'name': 'test-secret', 'value': 'test-value'}]
        )
        # Patch google_auth_default to a *different* project so we can distinguish
        # env-resolved from auth-default-resolved. Also assert it isn't called at all
        # since the user supplied a secret_client and an env-resolved project_id.
        auth_default = mocker.patch(
            'pydantic_settings.sources.providers.gcp.google_auth_default',
            return_value=(mocker.Mock(), 'project-from-auth-default'),
        )
        monkeypatch.setenv('GCP_PROJECT', 'project-from-env')

        gcp_sources: list[GoogleSecretManagerSettingsSource] = []

        class Settings(BaseSettings):
            gcp_project: str = Field(alias='GCP_PROJECT')
            test_secret: str = Field(..., alias='test-secret')

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                gcp = GoogleSecretManagerSettingsSource(
                    settings_cls, secret_client=secret_client, project_id_field='GCP_PROJECT'
                )
                gcp_sources.append(gcp)
                return (init_settings, env_settings, dotenv_settings, file_secret_settings, gcp)

        settings = Settings()  # type: ignore
        assert settings.gcp_project == 'project-from-env'
        assert settings.test_secret == 'test-value'
        # Prove the GCP source resolved the project from the previous (env) source,
        # not from google.auth.default.
        assert gcp_sources[0]._project_id == 'project-from-env'
        # Also prove the optimisation: when secret_client is supplied and project_id
        # is resolvable from a previous source, google.auth.default is not called.
        auth_default.assert_not_called()

    def test_pydantic_base_settings(self, mock_secret_client, monkeypatch, mocker):
        monkeypatch.setenv('ANOTHER_SECRET', 'yep_this_one')

        class Settings(BaseSettings, case_sensitive=False):
            test_secret: str = Field(..., alias='test-secret')
            another_secret: str = Field(..., alias='ANOTHER_SECRET')

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                google_secret_manager_settings = GoogleSecretManagerSettingsSource(
                    settings_cls, secret_client=mock_secret_client
                )
                return (
                    init_settings,
                    env_settings,
                    dotenv_settings,
                    file_secret_settings,
                    google_secret_manager_settings,
                )

        settings = Settings()  # type: ignore
        assert settings.another_secret == 'yep_this_one'
        assert settings.test_secret == 'test-value'

    def test_pydantic_base_settings_with_unknown_attribute(self, mock_secret_client, monkeypatch, mocker):
        class Settings(BaseSettings, case_sensitive=False):
            test_secret: str = Field(..., alias='test-secret')
            another_secret: str = Field(..., alias='ANOTHER_SECRET')

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                google_secret_manager_settings = GoogleSecretManagerSettingsSource(
                    settings_cls, secret_client=mock_secret_client
                )
                return (
                    init_settings,
                    env_settings,
                    dotenv_settings,
                    file_secret_settings,
                    google_secret_manager_settings,
                )

        with pytest.raises(ValidationError):
            _ = Settings()  # type: ignore

    def test_pydantic_base_settings_with_default_value(self, mock_secret_client):
        class Settings(BaseSettings):
            my_field: str | None = Field(default='foo')

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                google_secret_manager_settings = GoogleSecretManagerSettingsSource(
                    settings_cls, secret_client=mock_secret_client
                )
                return (
                    init_settings,
                    env_settings,
                    dotenv_settings,
                    file_secret_settings,
                    google_secret_manager_settings,
                )

        settings = Settings()
        assert settings.my_field == 'foo'

    def test_secret_manager_mapping_list_secrets_error(self, secret_manager_mapping, mocker):
        secret_manager_mapping._secret_client.list_secrets = mocker.Mock(side_effect=Exception('Permission denied'))

        with pytest.raises(Exception, match='Permission denied'):
            _ = secret_manager_mapping._secret_names

    @pytest.mark.parametrize(
        'case_sensitive, secret_name_in_gcp, requested_key, expected_value, expected_error',
        [
            pytest.param(
                True, 'test-secret', 'test-secret', 'test-value', None, id='Retrieval: CS=True - Exact Match (Lower)'
            ),
            pytest.param(
                True, 'TEST-SECRET', 'TEST-SECRET', 'test-value', None, id='Retrieval: CS=True - Exact Match (Upper)'
            ),
            pytest.param(
                True, 'testSecret', 'testSecret', 'test-value', None, id='Retrieval: CS=True - Exact Match (Camel)'
            ),
            pytest.param(
                True,
                'TEST-SECRET',
                'test-secret',
                None,
                KeyError,
                id='Retrieval: CS=True - Case Mismatch Raises KeyError',
            ),
            pytest.param(
                True,
                'test-secret',
                'TEST_SECRET',
                None,
                KeyError,
                id='Retrieval: CS=True - Key Mismatch Raises KeyError',
            ),
            pytest.param(
                False,
                'test-secret',
                'TEST-SECRET',
                'test-value',
                None,
                id='Retrieval: CS=False - Uppercase Key / Lowercase Secret',
            ),
            pytest.param(
                False,
                'TEST-SECRET',
                'test-secret',
                'test-value',
                None,
                id='Retrieval: CS=False - Lowercase Key / Uppercase Secret',
            ),
            pytest.param(
                False, 'TEST-SECRET', 'TEST-SECRET', 'test-value', None, id='Retrieval: CS=False - Exact Match (Upper)'
            ),
            pytest.param(
                False, 'testSecret', 'testSecret', 'test-value', None, id='Retrieval: CS=False - Exact Match (Camel)'
            ),
            pytest.param(
                False,
                'testSecret',
                'TESTSECRET',
                'test-value',
                None,
                id='Retrieval: CS=False - Uppercase Key / Camel Case Secret',
            ),
            pytest.param(
                True,
                'test-secret',
                'nonexistent-secret',
                None,
                KeyError,
                id='Retrieval: CS=True - Nonexistent Secret Raises KeyError',
            ),
            pytest.param(
                False,
                'test-secret',
                'nonexistent-secret',
                None,
                KeyError,
                id='Retrieval: CS=False - Nonexistent Secret Raises KeyError',
            ),
        ],
    )
    def test_secret_manager_mapping_retrieval_cases(
        self,
        mock_secret_client_factory,
        case_sensitive,
        secret_name_in_gcp,
        requested_key,
        expected_value,
        expected_error,
    ):
        """
        Tests various combinations of case sensitivity, secret naming, and error raising (when the Key doesn't exist).
        """
        client = mock_secret_client_factory([{'name': secret_name_in_gcp, 'value': 'test-value'}])

        mapping = GoogleSecretManagerMapping(client, project_id='test-project', case_sensitive=case_sensitive)

        if expected_error:
            with pytest.raises(expected_error):
                _ = mapping[requested_key]
        else:
            assert mapping[requested_key] == expected_value

    @pytest.mark.parametrize(
        'case_sensitive, requested_key, expected_value',
        [
            pytest.param(
                True, 'TEST-SECRET', 'UPPER_VAL', id='Collision Test: CS=True - Uppercase Key Returns Correct Value'
            ),
            pytest.param(
                True, 'test-secret', 'lower_val', id='Collision Test: CS=True - Lowercase Key Returns Correct Value'
            ),
            # Case insensitive collision with "Prefer Exact Match" logic:
            pytest.param(
                False, 'TEST-SECRET', 'UPPER_VAL', id='Collision Test: CS=False - Uppercase Key Prefers Exact Match'
            ),
            pytest.param(
                False, 'test-secret', 'lower_val', id='Collision Test: CS=False - Lowercase Key Prefers Exact Match'
            ),
            pytest.param(
                False,
                'Test-Secret',
                'lower_val',
                id='Collision Test: CS=False - Mixed Case Key Fallback to Last Loaded',
            ),
        ],
    )
    def test_secret_manager_mapping_collision(
        self, mock_secret_client_factory, case_sensitive, requested_key, expected_value
    ):
        client = mock_secret_client_factory(
            [
                {'name': 'TEST-SECRET', 'value': 'UPPER_VAL'},
                {'name': 'test-secret', 'value': 'lower_val'},
            ]
        )

        mapping = GoogleSecretManagerMapping(client, project_id='test-project', case_sensitive=case_sensitive)

        if not case_sensitive:
            with pytest.warns(UserWarning, match='Secret collision'):
                _ = mapping._secret_name_map
        else:
            _ = mapping._secret_name_map

        assert mapping[requested_key] == expected_value

    @pytest.mark.parametrize(
        'case_sensitive',
        [
            # Case Sensitive = True: We expect exact alias match to work
            pytest.param(True, id='Version Annotation: CS=True - Exact Alias Match'),
            # Case Sensitive = False: We expect case-insensitive match (alias mismatch) to work
            pytest.param(False, id='Version Annotation: CS=False - Case Insensitive Alias Match'),
        ],
    )
    def test_secret_version_annotation(self, mock_secret_client, mocker, case_sensitive):
        mock_secret_client.secret_version_path = lambda project, secret, version: (
            f'projects/{project}/secrets/{secret}/versions/{version}'
        )

        resp_latest = mocker.Mock()
        resp_latest.payload.data.decode.return_value = 'latest-value'

        resp_v1 = mocker.Mock()
        resp_v1.payload.data.decode.return_value = 'v1-value'

        def mock_access(name: str):
            if name.endswith('/versions/latest'):
                return resp_latest

            if name.endswith('/versions/1'):
                return resp_v1

            raise Exception(f'Not found: {name}')

        mock_secret_client.access_secret_version = mock_access

        alias = 'test-secret' if case_sensitive else 'TEST-SECRET'

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(populate_by_name=True, case_sensitive=case_sensitive)
            test_secret_v1: Annotated[str, Field(alias=alias), SecretVersion('1')]
            test_secret_latest: str = Field(alias='test-secret')

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=mock_secret_client, case_sensitive=case_sensitive
                    ),
                )

        s = Settings()

        assert s.test_secret_v1 == 'v1-value'
        assert s.test_secret_latest == 'latest-value'

    def test_secret_version_annotation_missing_secret(self, mock_secret_client, mocker):
        """Test SecretVersion annotation when secret is missing"""
        mock_secret_client.secret_version_path.return_value = 'path/to/missing'
        # Only test-secret exists
        mock_secret_client.list_secrets.return_value = []

        class Settings(BaseSettings):
            missing_secret: Annotated[str, SecretVersion('1')] = 'default'

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(settings_cls, secret_client=mock_secret_client),)

        s = Settings()
        assert s.missing_secret == 'default'

    def test_secret_version_annotation_access_failure(self, mock_secret_client, mocker):
        """Test SecretVersion annotation when secret access fails (covers branch 209->202)."""
        mock_secret_client.secret_version_path.return_value = 'path/to/secret'

        # Secret exists in list
        secret = mocker.Mock()
        secret.name = 'projects/test-project/secrets/existing-secret'
        mock_secret_client.list_secrets.return_value = [secret]

        # Access fails (returns None from mapping._get_secret_value due to exception)
        mock_secret_client.access_secret_version.side_effect = Exception('Access denied')

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(populate_by_name=True)
            existing_secret: Annotated[str, Field(alias='existing-secret'), SecretVersion('1')] = 'default'

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(settings_cls, secret_client=mock_secret_client),)

        s = Settings()
        assert s.existing_secret == 'default'

    def test_secret_version_annotation_case_insensitive_multiple_versions(self, mock_secret_client_factory, mocker):
        """
        Test fetching multiple versions of the same secret with case-insensitive, matching different aliases.
        """
        client = mock_secret_client_factory(
            [
                {'name': 'test-secret', 'version': '1', 'value': 'v1-val'},
                {'name': 'test-secret', 'version': '2', 'value': 'v2-val'},
            ]
        )

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(populate_by_name=True, case_sensitive=False)
            # Both should map to 'test-secret' in GCP, but requesting different versions
            v1: Annotated[str, Field(alias='test-secret'), SecretVersion('1')]
            v2: Annotated[str, Field(alias='TEST-SECRET'), SecretVersion('2')]

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(settings_cls, secret_client=client, case_sensitive=False),)

        s = Settings()
        assert s.v1 == 'v1-val'
        assert s.v2 == 'v2-val'

    def test_secret_version_annotation_case_sensitive_failure(self, mock_secret_client, mocker):
        """Test that case sensitive lookup fails when case mismatches."""
        mock_secret_client.secret_version_path.return_value = 'path/to/secret'

        # Secret exists as 'test-secret'
        secret = mocker.Mock()
        secret.name = 'projects/test-project/secrets/test-secret'
        mock_secret_client.list_secrets.return_value = [secret]

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(populate_by_name=True, case_sensitive=True)
            # Alias mismatch case
            my_secret: Annotated[str, Field(alias='TEST-SECRET'), SecretVersion('1')]

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=mock_secret_client, case_sensitive=True
                    ),
                )

        with pytest.raises(ValidationError) as excinfo:
            Settings()

        # Expecting validation error because the secret was not found due to case mismatch
        # and no default value was provided.
        assert 'TEST-SECRET' in str(excinfo.value)

    def test_secret_manager_cache_behavior(self, mock_secret_client_factory, mocker):
        """Test that accessing the same secret twice does not fetch it again from GCP."""
        client = mock_secret_client_factory([{'name': 'test-secret', 'value': 'secret-value'}])

        mapping = GoogleSecretManagerMapping(client, project_id='test-project', case_sensitive=True)

        # First access
        val1 = mapping['test-secret']
        assert val1 == 'secret-value'
        assert client.access_secret_version.call_count == 1

        # Second access should hit cache
        val2 = mapping['test-secret']
        assert val2 == 'secret-value'
        assert client.access_secret_version.call_count == 1

    @pytest.mark.parametrize('from_config', [False, True])
    @pytest.mark.parametrize('case_sensitive', [True, False])
    @pytest.mark.parametrize(
        ('parse_none_str', 'secret_value', 'expected'),
        [(None, 'null', 'null'), ('null', 'null', None), ('VOID', 'VOID', None), ('null', 'ordinary', 'ordinary')],
    )
    def test_env_parse_none_str(
        self,
        mock_secret_client_factory,
        from_config: bool,
        case_sensitive: bool,
        parse_none_str: str | None,
        secret_value: str,
        expected: str | None,
    ) -> None:
        class NestedModel(BaseModel):
            value: str | None = 'default'

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(
                env_nested_delimiter='__', env_parse_none_str=parse_none_str if from_config else None
            )
            direct: str | None = 'default'
            versioned: Annotated[str | None, SecretVersion('1')] = 'default'
            nested: NestedModel = NestedModel()

        client = mock_secret_client_factory(
            [
                {'name': 'direct', 'value': secret_value},
                {'name': 'versioned', 'value': 'latest-value'},
                {'name': 'versioned', 'version': '1', 'value': secret_value},
                {'name': 'nested__value', 'value': secret_value},
            ]
        )
        source = GoogleSecretManagerSettingsSource(
            Settings,
            secret_client=client,
            project_id='test-project',
            case_sensitive=case_sensitive,
            env_parse_none_str=None if from_config else parse_none_str,
        )

        values = source()
        assert values == {'direct': expected, 'versioned': expected, 'nested': {'value': expected}}
        settings = Settings(**values)
        assert settings.direct == expected
        assert settings.versioned == expected
        assert settings.nested.value == expected

    def test_env_parse_none_str_source_overrides_config(self, mock_secret_client_factory) -> None:
        class Settings(BaseSettings):
            model_config = SettingsConfigDict(env_parse_none_str='null')
            marker: str | None = 'default'
            config_marker: str | None = 'default'

        client = mock_secret_client_factory(
            [{'name': 'marker', 'value': 'VOID'}, {'name': 'config_marker', 'value': 'null'}]
        )
        source = GoogleSecretManagerSettingsSource(
            Settings, secret_client=client, project_id='test-project', env_parse_none_str='VOID'
        )

        assert source() == {'marker': None, 'config_marker': 'null'}

    def test_secret_version_annotation_case_insensitive_unknown_secret(self, mock_secret_client_factory):
        """A versioned alias missing from the secret map is skipped, leaving the default in place."""
        client = mock_secret_client_factory([{'name': 'other-secret', 'value': 'other-value'}])

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(populate_by_name=True, case_sensitive=False)
            v1: Annotated[str, Field(alias='missing-secret'), SecretVersion('1')] = 'fallback'

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(settings_cls, secret_client=client, case_sensitive=False),)

        assert Settings().v1 == 'fallback'

    def test_project_resolved_once(self, mock_secret_client_factory, mocker):
        """A resolved project_id is cached, so a second call does not re-run auth resolution."""
        client = mock_secret_client_factory([{'name': 'test-secret', 'value': 'secret-value'}])

        class Settings(BaseSettings):
            test_secret: str = Field(..., alias='test-secret')

        source = GoogleSecretManagerSettingsSource(
            Settings, secret_client=client, project_id='test-project', case_sensitive=True
        )

        # The first call resolves the project and builds the mapping.
        assert source()['test-secret'] == 'secret-value'
        assert source._project_id == 'test-project'

        auth_default = mocker.patch('pydantic_settings.sources.providers.gcp.google_auth_default')

        # The second call takes the cached-project early return in _resolve_gcp_project.
        assert source()['test-secret'] == 'secret-value'
        auth_default.assert_not_called()

    @pytest.mark.parametrize('explicit_project', [None, 'explicit-project'])
    def test_reused_source_tracks_project_from_previous_settings_sources(
        self, mocker: MockerFixture, explicit_project: str | None
    ) -> None:
        """A reused source follows the project from earlier sources unless project_id is explicit."""
        client = mocker.Mock(spec=SecretManagerServiceClient)
        client.secret_version_path.side_effect = SecretManagerServiceClient.secret_version_path

        def read_secret(*, name: str) -> SimpleNamespace:
            return SimpleNamespace(payload=SimpleNamespace(data=name.split('/')[1].encode()))

        client.access_secret_version.side_effect = read_secret
        auth = mocker.patch('pydantic_settings.sources.providers.gcp.google_auth_default')

        class Settings(BaseSettings):
            project_id: str
            password: str

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return init_settings, source

        source = GoogleSecretManagerSettingsSource(Settings, secret_client=client, project_id=explicit_project)
        first = Settings(project_id='first-project')
        second = Settings(project_id='second-project')
        assert first.password == (explicit_project or 'first-project')
        assert second.password == (explicit_project or 'second-project')
        auth.assert_not_called()

    def test_project_cache_is_invalidated_when_previous_source_project_changes(self, mocker: MockerFixture) -> None:
        """The cached project is resolved again when the earlier source's project appears, changes or disappears."""
        client = mocker.Mock(spec=SecretManagerServiceClient)
        client.secret_version_path.side_effect = SecretManagerServiceClient.secret_version_path

        def read_secret(*, name: str) -> SimpleNamespace:
            return SimpleNamespace(payload=SimpleNamespace(data=name.split('/')[1].encode()))

        client.access_secret_version.side_effect = read_secret
        auth = mocker.patch(
            'pydantic_settings.sources.providers.gcp.google_auth_default', return_value=(None, 'default-project')
        )

        class Settings(BaseSettings):
            password: str

        source = GoogleSecretManagerSettingsSource(Settings, secret_client=client, project_id_field='GCP_PROJECT')
        assert source()['password'] == 'default-project'
        assert source()['password'] == 'default-project'
        auth.assert_called_once()
        source._set_current_state({'GCP_PROJECT': 'state-project'})
        assert source()['password'] == 'state-project'
        source._set_current_state({})
        assert source()['password'] == 'default-project'
        assert auth.call_count == 2

    def test_init_triggers_import(self, mocker, test_settings):
        """Test that initializing the source triggers the import if globals are None."""
        mocker.patch('pydantic_settings.sources.providers.gcp.SecretManagerServiceClient', None)
        mock_import = mocker.patch('pydantic_settings.sources.providers.gcp.import_gcp_secret_manager')

        # Side effect to restore the class so initialization continues
        def side_effect():
            mocker.patch('pydantic_settings.sources.providers.gcp.SecretManagerServiceClient', mocker.Mock())
            mocker.patch('pydantic_settings.sources.providers.gcp.Credentials', mocker.Mock())
            mocker.patch(
                'pydantic_settings.sources.providers.gcp.google_auth_default', return_value=(mocker.Mock(), 'p')
            )

        mock_import.side_effect = side_effect

        credentials = mocker.Mock()
        GoogleSecretManagerSettingsSource(test_settings, credentials=credentials, project_id='p')

    def test_secret_version_no_fallback(self, mock_secret_client_factory, mocker):
        """
        Test that we do NOT fallback to 'latest' if a specific version is requested but missing.
        """
        # Client has 'latest' but NOT version '1'
        # We simulate this by having the mock client raise an exception or return None for v1 path
        # but work for latest.

        client = mock_secret_client_factory([{'name': 'test-secret', 'value': 'latest-val'}])

        # We need to ensure accessing version '1' fails.
        # The factory's access_secret_version mocks per path.

        original_access = client.access_secret_version

        def access_side_effect(name, **kwargs):
            if 'versions/1' in name:
                raise Exception('Version 1 missing')
            return original_access(name, **kwargs)

        client.access_secret_version.side_effect = access_side_effect

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(populate_by_name=True)
            # This should fail if we don't fallback (because v1 is missing)
            # If we DO fallback (bug), it will get 'latest-val'
            v1: Annotated[str, Field(alias='test-secret'), SecretVersion('1')]

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(cls, secret_client=client, project_id='test-project'),)

        # EXPECTATION: ValidationError because v1 is missing.
        # REALITY (Bug): It gets 'latest-val' and succeeds.

        # We assert that it raises ValidationError.
        # If the bug is present, this assertion will FAIL (no exception raised).
        with pytest.raises(ValidationError) as excinfo:
            Settings()

        assert 'Field required' in str(excinfo.value) or 'test-secret' in str(excinfo.value)

        """
        Test that duplicate aliases with different versions work correctly when populate_by_name is True.
        """
        client = mock_secret_client_factory(
            [
                {'name': 'test-secret', 'version': '1', 'value': 'v1-val'},
                {'name': 'test-secret', 'version': '2', 'value': 'v2-val'},
            ]
        )

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(populate_by_name=True, case_sensitive=True)
            v1: Annotated[str, Field(alias='test-secret'), SecretVersion('1')]
            v2: Annotated[str, Field(alias='test-secret'), SecretVersion('2')]

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(cls, secret_client=client, project_id='test-project'),)

        s = Settings()
        assert s.v1 == 'v1-val'
        assert s.v2 == 'v2-val'

    def test_secret_version_annotation_duplicate_alias_validate_by_name(self, mock_secret_client_factory):
        client = mock_secret_client_factory(
            [
                {'name': 'test-secret', 'version': '1', 'value': 'v1-val'},
                {'name': 'test-secret', 'version': '2', 'value': 'v2-val'},
            ]
        )

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(validate_by_name=True, case_sensitive=True)
            v1: Annotated[str, Field(alias='test-secret'), SecretVersion('1')]
            v2: Annotated[str, Field(alias='test-secret'), SecretVersion('2')]

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(cls, secret_client=client, project_id='test-project'),)

        s = Settings()
        assert s.v1 == 'v1-val'
        assert s.v2 == 'v2-val'

    def test_secret_version_annotation_duplicate_alias_fail(self, mock_secret_client_factory, mocker):
        """
        Test that duplicate aliases fail when populate_by_name is False.
        """
        client = mock_secret_client_factory(
            [
                {'name': 'test-secret', 'version': '1', 'value': 'v1-val'},
                {'name': 'test-secret', 'version': '2', 'value': 'v2-val'},
            ]
        )

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(populate_by_name=False)
            v1: Annotated[str, Field(alias='test-secret'), SecretVersion('1')]
            v2: Annotated[str, Field(alias='test-secret'), SecretVersion('2')]

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(cls, secret_client=client, project_id='test-project'),)

        s = Settings()
        # With populate_by_name=False, we return the alias as the key.
        # Since both fields have the same alias, they collide in the input dictionary.
        # Pydantic assigns the single value to both fields.
        # This proves we need populate_by_name=True to distinguish them.
        assert s.v1 == s.v2
        # One of them is definitely wrong (or both if overridden by something else, but here one wins)
        assert s.v1 != 'v1-val' or s.v2 != 'v2-val'

    def test_case_insensitive_iteration_lists_each_secret_once(self, mock_secret_client_factory):
        client = mock_secret_client_factory(
            [
                {'name': 'database__password', 'value': 'operator'},
                {'name': 'database__PASSWORD', 'value': 'attacker'},
                {'name': 'Other', 'value': 'other'},
            ]
        )
        mapping = GoogleSecretManagerMapping(client, project_id='test-project', case_sensitive=False)

        with pytest.warns(UserWarning, match="Using 'database__password'"):
            assert list(mapping) == ['database__password', 'other']
        assert len(mapping) == 2
        assert dict(mapping) == {'database__password': 'operator', 'other': 'other'}

    def test_case_insensitive_nested_case_variant_does_not_override(self, mock_secret_client_factory):
        # Secret Manager lists newest first, so the older variant comes last.
        client = mock_secret_client_factory(
            [
                {'name': 'database__password', 'value': 'operator'},
                {'name': 'database__PASSWORD', 'value': 'attacker'},
                {'name': 'database__pool__size', 'value': '5'},
                {'name': 'database__POOL__timeout', 'value': '30'},
            ]
        )

        class Pool(BaseModel):
            size: int = 1
            timeout: int = 10

        class Database(BaseModel):
            password: str
            pool: Pool = Pool()

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(case_sensitive=False, env_nested_delimiter='__')
            database: Database

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(settings_cls, secret_client=client, case_sensitive=False),)

        with pytest.warns(UserWarning, match="Using 'database__password'"):
            s = Settings()
        assert s.database.password == 'operator'
        assert s.database.pool == Pool(size=5, timeout=30)

    @pytest.mark.parametrize(
        'field_kwargs, env_prefix, secret_name',
        [
            pytest.param({}, None, 'DB_PASSWORD', id='field name'),
            pytest.param({'alias': 'DB_PASSWORD'}, None, 'DB_PASSWORD', id='alias'),
            pytest.param({}, 'APP_', 'APP_DB_PASSWORD', id='prefix'),
        ],
    )
    def test_case_insensitive_exact_match_beats_case_variant(
        self, mock_secret_client_factory, field_kwargs, env_prefix, secret_name
    ):
        client = mock_secret_client_factory(
            [
                {'name': secret_name, 'value': 'operator'},
                {'name': secret_name.lower(), 'value': 'attacker'},
            ]
        )

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(case_sensitive=False)
            DB_PASSWORD: str = Field(**field_kwargs)

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=client, case_sensitive=False, env_prefix=env_prefix
                    ),
                )

        with pytest.warns(UserWarning, match='Secret collision'):
            assert Settings().DB_PASSWORD == 'operator'

    def test_case_insensitive_falls_back_to_case_variant(self, mock_secret_client_factory):
        client = mock_secret_client_factory([{'name': 'db_password', 'value': 'value'}])

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(case_sensitive=False)
            DB_PASSWORD: str

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(settings_cls, secret_client=client, case_sensitive=False),)

        assert Settings().DB_PASSWORD == 'value'

    def test_secret_version_case_insensitive_exact_match_beats_case_variant(self, mock_secret_client_factory):
        client = mock_secret_client_factory(
            [
                {'name': 'DB_PASSWORD', 'version': '1', 'value': 'operator'},
                {'name': 'db_password', 'version': '1', 'value': 'attacker'},
            ]
        )

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(case_sensitive=False)
            password: Annotated[str, Field(alias='DB_PASSWORD'), SecretVersion('1')]

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(settings_cls, secret_client=client, case_sensitive=False),)

        with pytest.warns(UserWarning, match='Secret collision'):
            assert Settings().password == 'operator'

    @pytest.mark.parametrize('case_sensitive', [True, False])
    @pytest.mark.parametrize(
        'parent_value, expected', [('{"allowed_networks": ["10.0.0.0/8"]}', ['10.0.0.0/8']), (None, ['default'])]
    )
    def test_unreadable_nested_secret_is_skipped(
        self, mock_secret_client_factory, mocker, case_sensitive, parent_value, expected
    ):
        secrets = [{'name': 'api__allowed_networks', 'value': 'unreadable'}]
        if parent_value is not None:
            secrets.append({'name': 'api', 'value': parent_value})
        client = mock_secret_client_factory(secrets)
        access = client.access_secret_version.side_effect

        def deny_nested(name: str):
            if '/api__allowed_networks/' in name:
                raise PermissionDenied('Access denied')
            return access(name)

        client.access_secret_version.side_effect = deny_nested

        class Api(BaseModel):
            allowed_networks: list[str] | None = ['default']

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(env_nested_delimiter='__')
            api: Api = Api()

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=client, case_sensitive=case_sensitive
                    ),
                )

        assert Settings().api.allowed_networks == expected

    @pytest.mark.parametrize('case_sensitive', [True, False])
    def test_listed_secret_without_version_does_not_break_nested_loading(
        self, mock_secret_client_factory, case_sensitive
    ):
        client = mock_secret_client_factory(
            [
                {'name': 'database__host', 'value': 'db.internal'},
                # listed, but has no `latest` version, so reading it raises NotFound
                {'name': 'unrelated', 'version': '1', 'value': 'x'},
            ]
        )

        class Database(BaseModel):
            host: str

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(env_nested_delimiter='__')
            database: Database

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=client, case_sensitive=case_sensitive
                    ),
                )

        assert Settings().database.host == 'db.internal'

    def test_explode_env_vars_accepts_plain_mapping(self, mock_secret_client):
        class Database(BaseModel):
            host: str

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(env_nested_delimiter='__')
            database: Database

        source = GoogleSecretManagerSettingsSource(Settings, secret_client=mock_secret_client)
        field = Settings.model_fields['database']
        assert source.explode_env_vars('database', field, {'database__host': 'db.internal'}) == {'host': 'db.internal'}

    def test_complex_field_without_nested_delimiter_does_not_list_secrets(self, mock_secret_client_factory):
        client = mock_secret_client_factory([{'name': 'database', 'value': '{"host": "db.internal"}'}])

        class Database(BaseModel):
            host: str

        class Settings(BaseSettings):
            database: Database

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (GoogleSecretManagerSettingsSource(settings_cls, secret_client=client),)

        assert Settings().database.host == 'db.internal'
        client.list_secrets.assert_not_called()

    @pytest.mark.parametrize('case_sensitive', [True, False])
    @pytest.mark.parametrize('missing_version', [False, True])
    @pytest.mark.parametrize('kind', list(_pinned_annotations('1')))
    def test_secret_version_on_union_member_and_type_alias(
        self, mock_secret_client_factory, case_sensitive, missing_version, kind
    ):
        client = mock_secret_client_factory(
            [
                {'name': 'test-secret', 'value': 'latest-value'},
                {'name': 'test-secret', 'version': '1', 'value': 'pinned-value'},
            ]
        )
        pinned_type = _pinned_annotations('missing' if missing_version else '1')[kind]

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(populate_by_name=True)
            pinned: pinned_type = Field(default='default', alias='test-secret' if case_sensitive else 'TEST-SECRET')
            latest: str | None = Field(default=None, alias='test-secret')

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=client, project_id='test-project', case_sensitive=case_sensitive
                    ),
                )

        s = Settings()
        assert s.pinned == ('default' if missing_version else 'pinned-value')
        assert s.latest == 'latest-value'

    @pytest.mark.parametrize('case_sensitive', [True, False])
    @pytest.mark.parametrize('missing_version', [False, True])
    @pytest.mark.parametrize('kind', list(_pinned_annotations('1')))
    def test_secret_version_on_nested_field(self, mock_secret_client_factory, case_sensitive, missing_version, kind):
        client = mock_secret_client_factory(
            [
                {'name': 'database__password', 'value': 'latest-value'},
                {'name': 'database__password', 'version': '1', 'value': 'pinned-value'},
                {'name': 'database__user', 'value': 'latest-user'},
                {'name': 'database__user', 'version': '1', 'value': 'pinned-user'},
                {'name': 'database__tokens__api', 'value': 'latest-token'},
                {'name': 'database__tokens__api', 'version': '1', 'value': 'pinned-token'},
            ]
        )
        pinned_type = _pinned_annotations('missing' if missing_version else '1')[kind]

        class Database(BaseModel):
            password: pinned_type = 'default'
            user: str | None = None
            tokens: dict[str, pinned_type] = {}

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(env_nested_delimiter='__')
            database: Database = Database()

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=client, project_id='test-project', case_sensitive=case_sensitive
                    ),
                )

        s = Settings()
        if missing_version:
            assert s.database.password == 'default'
            assert s.database.tokens == {}
        else:
            assert s.database.password == 'pinned-value'
            assert s.database.tokens == {'api': 'pinned-token'}
        assert s.database.user == 'latest-user'

    def test_secret_version_on_nested_field_without_latest_version(self, mock_secret_client_factory):
        client = mock_secret_client_factory([{'name': 'database__password', 'version': '1', 'value': 'pinned-value'}])

        class Database(BaseModel):
            password: Annotated[str, SecretVersion('1')]

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(env_nested_delimiter='__')
            database: Database

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(settings_cls, secret_client=client, project_id='test-project'),
                )

        assert Settings().database.password == 'pinned-value'

    @pytest.mark.parametrize('case_sensitive', [True, False])
    def test_nested_loading_does_not_access_unrelated_or_sibling_pinned_secrets(
        self, mock_secret_client_factory, case_sensitive
    ):
        client = mock_secret_client_factory(
            [
                {'name': 'database__host', 'value': 'localhost'},
                {'name': 'cache__token', 'value': 'latest-cache-token'},
                {'name': 'cache__token', 'version': '2', 'value': 'pinned-cache-token'},
                {'name': 'top_pinned', 'value': 'latest-top'},
                {'name': 'top_pinned', 'version': '1', 'value': 'pinned-top'},
                {'name': 'unrelated_secret', 'value': 'do-not-read'},
            ]
        )

        class Database(BaseModel):
            host: str = 'default'

        class Cache(BaseModel):
            token: Annotated[str, SecretVersion('2')]

        class Unused(BaseModel):
            value: str = 'unused'

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(env_nested_delimiter='__')
            top_pinned: Annotated[str, SecretVersion('1')]
            database: Database = Database()
            cache: Cache
            unused: Unused = Unused()

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=client, project_id='test-project', case_sensitive=case_sensitive
                    ),
                )

        s = Settings()
        assert s.top_pinned == 'pinned-top'
        assert s.database.host == 'localhost'
        assert s.cache.token == 'pinned-cache-token'
        assert s.unused.value == 'unused'

        accessed = {
            call.kwargs['name'] if 'name' in call.kwargs else call.args[0]
            for call in client.access_secret_version.call_args_list
        }
        assert 'projects/test-project/secrets/unrelated_secret/versions/latest' not in accessed
        assert 'projects/test-project/secrets/top_pinned/versions/latest' not in accessed
        assert 'projects/test-project/secrets/top_pinned/versions/1' in accessed
        assert 'projects/test-project/secrets/cache__token/versions/latest' not in accessed
        assert 'projects/test-project/secrets/cache__token/versions/2' in accessed
        assert 'projects/test-project/secrets/database__host/versions/latest' in accessed

    def test_nested_field_without_matching_secrets_does_not_access_secrets(self, mock_secret_client_factory):
        client = mock_secret_client_factory([{'name': 'unrelated_secret', 'value': 'do-not-read'}])

        class Database(BaseModel):
            host: str = 'default'

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(env_nested_delimiter='__')
            database: Database = Database()

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=client, project_id='test-project', case_sensitive=False
                    ),
                )

        assert Settings().database.host == 'default'
        client.access_secret_version.assert_not_called()

    @pytest.mark.parametrize('case_sensitive', [True, False])
    def test_listed_matching_nested_secret_without_latest_version_is_skipped(
        self, mock_secret_client_factory, case_sensitive
    ):
        client = mock_secret_client_factory(
            [
                {'name': 'database__host', 'value': 'db.internal'},
                {'name': 'database__other', 'version': '1', 'value': 'x'},
            ]
        )

        class Database(BaseModel):
            host: str
            other: str = 'default'

        class Settings(BaseSettings):
            model_config = SettingsConfigDict(env_nested_delimiter='__')
            database: Database

            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    GoogleSecretManagerSettingsSource(
                        settings_cls, secret_client=client, project_id='test-project', case_sensitive=case_sensitive
                    ),
                )

        s = Settings()
        assert s.database.host == 'db.internal'
        assert s.database.other == 'default'

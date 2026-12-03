# Security Policy

If you think you have identified a security issue with Pydantic Settings, **do not open a public issue**.

To responsibly report a security issue, please navigate to the "Security" tab of the repository, and click
["Report a vulnerability"](https://github.com/pydantic/pydantic-settings/security/advisories/new).

Be sure to include clear details in your report:

* The affected version(s).
* A [MRE](https://en.wikipedia.org/wiki/Minimal_reproducible_example) of the issue. If possible, avoid complex setups
  (e.g. multiple files, repositories to clone, Docker setups). The MRE should make the issue obvious at a glance,
  without requiring maintainers to break it down to understand what is going on.
* The section of the [threat model](#threat-model) the issue falls under. If it doesn't fit any of them,
  explain why it should still be considered a security issue.
* Usage of AI tools to find or write up the issue is accepted. However, by submitting the report, you attest that you
  have reviewed and verified its content yourself. Repeated nonsensical reports may result in a ban from the
  Pydantic GitHub organization.

## Supported versions

Security fixes are only made to the latest minor release of Pydantic Settings, and are published as a new patch
release. Fixes are not backported to older minor releases. Reports must be reproducible on the latest release.

Maintainers may still publish advisories for issues affecting older releases, depending on the severity.

## Threat model

This section describes the security boundaries and assumptions of Pydantic Settings. Its goal is to be transparent
about which guarantees Pydantic Settings provides, and which threats applications using it are expected to defend
against themselves. It is not a threat model for applications built with Pydantic Settings.

### Overview

Pydantic Settings loads an application's configuration from *settings sources* and validates it with
[Pydantic](https://github.com/pydantic/pydantic). The built-in sources read:

* Arguments passed when instantiating the settings class.
* Environment variables and dotenv (`.env`) files.
* Secrets directories (`SecretsSettingsSource` and `NestedSecretsSettingsSource`).
* Command-line arguments (`CliSettingsSource` and `CliApp`).
* Configuration files (JSON, TOML, YAML and `pyproject.toml`).
* Cloud secret stores (AWS Secrets Manager and Systems Manager Parameter Store, Azure Key Vault, Google Cloud
  Secret Manager).

The values from all sources are merged according to the
[field value priority](https://pydantic.dev/docs/validation/latest/concepts/pydantic_settings/#field-value-priority),
then validated against the settings class. Validation itself is covered by
[Pydantic's threat model](https://github.com/pydantic/pydantic/blob/main/SECURITY.md#threat-model).

### Trust boundaries

Settings are configuration: they are chosen by whoever deploys and operates the application, not by its users.
Pydantic Settings therefore treats everything it reads as trusted.

* **Trusted**:
  * Everything defined by the application: the settings classes, their configuration (`model_config`), the sources
    used and their order (`settings_customise_sources()`), custom sources, validators and types.
  * Arguments passed when instantiating the settings class, including the underscore-prefixed ones (`_env_file`,
    `_secrets_dir`, `_cli_parse_args`, etc).
  * The data read by the settings sources: the process environment, dotenv files, secrets directories and everything
    in them (including symbolic links), command-line arguments, configuration files, and the contents and access
    policies of cloud secret stores.
* **Untrusted**: nothing, by default. An application that passes untrusted data to Pydantic Settings (for instance,
  user input as instantiation arguments, as `cli_args`, or into a file or variable read by a source) is responsible
  for doing so safely. The validation of such data is covered by Pydantic's threat model.

Anyone able to write to a settings source is considered to control the application's configuration. In particular,
**settings sources are not a security boundary between parties**: setups where different parties can write to
different sources, to different files of the same secrets directory, or to different secrets of the same cloud secret
store, and where one party must not be able to affect the values set by another, are not supported.

### Scope

Only the following are considered as potential security issues, using the public API of
[supported versions](#supported-versions):

* **Code execution**: reading data from a settings source must only produce values. For example, executing code
  embedded in a configuration file or in a value is a security issue.
* **Access beyond the configured sources**: reading files, environment variables or secrets, or making network
  requests, that the application did not configure a source to read. For example, a source reading a file that is
  not named by its configuration and is not inside a configured directory, without any action from a trusted party.
* **Issues in Pydantic Settings' handling of data covered by Pydantic's threat model** (for example, a validation
  bypass in data passed through a settings source).

The following are out of scope:

* **Field value priority**: a value from a lower-priority source taking precedence over a value from a higher-priority
  source, or a source setting a field it should not have. These are bugs, and can be reported as regular issues.
* **Content of the secrets directories**: what a secrets directory contains, including symbolic links pointing
  elsewhere, is controlled by whoever can write to it. Checks such as skipping links that resolve outside the secrets
  directory, `secrets_dir_max_size`, and the limit on the number of entries protect against configuration mistakes,
  and are not security guarantees.
* **Resource usage** (CPU time, memory, blocking reads) caused by the content of settings sources, which is chosen by
  trusted parties. It may still be reported as a regular performance issue.
* **Values exposed in validation errors, logs or help output**: validation errors include the invalid input by default.
  Applications are responsible for not exposing them, using the
  [`hide_input_in_errors`](https://pydantic.dev/docs/validation/latest/api/pydantic/config/#pydantic.config.ConfigDict.hide_input_in_errors)
  configuration value and secret types such as `SecretStr`.
* **Serialization**: the output of `CliApp.serialize()` and of other serialization APIs, as it operates on objects
  created by the application.
* Behavior of code provided by the application (custom sources, validators, types, `cli_cmd()` methods, etc).
* Private or undocumented APIs.

### Security assumptions

Pydantic Settings' security posture relies on the following assumptions. Applications are responsible for:

* **Controlling who can write to their settings sources**: the environment of the process, dotenv files, secrets
  directories, command-line arguments, configuration files and cloud secret stores should only be writable by
  parties trusted to configure the application.
* **Not passing untrusted data to settings sources**: for example, wrappers or job runners forwarding user input as
  command-line arguments or environment variables should validate it first.
* **Not exposing validation errors containing sensitive data**, as described above.

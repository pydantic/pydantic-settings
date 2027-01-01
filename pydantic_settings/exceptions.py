class SettingsError(ValueError):
    """Base exception for settings-related errors.

    Attributes:
        field_name: The name of the field the error is about, `None` when it is about no field.
        source_name: The class name of the settings source the error comes from, `None` when it comes from none.
    """

    def __init__(self, *args: object, field_name: str | None = None, source_name: str | None = None) -> None:
        super().__init__(*args)
        self.field_name = field_name
        self.source_name = source_name


class IncompleteFieldDefinitionWarning(UserWarning):
    """Warning emitted when a field with an incomplete definition is used during settings resolution.

    A field definition is incomplete when its annotation contains unresolved forward references,
    in which case settings sources may fail to correctly resolve its value.
    """

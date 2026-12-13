"""Minimal read-only third-party Primus Gateway plugin."""


def register(registry):
    def greet(arguments):
        return {"message": "Hello, " + arguments["name"] + "!"}

    registry.add(
        "example.greet",
        greet,
        "Return a greeting for the supplied name.",
        {
            "type": "object",
            "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 80}},
            "required": ["name"],
            "additionalProperties": False,
        },
        enabled=True,
        read_only=True,
    )

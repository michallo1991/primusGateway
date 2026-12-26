"""Minimal read-only Primus Gateway module using the common module contract.

Publish it in your package's pyproject.toml:

    [project.entry-points."primus_gateway.modules"]
    hello = "my_package.gateway_module:HelloModule"

Then enable it explicitly and grant the permission it declares:

    python -m primus_gateway --module hello --grant-permission example.greet
"""
from primus_gateway.modules import Module


class HelloModule(Module):
    name = "hello"
    version = "1.0"
    description = "Return a greeting for a supplied name."
    requires = ()
    permissions = ("example.greet",)
    config_schema = {
        "type": "object",
        "properties": {"greeting": {"type": "string", "minLength": 1, "maxLength": 40}},
        "additionalProperties": False,
    }

    def configure(self, config):
        super().configure(config)
        self.greeting = config.get("greeting", "Hello")

    def register(self, registry):
        def greet(arguments):
            return {"message": self.greeting + ", " + arguments["name"] + "!"}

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

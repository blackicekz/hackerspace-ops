from hackerspace_agent.budget_loop import Call, Json, Outcome, Tool, ToolResult


def _undeclared_path(value: Json, schema: dict[str, Json], path: str = "") -> str | None:
    properties = schema.get("properties")
    if isinstance(value, dict) and isinstance(properties, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else key
            if key not in properties and schema.get("additionalProperties") is False:
                return child_path
            child_schema = properties.get(key)
            if isinstance(child_schema, dict):
                undeclared = _undeclared_path(child, child_schema, child_path)
                if undeclared is not None:
                    return undeclared
    items = schema.get("items")
    if isinstance(value, list) and isinstance(items, dict):
        for index, child in enumerate(value):
            undeclared = _undeclared_path(child, items, f"{path}[{index}]")
            if undeclared is not None:
                return undeclared
    return None


def reject_undeclared_arguments(call: Call, tools: tuple[Tool, ...]) -> ToolResult | None:
    """Enforce closed argument objects before dispatch; use cases still validate facts."""
    schema = next((tool.parameters for tool in tools if tool.name == call.name), None)
    if schema is not None:
        field = _undeclared_path(call.arguments, schema)
        if field is not None:
            return ToolResult(Outcome.CLARIFY, {"reason": "undeclared_argument", "field": field})
    return None

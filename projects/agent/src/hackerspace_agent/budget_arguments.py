from hackerspace_agent.budget_loop import Call, Json, Outcome, Tool, ToolResult


def _json_kind(value: Json) -> str:
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "null"


def _outside_bounds(value: int, lower: Json, upper: Json) -> bool:
    return (isinstance(lower, int) and value < lower) or (isinstance(upper, int) and value > upper)


def _violation(value: Json, schema: dict[str, Json], path: str = "") -> tuple[str, str] | None:
    kind = _json_kind(value)
    declared = schema.get("type")
    if (isinstance(declared, str) and declared != kind) or (
        isinstance(declared, list) and kind not in declared
    ):
        return "invalid_argument", path
    choices = schema.get("enum")
    if isinstance(choices, list) and value not in choices:
        return "invalid_argument", path
    if (
        kind == "integer"
        and isinstance(value, int)
        and _outside_bounds(value, schema.get("minimum"), schema.get("maximum"))
    ):
        return "invalid_argument", path
    if isinstance(value, str) and _outside_bounds(len(value), schema.get("minLength"), None):
        return "invalid_argument", path
    if isinstance(value, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key, child in value.items():
                child_path = f"{path}.{key}" if path else key
                if key not in properties and schema.get("additionalProperties") is False:
                    return "undeclared_argument", child_path
                child_schema = properties.get(key)
                if isinstance(child_schema, dict) and (
                    invalid := _violation(child, child_schema, child_path)
                ):
                    return invalid
        required = schema.get("required")
        if isinstance(required, list):
            for required_key in required:
                if isinstance(required_key, str) and required_key not in value:
                    return "missing_argument", f"{path}.{required_key}" if path else required_key
    elif isinstance(value, list):
        if _outside_bounds(len(value), schema.get("minItems"), schema.get("maxItems")):
            return "invalid_argument", path
        items = schema.get("items")
        if isinstance(items, dict):
            for index, child in enumerate(value):
                if invalid := _violation(child, items, f"{path}[{index}]"):
                    return invalid
    return None


def validate_arguments(call: Call, tools: tuple[Tool, ...]) -> ToolResult | None:
    """Enforce the structural keywords used by the budget tool registry before dispatch."""
    schema = next((tool.parameters for tool in tools if tool.name == call.name), None)
    if schema is not None and (invalid := _violation(call.arguments, schema)):
        reason, field = invalid
        return ToolResult(Outcome.CLARIFY, {"reason": reason, "field": field})
    return None

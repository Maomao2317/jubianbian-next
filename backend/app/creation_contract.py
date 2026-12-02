"""Contracts used only by custom screenplay creation."""
from pydantic import BaseModel, ConfigDict

class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

def _ark_schema(schema: dict) -> dict:
    # Inline Pydantic's local references for compatibility with stricter endpoints.
    definitions = schema.get("$defs", {})

    def expand(node):
        if isinstance(node, list):
            return [expand(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return expand(definitions[node["$ref"].split("/")[-1]])
        ignored = {"$defs", "title", "default", "minLength", "maxLength", "minItems",
                   "maxItems", "pattern", "minimum", "maximum"}
        result = {
            key: ({field: expand(shape) for field, shape in value.items()}
                  if key == "properties" else expand(value))
            for key, value in node.items() if key not in ignored
        }
        if "properties" in result:
            result["required"] = list(result["properties"])
        return result

    return expand(schema)

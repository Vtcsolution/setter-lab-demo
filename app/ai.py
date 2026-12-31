"""Claude, for the lead summary after each test call. The key (ANTHROPIC_API_KEY) is only handed to the SDK."""

from .config import env


def on() -> bool:
    return bool(env("ANTHROPIC_API_KEY"))


def fill(form: dict, system: str, text: str, max_tokens: int = 800) -> dict:
    """Ask Claude to fill in a form (a tool with a schema). Empty when it did not."""
    import anthropic

    client = anthropic.Anthropic(api_key=env("ANTHROPIC_API_KEY"), max_retries=2, timeout=90)
    tool = {"name": form["name"], "description": form["description"],
            "input_schema": {"type": "object", "properties": form["properties"], "required": form["required"]}}
    system = f"{system}\n\nGive your answer only by calling the {form['name']} tool, once."
    for _ in range(2):
        r = client.messages.create(model=env("CHAT_MODEL", "claude-haiku-5-5"), max_tokens=max_tokens, system=system, tools=[tool],
                                   messages=[{"role": "user", "content": text}])
        for block in r.content:
            if block.type == "tool_use" and isinstance(block.input, dict):
                return dict(block.input)
    return {}

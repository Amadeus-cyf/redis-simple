"""Looks up what an agent says it ran in its transcript: claude-code-action
keeps every tool call and what it printed."""

FILE = "claude-execution-output.json"


def squeezed(text):
    return " ".join(str(text).split())


def commands(events):
    """[(command, what it printed)] of a transcript's shell calls."""
    calls, found = {}, []
    for event in events if isinstance(events, list) else []:
        # Some events, such as a denied call's, have a text as `message`.
        message = event.get("message") if isinstance(event, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and part.get("name") == "Bash":
                calls[part["id"]] = str(part["input"].get("command", ""))
            elif part.get("tool_use_id") in calls:
                said = part.get("content")
                if isinstance(said, list):
                    said = "\n".join(str(entry.get("text", ""))
                                     for entry in said)
                found.append((calls[part["tool_use_id"]], str(said or "")))
    return found


def report(events):
    """The structured report a transcript ends with, or None. A step that
    took it from the action's output would print it in its log."""
    for event in reversed(events if isinstance(events, list) else []):
        if isinstance(event, dict) and event.get("type") == "result":
            return event.get("structured_output")
    return None


def ran(answer, calls):
    """Whether the agent ran the answer's command and it printed one of the
    output's lines."""
    command = squeezed(answer["command"])
    lines = [line for line in map(squeezed, answer["output"].split("\n"))
             if len(line) > 2]
    return bool(command) and any(
        command in squeezed(call) and
        any(line in squeezed(printed) for line in lines)
        for call, printed in calls)

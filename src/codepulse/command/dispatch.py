"""Parse the command name without tokenizing the argument tail."""


def parse(text: str) -> tuple[str, str, bool]:
    text = text.strip()
    if not text.startswith("/"):
        return "", "", False
    if len(text) > 1 and text[1].isspace():
        return "", text[1:].strip(), True
    parts = text[1:].split(maxsplit=1)
    return (parts[0].lower() if parts else "", parts[1] if len(parts) > 1 else "", True)

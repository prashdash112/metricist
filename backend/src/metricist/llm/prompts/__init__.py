"""Versioned prompts. A prompt file is never edited once released; a change
is a new file with the next version number."""

from importlib.resources import files


def load(name: str) -> str:
    return files(__name__).joinpath(f"{name}.md").read_text(encoding="utf-8")

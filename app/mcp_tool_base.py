"""What every MCP tool is made of: the Tool entry, the two errors a tool may raise, and the
readers of the arguments an AI app sends. The registry is app/mcp_tools.py; the tools for channel
collections are app/mcp_collections.py. Nothing here imports the mcp package."""
from dataclasses import dataclass
from typing import Callable

from .json_numbers import MAX_MAGNITUDE, is_whole


class ToolArgumentError(ValueError):
    """An argument the tool cannot use; its message goes back to the AI app as the tool's
    error, so it says which argument and what was wrong."""


class ToolUnavailable(Exception):
    """A tool that could not answer right now for a reason that is not the arguments (a search
    that timed out or found the box busy); its message goes back to the AI app as the tool's
    error, saying why and whether trying again later helps."""


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    #: One line for a person, on the AI MCP page's list of what an AI app can read.
    summary: str
    #: Written for a model choosing between tools: what it answers, not how it works.
    description: str
    #: JSON Schema for the arguments.
    input_schema: dict
    read_only: bool
    #: (arguments) -> a JSON-serializable dict. Runs inside the MCP request, so the app and
    #: request contexts are present.
    run: Callable[[dict], dict]
    #: A write that takes away or replaces something the user has. An AI app asks before one of
    #: these by default; ChannelBin's own gate is allowed(), never this.
    destructive: bool = False


def bool_arg(arguments: dict, name: str, default: bool = False) -> bool:
    value = arguments.get(name, default)
    if not isinstance(value, bool):
        raise ToolArgumentError(f'{name} must be true or false')
    return value


def int_arg(arguments: dict, name: str, default: int, low: int, high: int) -> int:
    value = arguments.get(name, default)
    if not is_whole(value):
        raise ToolArgumentError(f'{name} must be a whole number')
    if not low <= value <= high:
        raise ToolArgumentError(f'{name} must be from {low} to {high}')
    return value


def account_named(arguments: dict, name: str = 'account'):
    """The Account an argument names, matched ignoring case, or None when absent."""
    from .database import Account
    value = arguments.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ToolArgumentError(f'{name} must be an IPTV provider account\'s name')
    accounts = Account.query.order_by(Account.id).all()
    for acc in accounts:
        if (acc.name or '').strip().lower() == value.strip().lower():
            return acc
    names = ', '.join(repr(a.name) for a in accounts) or 'none'
    raise ToolArgumentError(f'no account is named {value!r}; the accounts are: {names}')


def str_arg(arguments: dict, name: str, default: str = '') -> str:
    value = arguments.get(name, default)
    if not isinstance(value, str):
        raise ToolArgumentError(f'{name} must be text')
    return value.strip()


def id_arg(arguments: dict, name: str) -> int:
    """A required row id. A number past what SQLite stores is refused here, as an argument."""
    value = arguments.get(name)
    if not is_whole(value) or not 0 < value <= MAX_MAGNITUDE:
        raise ToolArgumentError(f'{name} is required and must be a whole number')
    return value


def text_list_arg(arguments: dict, name: str):
    """A list of text, or None when it was not sent."""
    value = arguments.get(name)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ToolArgumentError(f'{name} must be a list of names')
    return list(dict.fromkeys(value))


def id_list_arg(arguments: dict, name: str, most: int) -> list:
    """A list of row ids, empty when it was not sent."""
    value = arguments.get(name) or []
    if not isinstance(value, list) or not all(is_whole(v) and 0 < v <= MAX_MAGNITUDE for v in value):
        raise ToolArgumentError(f'{name} must be a list of ids')
    if len(value) > most:
        raise ToolArgumentError(f'{name} takes at most {most} ids in one call; send the rest in another')
    return list(dict.fromkeys(value))

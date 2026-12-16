"""Module execution entrypoint for `python -m databook_mcp`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())

"""Print the identity of the scope selected by the project's USB or LAN settings."""

from dotenv import load_dotenv

from rigol_mcp.scope import disconnect_scope, get_scope, idn


def main() -> None:
    load_dotenv()
    try:
        print(idn(get_scope()))
    finally:
        disconnect_scope()


if __name__ == "__main__":
    main()

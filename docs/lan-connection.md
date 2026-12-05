# Connect over Ethernet

The rigol-mcp server opens a raw SCPI socket on TCP port `5555` at the scope's address. The bundled PyVISA-py backend handles this connection. Run the following commands on the computer that will host the MCP server.

## Configure the scope

1. Connect the scope's Ethernet port to a network the server computer can reach.
2. Open the scope's LAN settings. On a DS1000Z, use **Utility → IO Setting → LAN**. Read the assigned IP address or configure a static address for your network.
3. Add these settings to the file passed to `uvx --env-file`, or to `.env` beside `pyproject.toml` in a checkout. Replace the documentation address below with the IP shown on the instrument.

```dotenv
RIGOL_USB=0
RIGOL_IP=192.0.2.10
```

LAN is the default when `RIGOL_USB` is unset. Setting it to `0` explicitly also works when starting from the USB settings in [.env.example](../.env.example). If the launching process defines either variable, its value takes precedence over `.env`.

## Verify the connection

From an MCP client, call `idn` to check the instrument identity and LAN connection. From a checkout, you can also run the [connection example](../examples/check_connection.py).

```sh
uv run python examples/check_connection.py
```

A successful `*IDN?` query prints the manufacturer, model, serial number, and firmware. If it times out, check the scope's current IP and whether the server computer can reach TCP port `5555`. Restart the server after changing its settings.

Continue with [MCP client setup](../README.md#mcp-client-setup). If the MCP client runs on a different computer, configure it with the HTTP server's `/mcp` URL. The scope's address belongs in `RIGOL_IP` on the server. [Remote operation](remote-operation.md)

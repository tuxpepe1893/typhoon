"""MCP tools for the operator-configured local air conditioner."""

import argparse
from typing import Annotated, Any, Literal

from anyio import to_thread
from broadlink.exceptions import NetworkTimeoutError
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field, StrictBool

from .config import device_lock, load_config
from .controller import Controller, validate_changes
from .errors import TyphoonError


def control(changes: dict | None = None) -> dict:
    try:
        if changes is not None:
            validate_changes(changes)
        with device_lock():
            device = load_config()
            if device is None:
                raise TyphoonError("No local air conditioner configured. Run typhoon configure first.")
            controller = Controller(device)
            return controller.status() if changes is None else controller.set(changes)
    except TyphoonError as exc:
        raise ToolError(str(exc)) from exc
    except (NetworkTimeoutError, TimeoutError) as exc:
        raise ToolError("The air conditioner did not respond. Check its power, IP address, and LAN connectivity.") from exc


def create_server(host: str = "127.0.0.1", port: int = 8000) -> FastMCP:
    server = FastMCP(
        "Typhoon",
        instructions="Read and control the configured Tornado/AUX air conditioner over local Wi-Fi.",
        host=host,
        port=port,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"],
        ),
    )

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_ac_status() -> dict[str, Any]:
        """Read the current AC settings and ambient temperature in Celsius, if available."""
        return await to_thread.run_sync(control)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def set_ac(
        power: StrictBool | None = None,
        temperature: Annotated[float, Field(strict=True, ge=16, le=32, multiple_of=0.5)] | None = None,
        mode: Literal["auto", "cool", "dry", "heat", "fan"] | None = None,
        fan: Literal["auto", "low", "medium", "high"] | None = None,
        display: StrictBool | None = None,
        swing: StrictBool | None = None,
    ) -> dict[str, Any]:
        """Set one or more AC settings and return verified device readback.

        Temperature is in Celsius. Swing controls the vertical louver.
        Omitted settings are preserved. Changing a setting does not turn the unit on.
        """
        changes = {key: value for key, value in {
            "power": power,
            "temperature": temperature,
            "mode": mode,
            "fan": fan,
            "display": display,
            "swing": swing,
        }.items() if value is not None}
        return await to_thread.run_sync(control, changes)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve Typhoon's local AC controls over MCP.")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP listen address")
    parser.add_argument("--port", type=int, default=8000, help="HTTP listen port")
    args = parser.parse_args()
    create_server(args.host, args.port).run(transport=args.transport)


if __name__ == "__main__":
    main()

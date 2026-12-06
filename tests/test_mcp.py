from unittest.mock import Mock

import pytest

pytest.importorskip("mcp")

from anyio import run
from mcp.shared.memory import create_connected_server_and_client_session

from typhoon import config, mcp_server
from typhoon.errors import TyphoonError


def test_mcp_tools(monkeypatch):
    device = config.DeviceIdentity("192.0.2.10", "aa:bb:cc:dd:ee:ff")
    status = {"state": {"power": True, "temperature": 24}, "verified": True}
    updated = {"state": {"power": False, "temperature": 22.5}, "verified": True}
    factory = Mock()
    controller = factory.return_value
    controller.status.return_value = status
    controller.set.return_value = updated
    monkeypatch.setattr(mcp_server, "Controller", factory)

    async def check():
        async with create_connected_server_and_client_session(mcp_server.create_server()) as session:
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            assert set(tools) == {"get_ac_status", "set_ac"}
            assert tools["get_ac_status"].annotations.readOnlyHint is True
            assert tools["set_ac"].annotations.readOnlyHint is False

            missing = await session.call_tool("get_ac_status")
            assert missing.isError
            assert "typhoon configure" in missing.content[0].text
            factory.assert_not_called()
            config.save_config(device)

            read = await session.call_tool("get_ac_status")
            assert not read.isError
            assert read.structuredContent == status

            for arguments in ({}, {"temperature": 22.1}, {"host": "192.0.2.11"}):
                invalid = await session.call_tool("set_ac", arguments)
                assert invalid.isError
            factory.assert_called_once_with(device)
            controller.set.assert_not_called()

            write = await session.call_tool("set_ac", {"power": False, "temperature": 22.5})
            assert not write.isError
            assert write.structuredContent == updated
            controller.set.assert_called_once_with({"power": False, "temperature": 22.5})

            controller.set.side_effect = TyphoonError("The command was sent, but its verification read failed.")
            unverified = await session.call_tool("set_ac", {"display": False})
            assert unverified.isError
            assert "verification read failed" in unverified.content[0].text

    run(check)

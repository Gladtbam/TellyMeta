"""由上游 OpenAPI 文档生成的模型。"""

import pytest

from models.emby import DeviceInfo, SessionInfo
from scripts.generate_openapi_models import filter_openapi_spec


@pytest.mark.parametrize("address", ["192.0.2.1", "2001:db8::1", "::ffff:192.0.2.1"])
def test_emby_addresses_accept_ipv6(address: str):
    assert SessionInfo.model_validate({"RemoteEndPoint": address}).RemoteEndPoint
    assert DeviceInfo.model_validate({"IpAddress": address}).IpAddress


def test_generator_keeps_addresses_as_plain_strings():
    """模型每周自动重新生成，限制放宽必须写在生成脚本里才不会被覆盖。"""
    address = {"type": "string", "format": "ipv4", "nullable": True}
    created = {"type": "string", "format": "date-time"}
    session = {"properties": {"RemoteEndPoint": address, "Created": created}}
    content = {"application/json": {"schema": {"$ref": "#/components/schemas/Session"}}}
    spec = {
        "openapi": "3.0.1",
        "paths": {"/Sessions": {"get": {"responses": {"200": {"content": content}}}}},
        "components": {"schemas": {"Session": session}},
    }
    filtered, _ = filter_openapi_spec(spec, [("GET", "/Sessions")])
    fields = filtered["components"]["schemas"]["Session"]["properties"]
    assert fields["RemoteEndPoint"] == {"type": "string", "nullable": True}
    assert fields["Created"] == created

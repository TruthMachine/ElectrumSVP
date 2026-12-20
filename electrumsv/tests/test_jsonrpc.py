import pytest

from electrumsv.jsonrpc import (
    VerifyingJSONRPCServer,
    RPCAuthCredentialsInvalid,
)


def test_authenticate_rejects_empty_password():
    server = VerifyingJSONRPCServer(
        ('127.0.0.1', 0),
        rpc_user='user',
        rpc_password='',
    )
    try:
        with pytest.raises(RPCAuthCredentialsInvalid):
            server.authenticate({
                'Authorization': 'Basic dXNlcjo='
            })
    finally:
        server.server_close()

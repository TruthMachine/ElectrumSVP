"""A remote response is not evidence that a local headers file is corrupt."""

import pytest
from bitcoinx import Bitcoin

from electrumsv.headers_storage import (
    PersistentHeaders,
    HeaderChainMismatch,
)
from electrumsv import verification_utils


@pytest.mark.parametrize('response', [
    None,
    [],
    {},
    {'result': {}},
    {'result': 3},
    {'result': 'not hex'},
    {'result': '00'},
    {'error': 'unavailable'},
])
def test_bad_network_response_preserves_valid_local_headers(
        tmp_path, monkeypatch, response):
    path = tmp_path / 'headers'
    path.write_bytes(Bitcoin.genesis_header)

    monkeypatch.setattr(
        verification_utils,
        'electrum_request',
        lambda *args: response,
    )

    headers = PersistentHeaders(file_path=str(path))

    assert path.read_bytes() == Bitcoin.genesis_header
    assert not (tmp_path / 'headers.old').exists()
    assert headers.headers.longest_chain().height == 0


def test_offline_headers_never_request_remote_validation(
        tmp_path, monkeypatch):
    path = tmp_path / 'headers'
    path.write_bytes(Bitcoin.genesis_header)

    def unexpected_request(*args):
        pytest.fail('Offline header loading attempted a network request')

    monkeypatch.setattr(
        verification_utils,
        'electrum_request',
        unexpected_request,
    )

    headers = PersistentHeaders(
        file_path=str(path),
        validate_network=False,
    )

    assert headers.headers.longest_chain().height == 0


def test_header_check_rejects_two_server_mismatch(
        tmp_path, monkeypatch):
    path = tmp_path / 'headers'
    path.write_bytes(Bitcoin.genesis_header)

    servers = {
        'server1': {'s': 50002},
        'server2': {'s': 50002},
    }

    monkeypatch.setattr(
        verification_utils,
        'SERVERS',
        servers,
    )

    # Both servers report the same header, but it differs from
    # the locally stored genesis header.
    different_header = b'\x01' * 80

    def mock_request(method, params, selected_servers=None):
        assert method == 'blockchain.block.header'
        assert params == [0]
        assert len(selected_servers) == 1
        return {'result': different_header.hex()}

    monkeypatch.setattr(
        verification_utils,
        'electrum_request',
        mock_request,
    )

    with pytest.raises(HeaderChainMismatch):
        PersistentHeaders(file_path=str(path))

    # A confirmed network mismatch must not silently overwrite
    # the existing local headers.
    assert path.read_bytes() == Bitcoin.genesis_header
    assert not (tmp_path / 'headers.old').exists()

# ElectrumSV - lightweight Bitcoin SV client
# Copyright (C) 2019-2020 The ElectrumSV Developers
# Copyright (c) 2011-2016 Thomas Voegtlin
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation files
# (the "Software"), to deal in the Software without restriction,
# including without limitation the rights to use, copy, modify, merge,
# publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS
# BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN
# ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
# CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.



import asyncio
from collections import defaultdict
from contextlib import suppress
from enum import IntEnum
from functools import partial
import os
import random
import re
import ssl
import stat
import time
from typing import Any, Dict, List, Optional, TYPE_CHECKING, Tuple



import certifi
from aiorpcx import (
    connect_rs, RPCSession, Request, Notification, BatchError, RPCError, CancelledError, SOCKSError,
    TaskTimeout, TaskGroup, handler_invocation, sleep, ignore_after, timeout_after,
    SOCKS4a, SOCKS5, SOCKSProxy, SOCKSUserAuth, NewlineFramer, ReplyAndDisconnect
)
from bitcoinx import (
    MissingHeader, IncorrectBits, InsufficientPoW, hex_str_to_hash, hash_to_hex_str,
    sha256, double_sha256
)





from .app_state import app_state
from .bitcoin import scripthash_hex
from .decoy_collector import DecoyCollector
from .decoy_manager import DecoyManager
from .constants import (
    AccountType,
    CHANGE_SUBPATH,
    RECEIVING_SUBPATH,
    ScriptType,
    TxFlags,
)
from .i18n import _
from .logs import logs
from .transaction import Transaction
from .util import chunks, JSON, protocol_tuple, TriggeredCallbacks, version_string
from .networks import Net
import json

from typing import Union
from electrumsv.headers_storage import PersistentHeaders
from bitcoinx.headers import deserialized_header, Headers, Header, Chain, Network


import logging


import shutil
import sys
import logging
from bitcoinx import Bitcoin
from bitcoinx.errors import MissingHeader




from .version import PACKAGE_VERSION, PROTOCOL_MIN, PROTOCOL_MAX


if TYPE_CHECKING:
    from .wallet import AbstractAccount, Wallet



#Network.deserialized_header = staticmethod(deserialized_header)



logger = logs.get_logger("network")

HEADER_SIZE = 80
DECOY_SUBSCRIPTION_COUNT = 20
ONE_MINUTE = 60
ONE_DAY = 24 * 3600
HEADERS_SUBSCRIBE = 'blockchain.headers.subscribe'
REQUEST_MERKLE_PROOF = 'blockchain.transaction.get_merkle'
SCRIPTHASH_HISTORY = 'blockchain.scripthash.get_history'
SCRIPTHASH_SUBSCRIBE = 'blockchain.scripthash.subscribe'
SCRIPTHASH_UNSUBSCRIBE = 'blockchain.scripthash.unsubscribe'
BROADCAST_TX_MSG_LIST = (
    ('dust', _('very small "dust" payments')),
    (('Missing inputs', 'Inputs unavailable', 'bad-txns-inputs-spent'),
     _('missing, already-spent, or otherwise invalid coins')),
    ('insufficient priority', _('insufficient fees or priority')),
    ('bad-txns-premature-spend-of-coinbase', _('attempt to spend an unmatured coinbase')),
    (('txn-already-in-mempool', 'txn-already-known'),
     _("it already exists in the server's mempool")),
    ('txn-mempool-conflict', _("it conflicts with one already in the server's mempool")),
    ('bad-txns-nonstandard-inputs', _('use of non-standard input scripts')),
    ('absurdly-high-fee', _('fee is absurdly high')),
    ('non-mandatory-script-verify-flag', _('the script fails verification')),
    ('tx-size', _('transaction is too large')),
    ('scriptsig-size', _('it contains an oversized script')),
    ('scriptpubkey', _('it contains a non-standard signature')),
    ('bare-multisig', _('it contains a bare multisig input')),
    ('multi-op-return', _('it contains more than 1 OP_RETURN input')),
    ('scriptsig-not-pushonly', _('a scriptsig is not simply data')),
    ('bad-txns-nonfinal', _("transaction is not final"))
)

# Strip out bad servers.
# 20230522 satoshi.vision.cash is pruned, will not provide correct state for older
#     transactions.
BAD_SERVER_HOSTS = { "satoshi.vision.cash" }



# Determine preloaded headers path

if getattr(sys, 'frozen', False):
    # Handle both PyInstaller (_MEIPASS) and py2app (__file__ inside bundle)
    if hasattr(sys, '_MEIPASS'):
        # PyInstaller / AppImage builds
        BASE_PATH = os.path.join(sys._MEIPASS, 'usr', 'share')
    else:
        # py2app or macOS .app bundle
        app_path = os.path.abspath(os.path.dirname(sys.executable))
        BASE_PATH = os.path.join(app_path, 'Resources', 'share')
else:
    # Running from source
    BASE_PATH = os.path.join(os.path.dirname(__file__), 'resources')

PRELOADED_HEADERS = os.path.join(BASE_PATH, 'headersloaded', 'headers')




def load_custom_headers(path: str):
    """Load binary 80-byte headers into app_state.headers"""
    from bitcoinx import Headers

    headers = Headers()
    with open(path, "rb") as f:
        raw = f.read()
    count = len(raw) // 80
    for i in range(count):
        header = raw[i*80 : (i+1)*80]
        headers.connect(header)
    app_state.headers = headers
    return headers


def broadcast_failure_reason(exception):
    if isinstance(exception, RPCError):
        msg = exception.message
        for in_msgs, out_msg in BROADCAST_TX_MSG_LIST:
            if isinstance(in_msgs, str):
                in_msgs = (in_msgs, )
            if any(in_msg in msg for in_msg in in_msgs):
                return out_msg
    return _('reason unknown')


class SwitchReason(IntEnum):
    '''The reason the main server was changed.'''
    disconnected = 0
    lagging = 1
    user_set = 2


def _require_list(obj):
    assert isinstance(obj, (tuple, list))
    return obj


def _require_number(obj):
    assert isinstance(obj, (int, float))
    return obj


def _require_string(obj):
    assert isinstance(obj, str)
    return obj


def _history_status(history) -> Optional[str]:
    if not history:
        return None
    status = ''.join(f'{tx_id}:{tx_height}:' for tx_id, tx_height in history)
    return sha256(status.encode()).hex()


def _root_from_proof(hash, branch, index):
    '''From ElectrumX.'''
    for elt in branch:
        if index & 1:
            hash = double_sha256(elt + hash)
        else:
            hash = double_sha256(hash + elt)
        index >>= 1
    if index:
        raise ValueError(f'index {index} out of range for proof of length {len(branch)}')
    return hash


class DisconnectSessionError(Exception):

    def __init__(self, reason, *, blacklist=False):
        super().__init__(reason)
        self.blacklist = False


class SVServerState:
    '''The run-time state of an SVServer.'''

    def __init__(self):
        self.banner = ''
        self.donation_address = ''
        self.last_try = 0
        self.last_good = 0
        self.last_blacklisted = 0
        self.retry_delay = 0

    def can_retry(self, now):
        return not self.is_blacklisted(now) and self.last_try + self.retry_delay < now

    def is_blacklisted(self, now):
        return self.last_blacklisted > now - ONE_DAY

    def to_json(self):
        return {
            'last_try': int(self.last_try),
            'last_good': int(self.last_good),
            'last_blacklisted': int(self.last_blacklisted),
        }

    @classmethod
    def from_json(cls, dct):
        result = cls()
        for attr, value in dct.items():
            setattr(result, attr, value)
        return result

    def __str__(self):
        return str(self.to_json())



class SVServer:
    '''A smart wrapper around a (host, port, protocol) tuple with automatic retry on connect.'''

    all_servers: Dict[Tuple[str, int, str], 'SVServer'] = {}

    def __init__(self, host, port, protocol):
        if not isinstance(host, str) or not host:
            raise ValueError(f'bad host: {host}')
        if not isinstance(port, int):
            raise ValueError(f'bad port: {port}')
        if protocol not in 'st':
            raise ValueError(f'unknown protocol: {protocol}')
        key = (host, port, protocol)
        assert key not in SVServer.all_servers
        SVServer.all_servers[key] = self
        self.host = host
        self.port = port
        self.protocol = protocol
        self.state = SVServerState()

    @classmethod
    def unique(cls, host, port, protocol):
        if isinstance(port, str):
            with suppress(ValueError):
                port = int(port)
        key = (host, port, protocol)
        obj = cls.all_servers.get(key)
        if not obj:
            obj = cls(host, port, protocol)
        return obj

    def _sslc(self):
        if self.protocol != 's':
            return None

        if app_state.config.get('verify_tls_certificates', False):
            return ssl.create_default_context(cafile=certifi.where())

        return ssl.SSLContext(ssl.PROTOCOL_TLS)

    def _connector(self, session_factory, proxy):
        return connect_rs(
            self.host,
            self.port,
            proxy=proxy,
            session_factory=session_factory,
            ssl=self._sslc()
        )

    def _logger(self, n):
        logger_name = f'[{self.host}:{self.port} {self.protocol_text()} #{n}]'
        return logs.get_logger(logger_name)

    def to_json(self):
        return (self.host, self.port, self.protocol, self.state)

    @classmethod
    def from_string(cls, s):
        parts = s.split(':', 3)
        return cls.unique(*parts)

    @classmethod
    def from_json(cls, hpps):
        host, port, protocol, state = hpps
        result = cls.unique(host, port, protocol)
        result.state = state
        return result


    async def connect(self, network, n):
        """Connect to server with automatic retry."""
        logger = self._logger(n)
        logger.info('connecting...')

        self.state.last_try = time.time()
        session_factory = partial(SVSession, network, self, logger)

        for attempt in range(6):
            try:
                async with self._connector(session_factory, proxy=network.proxy) as session:
                    try:
                        await session.run()
                        break
                    except DisconnectSessionError as error:
                        await session.disconnect(str(error), blacklist=error.blacklist)
                    except (RPCError, BatchError, TaskTimeout) as error:
                        error_text = str(error).lower()
                        await session.disconnect(str(error))

                        if 'excessive resource usage' in error_text:
                            self.state.retry_delay = min(
                                300, max(30, self.state.retry_delay * 2)
                            )
                            self.state.last_try = time.time()
                            logger.warning(
                                f'server rejected requests due to excessive resource '
                                f'usage; retrying in {self.state.retry_delay} seconds'
                            )
                            return
            except (OSError, ssl.SSLError, SOCKSError) as e:
                logger.debug(f'Connection attempt {attempt+1} failed: {e}')
                await sleep(10)
        else:
            self.state.retry_delay = min(
                300, max(30, self.state.retry_delay * 2)
            )
            self.state.last_try = time.time()

            logger.warning(
                f'all connection attempts failed; '
                f'retrying in {self.state.retry_delay} seconds'
            )

        logger.info('disconnected')


    def protocol_text(self):
        return 'SSL' if self.protocol == 's' else 'TCP'

    def __repr__(self):
        return f'SVServer("{self.host}", {self.port}, "{self.protocol}")'

    def __str__(self):
        return str(self.to_json()[:3])


class SVUserAuth(SOCKSUserAuth):
    def __repr__(self):
        # So its safe in logs, etc.  Also used in proxy comparisons.
        hash_str = sha256(str((self.username, self.password)).encode())[:8].hex()
        return f'{self.__class__.__name__}({hash_str})'


class SVProxy(SOCKSProxy):
    '''Encapsulates a SOCKS proxy.'''

    kinds = {'SOCKS4' : SOCKS4a, 'SOCKS5': SOCKS5}

    def __init__(self, address, kind, auth):
        protocol = self.kinds.get(kind.upper())
        if not protocol:
            raise ValueError(f'invalid proxy kind: {kind}')
        # This class is serialised using `util.JSON` hooks, this is not possible for `SVUserAuth`
        # as that is naturally serialisable via `json.dumps` and the hook is not called.
        if isinstance(auth, list):
            auth = SVUserAuth(*auth)
        super().__init__(address, protocol, auth)

    def to_json(self):
        return (str(self.address), self.kind(), self.auth)

    @classmethod
    def from_json(cls, obj):
        return cls(*obj)

    @classmethod
    def from_string(cls, obj):
        # Backwards compatibility
        try:
            kind, host, port, username, password = obj.split(':', 5)
            return cls((host, port), kind, SVUserAuth(username, password))
        except Exception:
            return None

    def kind(self):
        return 'SOCKS4' if self.protocol is SOCKS4a else 'SOCKS5'

    def host(self):
        return self.address.host

    def port(self):
        return self.address.port

    def username(self):
        return self.auth.username if self.auth else ''

    def password(self):
        return self.auth.password if self.auth else ''

    def __str__(self):
        return ', '.join((repr(self.address), self.kind(), repr(self.auth)))


class SVSession(RPCSession):

    ca_path = certifi.where()
    _connecting_tips: Dict[bytes, asyncio.Event] = {}
    _need_checkpoint_headers = False
    # account -> list of script hashes.  Also acts as a list of registered accounts
    _subs_by_account: Dict['AbstractAccount', List[str]] = {}
    # script_hash -> (keyinstance_id, script_type)
    _keyinstance_map: Dict[str, Tuple[int, ScriptType]] = {}

    def __init__(self, network, server, logger, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._handlers = {}
        self._decoy_hashes = set()
        self._network = network
        self._closed_event = app_state.async_.event()
        # These attributes are intended to part of the external API
        self.chain = None
        self.logger = logger
        self.server = server
        self.tip = None
        self.ptuple = (0, )
        self.server_features = {}
        self.history_pages_supported = False
        self._history_pages_diagnostic_done = False
        self.network = network


    # Override RPCSession's estimator: outgoing concurrency is limited per
    # message/batch, not per individual RPC request within a batch. Record
    # one timing sample per completed message so large batches do not
    # artificially inflate the concurrency target.
    async def _send_concurrent(self, message, future, request_count):
        '''Send one RPC message and measure its round-trip time.'''
        async with self._outgoing_concurrency:
            send_time = await self._send_message(message)
            try:
                async with timeout_after(self.sent_request_timeout):
                    return await future
            finally:
                time_taken = max(0, time.time() - send_time)
                self._req_times.append(time_taken)

                if len(self._req_times) >= self.recalibrate_count:
                    self._recalc_concurrency()


    @property
    def tip(self):
        # fallback to network tip if session has no headers yet
        if getattr(self, '_tip', None) is None:
            if getattr(self, 'headers', None) and self.headers.longest_chain():
                self._tip = self.headers.longest_chain().tip()
            elif getattr(self, 'network', None) and getattr(self.network, '_tip', None):
                self._tip = self.network._tip
        return self._tip

    @tip.setter
    def tip(self, value):
        self._tip = value




    def set_throttled(self, flag: bool) -> None:
        if flag:
            RPCSession.recalibrate_count = 30
        else:
            RPCSession.recalibrate_count = 10000000000

    def get_current_outgoing_concurrency_target(self) -> int:
        return self._outgoing_concurrency.max_concurrent

    def default_framer(self) -> NewlineFramer:
        max_size = app_state.electrumx_message_size_limit()*1024*1024
        return NewlineFramer(max_size=max_size)


    #Check is left over, but after bitcoinx 0.9.0, instead now using preloaded headers file
    @classmethod
    def _required_checkpoint_headers(cls):
        """
        Returns (start_height, count) needed to supply the DAA window ending at the
        checkpoint. Uses Net.CHECKPOINT dict.
        """
        if cls._need_checkpoint_headers:
            headers_obj = app_state.headers
            chain = headers_obj.longest_chain()
            checkpoint = Net.CHECKPOINT
            cp_height = checkpoint['height']
            if cp_height == 0:
                cls._need_checkpoint_headers = False
            else:
                # We need roughly the 146 headers before the checkpoint to validate DAA.
                start = max(0, cp_height - 146)
                for h in range(start, cp_height):
                    try:
                        # chain.header_at_height raises MissingHeader if absent
                        chain.header_at_height(h)
                    except MissingHeader:
                        # first missing header; ask for the remainder up to checkpoint
                        return h, cp_height - h
                # all present
                cls._need_checkpoint_headers = False
        return 0, 0



    async def _connect_header(self, raw_header, height):
        try:
            if isinstance(raw_header, str):
                raw_header = bytes.fromhex(raw_header)

            header = deserialized_header(raw_header, height)

            try:
                chain = self.headers.connect(raw_header)
                # --- persist to disk immediately ---
                if hasattr(self.headers, "flush"):
                    self.headers.flush()
            except MissingHeader as mh:
                self.logger.warning(f"Cannot connect header at height {height}: missing parent {mh}")
                return None

            return header, chain

        except Exception as e:
            self.logger.warning(f"Failed to connect header at height {height}: {repr(e)}")
            return None







    def _connect_chunk(self, headers_obj, raw_chunk, start_height):
        HEADER_SIZE = 80
        count = len(raw_chunk) // HEADER_SIZE

        self.logger.debug(
            "\n========== CONNECT CHUNK ==========\n"
            "start height : %d\n"
            "header count : %d",
            start_height,
            count,
        )

        for i in range(count):
            raw_header = raw_chunk[i * HEADER_SIZE:(i + 1) * HEADER_SIZE]
            height = start_height + i

            header = deserialized_header(raw_header, height)

            try:
                # ------------------------------------------------------
                # Get the current longest chain.
                # ------------------------------------------------------
                longest = headers_obj.longest_chain()

                if longest is None:
                    raise RuntimeError(
                        f"NO LONGEST CHAIN before connecting height {height}"
                    )

                # ------------------------------------------------------
                # SAFETY CHECK:
                #
                # Never write to a height which is already populated.
                #
                # Same header:
                #     Already have it -> safely skip.
                #
                # Different header:
                #     Conflicting chain -> reject it.
                #
                # This is deliberately checked BEFORE calling
                # headers_obj.connect().
                # ------------------------------------------------------
                if height <= longest.height:
                    existing_header = headers_obj.header_at_height(
                        longest,
                        height,
                    )

                    if existing_header.hash == header.hash:
                        self.logger.debug(
                            "HEADER ALREADY PRESENT"
                            "\n  height : %d"
                            "\n  hash   : %s",
                            height,
                            existing_header.hash.hex(),
                        )
                        continue

                    raise RuntimeError(
                        f"HEIGHT ALREADY OCCUPIED at height {height}: "
                        f"existing={existing_header.hash.hex()} "
                        f"incoming={header.hash.hex()}"
                    )

                # ------------------------------------------------------
                # SAFETY CHECK:
                #
                # A new header must point to the header immediately
                # preceding it in our existing chain.
                #
                # This prevents a bad/corrupt header from being appended
                # to the wrong chain.
                # ------------------------------------------------------
                if height > 0:
                    previous_header = headers_obj.header_at_height(
                        longest,
                        height - 1,
                    )

                    if header.prev_hash != previous_header.hash:
                        raise RuntimeError(
                            f"PREV HASH MISMATCH at height {height}: "
                            f"expected previous hash "
                            f"{previous_header.hash.hex()}, "
                            f"got {header.prev_hash.hex()}"
                        )

                # ------------------------------------------------------
                # Connect the new header.
                # ------------------------------------------------------
                chain = headers_obj.connect(
                    raw_header,
                    check_work=True,
                )

                # ------------------------------------------------------
                # READ-BACK SAFETY CHECK:
                #
                # Verify that BitcoinX actually stored the header
                # we supplied.
                # ------------------------------------------------------
                longest = headers_obj.longest_chain()

                if longest is None:
                    raise RuntimeError(
                        f"NO LONGEST CHAIN after connecting height {height}"
                    )

                stored_header = headers_obj.header_at_height(
                    longest,
                    height,
                )

                if stored_header.hash != header.hash:
                    raise RuntimeError(
                        f"READ-BACK HASH MISMATCH at height {height}: "
                        f"supplied={header.hash.hex()} "
                        f"stored={stored_header.hash.hex()}"
                    )

                if stored_header.prev_hash != header.prev_hash:
                    raise RuntimeError(
                        f"READ-BACK PREV HASH MISMATCH at height {height}: "
                        f"supplied={header.prev_hash.hex()} "
                        f"stored={stored_header.prev_hash.hex()}"
                    )


            except Exception:
                self.logger.exception(
                    "\nFAILED CONNECTING HEADER"
                    "\nheight : %d"
                    "\nhash   : %s"
                    "\nprev   : %s",
                    height,
                    header.hash.hex(),
                    header.prev_hash.hex(),
                )

                # ------------------------------------------------------
                # Show chain state at the point of failure.
                # ------------------------------------------------------
                try:
                    longest = headers_obj.longest_chain()

                    if longest:
                        tip_header = longest.tip()

                        self.logger.warning(
                            "\nLongest chain at failure"
                            "\nheight : %d"
                            "\nhash   : %s",
                            longest.height,
                            tip_header.hash.hex(),
                        )

                except Exception:
                    self.logger.exception(
                        "Could not inspect longest chain"
                    )

                raise

        # --------------------------------------------------------------
        # Flush only after the entire chunk has been processed.
        # --------------------------------------------------------------
        if hasattr(headers_obj, "flush"):
            headers_obj.flush()
            self.logger.debug("headers flushed")

        longest = headers_obj.longest_chain()

        self.logger.debug(
            "========== END CHUNK ==========\n"
            "longest chain tip : %d",
            longest.height if longest else -1,
        )

        return longest





    @classmethod
    def _log_missing_header(cls, height, expected):
        logger = getattr(cls, 'logger', print)
        logger.debug(f'MissingHeader: expected {expected}, got {height}')

    @classmethod
    def _log_prev_hash_mismatch(cls, height, raw_header, prev_raw):

        logger = getattr(cls, 'logger', print)
        logger.debug(f'PrevHash mismatch at {height}')
        #logger = getattr(cls, 'logger', print)
        #logger.debug(f'PrevHash mismatch at {height}: '
                     #f'{hash_to_hex_str(Net.COIN.header_hash(raw_header))} '
                     #f'prev {hash_to_hex_str(Net.COIN.header_hash(prev_raw))}')


    async def _negotiate_protocol(self):
        '''Raises: RPCError, TaskTimeout'''
        method = 'server.version'
        args = (PACKAGE_VERSION, [ version_string(PROTOCOL_MIN), version_string(PROTOCOL_MAX) ])
        try:
            server_string, protocol_string = await self.send_request(method, args)
            self.logger.debug(f'server string: {server_string}')
            self.logger.debug(f'negotiated protocol: {protocol_string}')
            self.ptuple = protocol_tuple(protocol_string)
            assert PROTOCOL_MIN <= self.ptuple <= PROTOCOL_MAX
        except (AssertionError, ValueError) as e:
            raise DisconnectSessionError(f'{method} failed: {e}', blacklist=True)


    async def _send_request_with_timeout(self, method, args=(), timeout=300):
        '''Send one RPC request using a custom response timeout.'''
        message, future = self.connection.send_request(Request(method, args))

        async with self._outgoing_concurrency:
            send_time = await self._send_message(message)
            try:
                async with timeout_after(timeout):
                    return await future
            finally:
                time_taken = max(0, time.time() - send_time)
                self._req_times.append(time_taken)

                if len(self._req_times) >= self.recalibrate_count:
                    self._recalc_concurrency()



    async def _negotiate_features(self):
        '''Detect optional server extensions.'''
        try:
            features = await self.send_request('server.features', [])
        except (RPCError, TaskTimeout) as e:
            self.logger.debug(f'server.features unavailable: {e}')
            return

        if not isinstance(features, dict):
            self.logger.warning('server.features returned an unexpected response')
            return

        self.server_features = features
        extensions = features.get('extensions', {})

        self.history_pages_supported = (
            isinstance(extensions, dict) and
            bool(extensions.get('history_pages'))
        )

        self.logger.info(
            f'history pagination supported: {self.history_pages_supported}'
        )


    async def _get_checkpoint_headers(self):
        '''Raises: RPCError, TaskTimeout'''
        while True:
            start_height, count = self._required_checkpoint_headers()
            if not count:
                break
            logger.info(f'{count:,d} checkpoint headers needed')
            await self._request_chunk(start_height, count)

    async def _request_chunk(self, height, count):
        """
        Request headers from server via blockchain.block.headers.
        Preserve behavior: if request crosses checkpoint, server may omit proof (cp_arg=0).
        Returns last height connected.
        """
        self.logger.info(f'requesting {count:,d} headers from height {height:,d}')

        method = 'blockchain.block.headers'
        checkpoint_height = Net.CHECKPOINT['height']

        # if the request crosses or reaches checkpoint, ask server to omit proof (0)
        cp_arg = 0 if (height + count) >= checkpoint_height else checkpoint_height

        try:
            result = await self.send_request(method, (height, count, cp_arg))

            rec_count = result['count']
            last_height = height + rec_count - 1

            if rec_count == 0:
                return height - 1

            if count != rec_count:
                self.logger.info(f'received just {rec_count:,d} headers')

            raw_chunk = bytes.fromhex(result['hex'])

            HEADER_SIZE = 80
            assert len(raw_chunk) == HEADER_SIZE * rec_count

            # ----------------------------------------------------------
            # DEBUG: only log the chunks we care about
            # ----------------------------------------------------------
            if height in (945505, 946505, 947521):
                first_raw = raw_chunk[:HEADER_SIZE]
                last_raw = raw_chunk[-HEADER_SIZE:]

                first_header = deserialized_header(first_raw, height)
                last_header = deserialized_header(last_raw, last_height)

                self.logger.warning(
                    "\n========== RAW CHUNK =========="
                    "\nserver       : %s"
                    "\nstart height : %d"
                    "\nend height   : %d"
                    "\ncount        : %d"
                    "\n"
                    "\nFIRST HEADER"
                    "\nheight : %d"
                    "\nhash   : %s"
                    "\nprev   : %s"
                    "\n"
                    "\nLAST HEADER"
                    "\nheight : %d"
                    "\nhash   : %s"
                    "\nprev   : %s"
                    "\n===============================",
                    self,
                    height,
                    last_height,
                    rec_count,
                    height,
                    first_header.hash.hex(),
                    first_header.prev_hash.hex(),
                    last_height,
                    last_header.hash.hex(),
                    last_header.prev_hash.hex(),
                )

            if cp_arg:
                # server returned proof for the tail header
                hex_root = result['root']
                branch = [hex_str_to_hash(item) for item in result['branch']]
                tail_raw = raw_chunk[-HEADER_SIZE:]
                self._check_header_proof(hex_root, branch, tail_raw, last_height)

            # Attempt to append the chunk; will raise MissingHeader if it doesn't continue the tip.
            self.logger.warning(
                "Downloading chunk starting at height %d",
                height,
            )

            self.chain = self._connect_chunk(
                app_state.headers,
                raw_chunk,
                height,
            )

        except (
            AssertionError,
            KeyError,
            TypeError,
            ValueError,
            IncorrectBits,
            InsufficientPoW,
            MissingHeader,
        ) as e:
            raise DisconnectSessionError(f'{method} failed: {e}', blacklist=True)

        self.logger.info(
            f'connected {rec_count:,d} headers up to height {last_height:,d}'
        )

        return last_height



    async def _subscribe_headers(self):
        if not hasattr(self, 'headers'):
            self.headers = app_state.headers

        local_tip_height = self.headers.tip.height
        self.logger.info(f"FORCE SUBSCRIBE HEADERS: local tip={local_tip_height}")

        try:
            cp_height = Net.CHECKPOINT['height']
            if local_tip_height < cp_height:
                self.logger.info(f"Local tip {local_tip_height} below checkpoint, requesting headers...")
                await self._network.request_headers_from_checkpoint(self)

            # register the notify handler once
            self._handlers['blockchain.headers.subscribe'] = self._on_new_tip

            # send initial subscribe request
            result = await self.send_request('blockchain.headers.subscribe')
            tip_json = result if isinstance(result, dict) else {
                'hex': result['hex'],
                'height': result['height']
            }
            tip_header = deserialized_header(bytes.fromhex(tip_json['hex']), tip_json['height'])

            if self.headers.tip.height < tip_header.height:
                await self._catch_up_to_tip_throttled(tip_header)
                #await self._catch_up_to_tip(tip_header)

            # --- NEW: push local tip to GUI immediately ---
            if self.headers.tip.height > 0:
                chain_tip = self.headers.tip
                latest_header = chain_tip.header_at_height(chain_tip.height)
                await self._on_new_tip({
                    'hex': latest_header.raw.hex(),
                    'height': latest_header.height
                })

        except Exception as e:
            self.logger.warning(f"Error during header subscription: {e}")


    def _secs_to_next_ping(self):
        return self.last_send + 300 - time.time()

    async def _ping_loop(self):
        '''Raises: RPCError, TaskTimeout'''
        method = 'server.ping'
        while True:
            await sleep(self._secs_to_next_ping())
            if self._secs_to_next_ping() < 1:
                self.logger.debug(f'sending {method}')
                await self.send_request(method)

    def _check_header_proof(self, hex_root, branch, raw_header, height):
        '''Raises: DisconnectSessionError'''
        expected_root = Net.VERIFICATION_BLOCK_MERKLE_ROOT
        if hex_root != expected_root:
            raise DisconnectSessionError(f'bad header merkle root {hex_root} expected '
                                         f'{expected_root}', blacklist=True)
        header = deserialized_header(raw_header, height)
        proven_root = hash_to_hex_str(_root_from_proof(header.hash, branch, height))
        if proven_root != expected_root:
            raise DisconnectSessionError(f'invalid header proof {proven_root} expected '
                                         f'{expected_root}', blacklist=True)
        self.logger.debug(f'good header proof for height {height}')




    async def _on_new_tip(self, json_tip):
        """
        Called when the server sends a new tip (or returns it from subscription).
        Connects the new tip to the local chain, respecting checkpoint rules.
        Updates self.tip and self.chain even if _connect_header returns None.
        """
        try:
            raw_header = json_tip['hex']  # may be hex string
            height = json_tip['height']
            assert isinstance(height, int), "height must be an integer"
        except Exception as e:
            raise DisconnectSessionError(f"Error parsing tip: {e} {json_tip}")

        cp_height = Net.CHECKPOINT['height']
        if height < cp_height:
            raise DisconnectSessionError(f"Server tip height {height:,d} below checkpoint")

        # Reset tip and chain
        self.tip = None
        self.chain = None

        # Attempt to connect tip
        try:
            result = await self._connect_header(raw_header, height)
            if result is not None:
                success, chain = result
            else:
                success, chain = False, None
        except Exception as e:
            self.logger.warning(f"_connect_header failed at height {height:,d}: {e}")
            success, chain = False, None

        if success:
            self.logger.debug(f"Connected tip at height {height:,d}")
            longest = app_state.headers.longest_chain()
            self.tip = longest.header_at_height(height)
            self.chain = longest
            self._network.check_main_chain_event.set()
            return

        # Fallback: catch up from checkpoint
        self.logger.debug(f"Tip at height {height:,d} not connectable, starting catch-up")
        try:
            tip_obj = deserialized_header(
                bytes.fromhex(raw_header), height
            )
            await self._catch_up_to_tip_throttled(tip_obj)
        except DisconnectSessionError:
            raise

        except Exception as e:
            self.logger.warning(f"Error during header subscription: {e}")


        # Always update tip and chain after catch-up
        longest = app_state.headers.longest_chain()
        if longest:
            self.tip = longest.tip()
            self.chain = longest

    async def _catch_up_to_tip_throttled(self, tip):
        '''Raises: DisconnectSessionError, BatchError, TaskTimeout'''
        # Avoid thundering herd effect by having one session catch up per tip

        done_event = SVSession._connecting_tips.get(tip.raw)

        self.logger.warning(
            "\n===== THROTTLE ====="
            "\nsession : %s"
            "\nkey     : %s"
            "\nwaiting : %s",
            id(self),
            tip.raw.hex(),
            done_event is not None,
        )

        if done_event:
            self.logger.warning(
                "WAITING on existing throttle entry for %s",
                tip.raw.hex(),
            )
            await done_event.wait()

            local_tip_height = app_state.headers.tip.height

            if local_tip_height < tip.height:
                raise DisconnectSessionError(
                    f"Another session failed to catch up headers: "
                    f"local tip={local_tip_height}, "
                    f"required tip={tip.height}"
                )
        else:
            self.logger.warning(
                "CREATED throttle entry for %s",
                tip.raw.hex(),
            )

            SVSession._connecting_tips[tip.raw] = app_state.async_.event()

            try:
                await self._catch_up_to_tip(tip)
            finally:
                SVSession._connecting_tips.pop(tip.raw).set()
                self.logger.warning(
                    "RELEASED throttle entry for %s",
                    tip.raw.hex(),
                )



    async def _catch_up_to_tip(self, tip):
        """Catch up local headers to the server tip."""
        headers_obj = app_state.headers
        local_tip_height = headers_obj.tip.height
        remote_tip_height = tip.height

        self.logger.debug(
            "\n========== CATCH UP START =========="
            "\nlocal tip  : %d"
            "\nremote tip : %d",
            local_tip_height,
            remote_tip_height,
        )

        while local_tip_height < remote_tip_height:
            chunk_size = min(2016, remote_tip_height - local_tip_height)

            self.logger.debug(
                "\nCATCH-UP ITERATION"
                "\nrequest start : %d"
                "\nrequest count : %d"
                "\ncurrent local : %d"
                "\nremote tip    : %d",
                local_tip_height + 1,
                chunk_size,
                local_tip_height,
                remote_tip_height,
            )

            last_height = await self._request_chunk(
                local_tip_height + 1,
                chunk_size,
            )

            new_tip = headers_obj.tip.height

            self.logger.debug(
                "Header chunk returned last_height=%d; actual local tip=%d",
                last_height,
                new_tip,
            )

            if new_tip <= local_tip_height:
                raise DisconnectSessionError(
                    f"Header catch-up made no progress: "
                    f"local tip={local_tip_height}, "
                    f"remote tip={remote_tip_height}, "
                    f"requested {local_tip_height + 1}-{local_tip_height + chunk_size}"
                )

            local_tip_height = new_tip

        self.logger.warning(
            "========== CATCH UP END =========="
            "\nfinal local tip : %d",
            local_tip_height,
        )




    async def _subscribe_to_script_hash(self, script_hash: str) -> bool:
        '''Subscribe to a script hash, retrying temporary server failures.'''

        for attempt in range(3):
            await self._network._wait_for_rate_limit()

            try:
                status = await self.send_request(
                    SCRIPTHASH_SUBSCRIBE, [script_hash]
                )
                await self._on_queue_status_changed(script_hash, status)
                return True

            except (TaskTimeout, RPCError) as e:
                if "rate limit exceeded" in str(e).lower():
                    self._network._record_rate_limit(self)
                    await self._network._wait_for_rate_limit()
                elif attempt < 2:
                    await sleep(2)

                if attempt == 2:
                    self.logger.warning(
                        f'failed to subscribe to script hash {script_hash} '
                        f'after 3 attempts: {e}'
                    )
                    return False

                self.logger.warning(
                    f'script hash subscription failed for {script_hash}; '
                    f'retrying ({attempt + 1}/3): {e}'
                )

        return False



    async def subscribe_to_decoys(self, script_hashes):
        """Subscribe to decoy hashes without queueing wallet status updates."""
        self._handlers[SCRIPTHASH_SUBSCRIBE] = self._on_queue_status_changed

        # Do not subscribe to hashes already registered by the wallet.
        wallet_hashes = set(self._keyinstance_map)
        decoy_hashes = [
            script_hash for script_hash in script_hashes
            if script_hash not in wallet_hashes
        ]

        self._decoy_hashes.update(decoy_hashes)

        failed_hashes = await self._subscribe_to_script_hashes(decoy_hashes)

        if failed_hashes:
            self.logger.warning(
                f'{len(failed_hashes)} of {len(decoy_hashes)} '
                f'decoy subscriptions failed'
            )
        return failed_hashes

    async def _unsubscribe_from_script_hash(self, script_hash: str) -> bool:
        return await self.send_request(SCRIPTHASH_UNSUBSCRIBE, [script_hash])

    async def _process_history_result(self, script_hash: str, status: str,
            keyinstance_id: int, script_type: ScriptType, accounts, result) -> None:
        self.logger.debug(
            f'received history of {keyinstance_id} length {len(result)}'
        )
        try:
            history = [(item['tx_hash'], item['height']) for item in result]
            tx_fees = {item['tx_hash']: item['fee'] for item in result if 'fee' in item}
            # Check that txids are unique
            assert len(set(tx_hash for tx_hash, tx_height in history)) == len(history), \
                f'server history for {keyinstance_id} has duplicate transactions'
        except (AssertionError, KeyError) as e:
            self._network._on_status_queue.put_nowait((script_hash, status))  # re-queue
            raise DisconnectSessionError(f'bad history returned: {e}')

        # Check the status; it can change legitimately between initial notification and
        # history request
        hstatus = _history_status(history)
        if hstatus != status:
            self.logger.warning(
                f'history status mismatch {hstatus} vs {status} for {keyinstance_id}')

        for account in accounts:
            old_history = account.get_key_history(keyinstance_id, script_type)

            if history != old_history:
                self.logger.debug(
                    "history changed for keyinstance %d: new=%d old=%d",
                    keyinstance_id, len(history), len(old_history)
                )

            await account.set_key_history(keyinstance_id, script_type, history, tx_fees)


    def _prepare_history_update(self, script_hash: str, status: str):
        """Return the key and accounts needing updated history, or None."""
        keydata = self._keyinstance_map.get(script_hash)
        if keydata is None:
            self.logger.error(
                f'received status notification for unsubscribed {script_hash}'
            )
            return None

        keyinstance_id, script_type = keydata

        accounts = [
            account for account, subs in self._subs_by_account.items()
            if script_hash in subs and
            _history_status(
                account.get_key_history(keyinstance_id, script_type)
            ) != status
        ]

        if not accounts:
            return None

        return keyinstance_id, script_type, accounts


    def _record_history_timeouts(self, count: int) -> None:
        """Aggregate history request timeout messages."""
        now = time.monotonic()
        self._history_timeout_count = getattr(
            self, '_history_timeout_count', 0
        ) + count
        last_log = getattr(self, '_history_timeout_last_log', 0)

        if now - last_log >= 30:
            count = self._history_timeout_count
            self._history_timeout_count = 0
            self._history_timeout_last_log = now

            self.logger.warning(
                'Script history requests timed out: %d in the last '
                'reporting interval',
                count
            )



    async def _process_status_batch(self, notifications) -> None:
        """Fetch and process history for a batch of status notifications."""
        # Keep only the latest notification for each script hash.
        latest_notifications = {}
        for script_hash, status in notifications:
            latest_notifications[script_hash] = status

        notifications = list(latest_notifications.items())

        prepared_items = []

        for script_hash, status in notifications:
            prepared = self._prepare_history_update(script_hash, status)
            if prepared is not None:
                keyinstance_id, script_type, accounts = prepared
                prepared_items.append((
                    script_hash, status, keyinstance_id, script_type, accounts
                ))

        if not prepared_items:
            return

        try:
            async with self.send_batch() as batch:
                for script_hash, status, keyinstance_id, script_type, accounts \
                        in prepared_items:

                    if self.history_pages_supported:
                        batch.add_request(
                            'blockchain.scripthash.get_history_page',
                            [script_hash, 0, 200]
                        )
                    else:
                        batch.add_request(
                            SCRIPTHASH_HISTORY, [script_hash]
                        )

        except TaskTimeout:
            self._record_history_timeouts(len(prepared_items))
            return

        results = batch.results

        if len(results) != len(prepared_items):
            raise DisconnectSessionError(
                f'history batch returned {len(results)} results for '
                f'{len(prepared_items)} requests'
            )

        # Limit the number of script histories being paginated concurrently.
        history_semaphore = asyncio.Semaphore(5)

        async def process_history_item(item, result):
            script_hash, status, keyinstance_id, script_type, accounts = item

            if isinstance(result, Exception):
                try:
                    async with history_semaphore:
                        result = await self.request_history(script_hash)
                except TaskTimeout:
                    self._record_history_timeouts(1)
                    return

            elif self.history_pages_supported:
                try:
                    async with history_semaphore:
                        result = await self._complete_history_pages(
                            script_hash, result
                        )
                except TaskTimeout:
                    self._record_history_timeouts(1)
                    return
                except RPCError as e:
                    self.logger.warning(
                        f'history pagination failed for {script_hash}: {e}'
                    )
                    return

            await self._process_history_result(
                script_hash, status, keyinstance_id, script_type, accounts,
                result
            )

        if self.history_pages_supported:
            await asyncio.gather(*(
                process_history_item(item, result)
                for item, result in zip(prepared_items, results)
            ))
        else:
            for item, result in zip(prepared_items, results):
                await process_history_item(item, result)




    async def _on_status_changed(self, script_hash: str, status: str) -> None:
        prepared = self._prepare_history_update(script_hash, status)
        if prepared is None:
            return

        keyinstance_id, script_type, accounts = prepared

        # Status has changed; get history.
        try:
            result = await self.request_history(script_hash)
        except TaskTimeout:
            self._record_history_timeouts(1)
            return

        await self._process_history_result(
            script_hash, status, keyinstance_id, script_type, accounts, result
        )


    async def _main_server_batch(self):
        '''Raises: DisconnectSessionError, BatchError, TaskTimeout'''
        async with timeout_after(10):
            async with self.send_batch(raise_errors=True) as batch:
                batch.add_request('server.banner')
                batch.add_request('server.donation_address')
                batch.add_request('server.peers.subscribe')
        server = self.server
        try:
            server.state.banner = _require_string(batch.results[0])
            server.state.donation_address = _require_string(batch.results[1])
            server.state.peers = self._parse_peers_subscribe(batch.results[2])
            self._network.trigger_callback('banner')
        except AssertionError as e:
            raise DisconnectSessionError(f'main server requests bad batch response: {e}')

    def _parse_peers_subscribe(self, result):
        peers = []
        for host_details in _require_list(result):
            host_details = _require_list(host_details)
            host = _require_string(host_details[1])
            for v in host_details[2]:
                if re.match(r"[st]\d*", _require_string(v)):
                    protocol, port = v[0], v[1:]
                    try:
                        peers.append(SVServer.unique(host, port, protocol))
                    except ValueError:
                        pass
        self.logger.info(f'{len(peers)} servers returned from server.peers.subscribe')
        return peers

    async def _request_headers_at_heights(self, heights):
        """
        Request arbitrary heights as a batch and try to connect them (lowest-first).
        Returns greatest connected height (-1 if none).
        If headers needed are <= checkpoint height, we expect proof fields in response and
        validate via _check_header_proof().
        """
        headers_obj = app_state.headers
        heights = sorted(set(heights))
        cp_height = Net.CHECKPOINT['height']
        method = 'blockchain.block.header'
        good_height = -1

        async def _request_header_batch(self, server, start_height, end_height):
            # Request [start_height, end_height] inclusive and connect lowest-first.
            # If a parent is missing, backfill from local_tip+1 to height-1, then retry once.
            if end_height < start_height:
                return -1

            try:
                batch = await server.request_headers(start_height, end_height)
            except Exception as e:
                self.logger.warning(f"Failed to request headers {start_height}-{end_height} from {server}: {repr(e)}")
                return -1

            good_height = -1
            for idx, raw_header in enumerate(batch):
                height = start_height + idx

                result = await self._connect_header(raw_header, height)
                if result is None:
                    # Parent missing (or other transient issue). Backfill and retry once.
                    try:
                        local_tip = app_state.headers.longest_chain().height
                    except Exception:
                        local_tip = -1

                    missing_from = max(local_tip + 1, start_height)
                    if height - 1 >= missing_from:
                        # fetch parents first
                        await _request_header_batch(self, server, missing_from, height - 1)
                        # retry current header
                        result = await self._connect_header(raw_header, height)
                        if result is None:
                            continue  # still bad – skip and keep going
                    else:
                        continue  # nothing to backfill – skip

                header, chain = result
                good_height = height
                try:
                    self.logger.info(f"Connected header at height {height}: {header.hash.hex()}")
                except Exception:
                    self.logger.info(f"Connected header at height {height}")

            return good_height



    async def handle_request(self, request):
        if isinstance(request, Notification):
            handler = self._handlers.get(request.method)
        else:
            handler = None

        try:
            coro = handler_invocation(handler, request)()
            return await coro
        except DisconnectSessionError as e:
            raise ReplyAndDisconnect(e)

    async def connection_lost(self):
        await super().connection_lost()
        self._closed_event.set()

    #
    # API exposed to the rest of this file
    #

    async def disconnect(self, reason, *, blacklist=False):
        if blacklist:
            self.server.state.last_blacklisted = time.time()
            self.logger.error(f'disconnecting and blacklisting: {reason}')
        else:
            self.logger.error(f'disconnecting: {reason}')
        await self.close()

    async def run(self):
        '''Called when a connection is established to manage the connection.

        Raises: RPCError, BatchError, TaskTimeout, DisconnectSessionError
        '''
        # Negotiate the protocol before doing anything else
        await self._negotiate_protocol()
        await self._negotiate_features()

        # Checkpoint headers are essential to attempting tip connection
        await self._get_checkpoint_headers()
        # Then subscribe headers and connect the server's tip
        await self._subscribe_headers()
        # Only once the tip is connected to our set of chains do we consider the
        # session good and add it to the network's session list.  The network and
        # other client code can assume a session 'tip' and 'chain' set.
        is_main_server = await self._network.session_established(self)
        try:
            self.server.state.retry_delay = 0
            async with TaskGroup() as group:
                if is_main_server:
                    self.logger.info('using as main server')
                    await group.spawn(self._main_server_batch)
                # This raises a TaskTimeout but it gets discarded as it also seems to trigger
                # the closed event which cancels the ping exception before that gets raised up.
                await group.spawn(self._ping_loop)
                await self._closed_event.wait()
                await group.cancel_remaining()
        finally:
            await self._network.session_closed(self)

    async def headers_at_heights(self, heights):
        """
        Return dict {height: header_obj}. Request missing headers from server when needed.
        """
        result = {}
        missing = []
        chain = self.chain or app_state.headers.longest_chain()

        for h in set(heights):
            try:
                result[h] = chain.header_at_height(h)
            except MissingHeader:
                missing.append(h)

        if missing:
            await self._request_headers_at_heights(missing)
            # refresh chain in case best chain switched
            chain = app_state.headers.longest_chain()
            for h in missing:
                result[h] = chain.header_at_height(h)

        self._network.trigger_callback('updated')
        return result

    async def request_tx(self, tx_id: str):
        '''Raises: RPCError, TaskTimeout'''
        return await self.send_request('blockchain.transaction.get', [tx_id])

    async def request_proof(self, *args):
        '''Raises: RPCError, TaskTimeout'''
        return await self.send_request(REQUEST_MERKLE_PROOF, args)

    async def _complete_history_pages(self, script_hash, first_page):
        '''Fetch and validate all pages of a script history.'''

        def invalid_page(message):
            raise DisconnectSessionError(
                f'invalid paginated history for {script_hash}: {message}'
            )

        if not isinstance(first_page, dict):
            invalid_page('first page is not a dictionary')

        try:
            page_number = first_page['page']
            page_size = first_page['page_size']
            total = first_page['total']
            total_pages = first_page['total_pages']
            history = first_page['history']
        except KeyError as e:
            invalid_page(f'missing field {e}')

        if not all(type(value) is int for value in (
            page_number, page_size, total, total_pages
        )):
            invalid_page('page metadata contains non-integer values')

        if page_number != 0:
            invalid_page(f'expected page 0, received {page_number}')

        if page_size <= 0 or total < 0 or total_pages < 0:
            invalid_page('invalid page size or history count')

        if not isinstance(history, list):
            invalid_page('history is not a list')

        expected_pages = (
            (total + page_size - 1) // page_size if total else 0
        )

        if total_pages != expected_pages:
            invalid_page(
                f'expected {expected_pages} pages, server reported {total_pages}'
            )

        if len(history) > page_size:
            invalid_page('first page exceeds the reported page size')

        results = list(history)

        for page_number in range(1, total_pages):
            page_result = await self._send_request_with_timeout(
                'blockchain.scripthash.get_history_page',
                [script_hash, page_number, page_size],
                timeout=300
            )

            if not isinstance(page_result, dict):
                invalid_page(f'page {page_number} is not a dictionary')

            try:
                returned_page = page_result['page']
                returned_size = page_result['page_size']
                returned_total = page_result['total']
                returned_pages = page_result['total_pages']
                page_history = page_result['history']
            except KeyError as e:
                invalid_page(f'page {page_number} missing field {e}')

            if not all(type(value) is int for value in (
                returned_page, returned_size, returned_total, returned_pages
            )):
                invalid_page(f'page {page_number} has invalid metadata')

            if returned_page != page_number:
                invalid_page(
                    f'expected page {page_number}, received {returned_page}'
                )

            if (
                returned_size != page_size or
                returned_total != total or
                returned_pages != total_pages
            ):
                invalid_page(f'page {page_number} metadata changed')

            if not isinstance(page_history, list):
                invalid_page(f'page {page_number} history is not a list')

            if len(page_history) > page_size:
                invalid_page(f'page {page_number} exceeds page size')

            results.extend(page_history)

        if len(results) != total:
            invalid_page(
                f'expected {total} history entries, received {len(results)}'
            )

        return results


    async def request_history(self, script_hash):
        '''Raises: RPCError, TaskTimeout'''

        if not self.history_pages_supported:
            return await self.send_request(SCRIPTHASH_HISTORY, [script_hash])

        first_page = await self._send_request_with_timeout(
            'blockchain.scripthash.get_history_page',
            [script_hash, 0, 200],
            timeout=300
        )

        return await self._complete_history_pages(script_hash, first_page)


    async def _on_queue_status_changed(self, script_hash: str, status: str) -> None:
        if (
            script_hash in self._decoy_hashes
            and script_hash not in self._keyinstance_map
        ):
            return

        item = (script_hash, status)
        self._network._on_status_queue.put_nowait(item)


    async def _subscribe_to_script_hashes(
            self, script_hashes, on_success=None):
        """Subscribe to script hashes using progressive batch fallback.

        Returns hashes that could not be subscribed, even after individual
        retries. Successful subscriptions are passed through the normal
        notification handler.
        """
        batch_sizes = (500, 400, 300, 250, 100, 50, 10)

        starting_batch_size = getattr(
            self, '_subscription_batch_size', batch_sizes[0]
        )

        try:
            starting_index = batch_sizes.index(starting_batch_size)
        except ValueError:
            starting_index = len(batch_sizes)

        self.logger.info(
            f'starting subscription batches at '
            f'{starting_batch_size} requests'
        )

        max_rate_limit_retries = 3
        pending = list(script_hashes)

        async def process_chunk(chunk):
            """Attempt a batch and return hashes still needing retry."""
            pending_hashes = list(chunk)
            rate_limit_retries = 0

            while pending_hashes:
                await self._network._wait_for_rate_limit()

                try:
                    async with self.send_batch() as batch:
                        for script_hash in pending_hashes:
                            batch.add_request(
                                SCRIPTHASH_SUBSCRIBE, [script_hash]
                            )

                    results = batch.results

                except (TaskTimeout, RPCError) as e:
                    if "rate limit exceeded" in str(e).lower():
                        self._network._record_rate_limit(self)

                        if rate_limit_retries < max_rate_limit_retries:
                            rate_limit_retries += 1
                            self.logger.warning(
                                f'subscription batch rate-limited; '
                                f'waiting before retry '
                                f'({rate_limit_retries}/'
                                f'{max_rate_limit_retries})'
                            )
                            await self._network._wait_for_rate_limit()
                            continue

                    self.logger.warning(
                        f'subscription batch failed '
                        f'({len(pending_hashes)} requests): {e}'
                    )
                    return pending_hashes

                if len(results) != len(pending_hashes):
                    self.logger.warning(
                        f'subscription batch returned {len(results)} results '
                        f'for {len(pending_hashes)} requests'
                    )
                    return pending_hashes

                failed_hashes = []
                rate_limited_hashes = []

                for script_hash, result in zip(pending_hashes, results):
                    if isinstance(result, Exception):
                        if "rate limit exceeded" in str(result).lower():
                            rate_limited_hashes.append(script_hash)
                        else:
                            failed_hashes.append(script_hash)
                        continue

                    await self._on_queue_status_changed(script_hash, result)

                    if on_success is not None:
                        await on_success()

                if not rate_limited_hashes:
                    return failed_hashes

                self._network._record_rate_limit(self)

                if rate_limit_retries >= max_rate_limit_retries:
                    self.logger.warning(
                        f'{len(rate_limited_hashes)} subscriptions remained '
                        f'rate-limited after {max_rate_limit_retries} retries'
                    )
                    return failed_hashes + rate_limited_hashes

                rate_limit_retries += 1

                self.logger.warning(
                    f'{len(rate_limited_hashes)} subscriptions were '
                    f'rate-limited; retrying after cooldown '
                    f'({rate_limit_retries}/{max_rate_limit_retries})'
                )

                pending_hashes = rate_limited_hashes

            return []

        last_attempted_batch_size = None

        for batch_size in batch_sizes[starting_index:]:
            if not pending:
                break

            if (last_attempted_batch_size is not None and
                    batch_size >= len(pending)):
                continue

            self.logger.info(
                f'processing {len(pending)} subscriptions '
                f'in batches of {batch_size}'
            )

            remaining = []

            for start in range(0, len(pending), batch_size):
                chunk = pending[start:start + batch_size]
                failed_hashes = await process_chunk(chunk)

                if failed_hashes:
                    remaining.extend(failed_hashes)
                    remaining.extend(pending[start + batch_size:])
                    break

            if not remaining:
                self._subscription_batch_size = batch_size
                pending = []
                break

            pending = remaining
            last_attempted_batch_size = batch_size

        # Final fallback: individual subscriptions.
        if pending:
            self.logger.warning(
                f'falling back to individual requests for '
                f'{len(pending)} subscriptions'
            )

            failed_hashes = []

            for script_hash in pending:
                succeeded = await self._subscribe_to_script_hash(script_hash)

                if succeeded:
                    if on_success is not None:
                        await on_success()
                else:
                    failed_hashes.append(script_hash)
                    self.logger.error(
                        f'could not subscribe to script hash {script_hash}'
                    )

            if not failed_hashes:
                self._subscription_batch_size = 1

            return failed_hashes

        return []



    async def subscribe_to_triples(self, account: 'AbstractAccount', triples) -> None:
        '''Subscribe to script hashes using progressive batch fallback.'''

        triples = list(triples)

        self._handlers[SCRIPTHASH_SUBSCRIBE] = self._on_queue_status_changed

        if account not in self._subs_by_account:
            self._subs_by_account[account] = []

        subs = self._subs_by_account[account]

        # Register all subscriptions before sending requests.
        for keyinstance_id, script_type, script_hash in triples:
            subs.append(script_hash)
            self._keyinstance_map[script_hash] = keyinstance_id, script_type

        account.request_count += len(triples)
        account._wallet.progress_event.set()

        async def mark_response():
            account.response_count += 1
            account._wallet.progress_event.set()

        script_hashes = [
            script_hash
            for keyinstance_id, script_type, script_hash in triples
        ]

        failed_hashes = await self._subscribe_to_script_hashes(
            script_hashes, on_success=mark_response
        )

        if failed_hashes:
            reason = (
                f'subscription setup incomplete: {len(failed_hashes)} of '
                f'{len(triples)} subscriptions failed'
            )
            self.logger.error(reason)

            # Do not continue with an incomplete subscription set.
            # The account monitor will reconnect and retry active keys.
            raise DisconnectSessionError(reason)

        self.logger.info(
            f'all {len(triples)} script hash subscriptions '
            f'were acknowledged'
        )

        assert len(set(subs)) == len(subs), (
            "account subscribed to the same keys twice"
        )



    async def unsubscribe_from_pairs(self, account: 'AbstractAccount', pairs) -> None:
        '''pairs is an iterable of (keyinstance_id, script_hash) pairs.

        Raises: RPCError, TaskTimeout'''
        subs = self._subs_by_account[account]
        exclusive_subs = self._get_exclusive_set(account, subs)
        async with TaskGroup() as group:
            for keyinstance_id, script_type, script_hash in pairs:
                if script_hash not in exclusive_subs:
                    continue
                # Blocking on each removal allows for race conditions.
                if script_hash not in subs:
                    continue
                subs.remove(script_hash)
                del self._keyinstance_map[script_hash]
                await group.spawn(self._unsubscribe_from_script_hash(script_hash))

    @classmethod
    def _get_exclusive_set(cls, account: 'AbstractAccount', subs: List[str]) -> set:
        # This returns the script hashes the given account is subscribed to, that no other
        # account is also subscribed to. This ensures that when we unsubscribe script hashes for
        # the given account, as the server subscription is shared between wallets, we only
        # unsubscribe if the script hash will no longer be needed for any account.
        subs_set = set(subs)
        for other_account, other_subs in cls._subs_by_account.items():
            if other_account == account:
                continue
            subs_set -= set(other_subs)
        return subs_set

    @classmethod
    async def unsubscribe_account(cls, account: 'AbstractAccount', session):
        subs = cls._subs_by_account.pop(account, None)
        if subs is None:
            return

        for script_hash in subs:
            cls._keyinstance_map.pop(script_hash, None)

        if not session:
            return

        exclusive_subs = cls._get_exclusive_set(account, subs)
        if not exclusive_subs:
            return

        if session.ptuple < (1, 4, 2):
            logger.debug("negotiated protocol does not support unsubscribing")
            return
        logger.debug(f"unsubscribing {len(exclusive_subs)} subscriptions for {account}")
        async with TaskGroup() as group:
            for script_hash in exclusive_subs:
                await group.spawn(session._unsubscribe_from_script_hash(script_hash))
        logger.debug(f"unsubscribed {len(exclusive_subs)} subscriptions for {account}")


class Network(TriggeredCallbacks):
    COIN = 100_000_000

    '''Manages a set of connections to remote ElectrumX servers.  All operations are
    asynchronous.
    '''


    async def send_request(self, method: str, params: list):
        session = await self._main_session()
        return await session.send_request(method, params)



    async def get_unspent(self, scripthash: str):
        try:
            return await self.send_request('blockchain.scripthash.get_utxos', [scripthash])
        except Exception as e:
            logger.warning(f'get_utxos failed: {e}, trying listunspent...')
            return await self.send_request('blockchain.scripthash.listunspent', [scripthash])

    def __init__(self, headers_path: str = None):
        self.logger = logging.getLogger("network")
        # ElectrumR synchronization watchdog state.
        self._electrumr_recovery_lock = asyncio.Lock()
        self._electrumr_last_recovery = None
        self.decoy_enabled = app_state.config.get(
            'enable_decoy_subscriptions', False
        )
        self.decoy_manager = None
        self.decoy_collector = None

        if self.decoy_enabled:
            cache_dir = os.path.join(app_state.config.path, "cache")
            os.makedirs(cache_dir, exist_ok=True)
            decoy_database_path = os.path.join(
                cache_dir, "decoy_pool.sqlite3"
            )
            self.decoy_manager = DecoyManager(
                database_path=decoy_database_path
            )
            self.decoy_collector = DecoyCollector(self.decoy_manager)

        #self.deserialized_header = None

        TriggeredCallbacks.__init__(self)

        # --- Load headers ---
        #PRELOADED_HEADERS = os.path.join(
        #    os.path.dirname(__file__), 'resources', 'headersloaded', 'headers'
        #)

        if headers_path:
            headers = self.load_custom_headers(headers_path)
        else:
            headers_file = app_state.config.file_path('headers')  # .electrum-sv/headers
            try:
                # Try reading existing headers
                app_state.read_headers()
                headers = app_state.headers
            except Exception as e:
                self.logger.warning(f"Failed to read headers file, replacing with preloaded one.")

                # Remove old headers if it exists
                if os.path.exists(headers_file):
                    try:
                        os.remove(headers_file)
                    except Exception as e2:
                        self.logger.warning(f"Could not delete old headers file: {e2}")
                # Copy preloaded headers
                shutil.copyfile(PRELOADED_HEADERS, headers_file)
                # Retry reading
                app_state.read_headers()
                headers = app_state.headers

        # Initialize the network tip from local headers
        try:
            local_tip = headers.longest_chain().tip()
            if local_tip:
                self._tip = local_tip
            else:
                # fallback to genesis
                self._tip = headers.chain(0).tip()
        except Exception:
            self._tip = None

        # Mark sessions to skip checkpoint download
        SVSession._need_checkpoint_headers = False

        # --- Sessions ---
        self.sessions = []
        self.chosen_servers = set()
        self.main_server = None
        self.proxy = None

        # Adaptive backoff when the main server rate-limits requests.
        self._rate_limit_delay = 0
        self._rate_limit_until = 0

        # --- Events ---
        self.sessions_changed_event = app_state.async_.event()
        self.check_main_chain_event = app_state.async_.event()
        self.stop_network_event = app_state.async_.event()
        self.shutdown_complete_event = app_state.async_.event()
        self.decoy_hashes_ready_event = app_state.async_.event()
        self.decoy_wallets_changed_event = app_state.async_.event()
        self._active_wallets = {}

        # --- Jobs ---
        self.account_jobs = app_state.async_.queue()
        self._wallet_jobs = app_state.async_.queue()

        # --- Status queue ---
        self._on_status_queue = app_state.async_.queue()

        # --- Certs directory ---
        dir_path = app_state.config.file_path('certs')
        if not os.path.exists(dir_path):
            os.mkdir(dir_path)
            os.chmod(dir_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)

        # --- Spawn main network task ---
        self.future = app_state.async_.spawn(self._main_task)
    async def request_headers_from_checkpoint(self, session: 'SVSession'):
        """Stub: headers are preloaded, so nothing to request."""
        # Optionally log for debugging
        local_tip = session.headers.tip.height if session.headers.tip else 0
        cp_height = Net.CHECKPOINT['height']
        if local_tip < cp_height:
            self.logger.info(f"Local tip {local_tip} below checkpoint {cp_height}, "
                             f"but headers are preloaded, skipping fetch")
        return



    async def _main_task(self):
        try:
            async with TaskGroup() as group:
                await group.spawn(self._start_network, group)
                await group.spawn(self._monitor_lagging_sessions)
                await group.spawn(self._monitor_main_chain)
                await group.spawn(self._monitor_accounts, group)
                await group.spawn(self._monitor_wallets, group)
                await group.spawn(self._monitor_on_status, group)

                if self.decoy_enabled:
                    await group.spawn(self._collect_decoys)
                    await group.spawn(self._monitor_decoy_subscriptions)
        finally:
            self.shutdown_complete_event.set()
            app_state.config.set_key('servers', list(server for server in
                SVServer.all_servers.values() if server.host not in BAD_SERVER_HOSTS), True)

    async def _restart_network(self):
        self.stop_network_event.set()

    async def _start_network(self, group):
        while True:
            # Treat all servers as not used so connections are not delayed
            for server in SVServer.all_servers.values():
                server.state.retry_delay = 0

            if self.main_server is None:
                self.main_server, self.proxy = self._read_config()

            logger.debug('starting...')
            connections_task = await group.spawn(self._maintain_connections)
            await self.stop_network_event.wait()
            self.stop_network_event.clear()
            with suppress(CancelledError):
                await connections_task

    async def _maintain_connections(self):
        count = 1 if app_state.config.get('oneserver') else 10
        async with TaskGroup() as group:
            for n in range(0, count):
                await group.spawn(self._maintain_connection, n)

    async def _maintain_connection(self, n):
        # Connection 0 initially connects to the main_server.  main_server can change if
        # auto_connect is true, or the user specifies a new one in the network dialog.
        server = self.main_server if n == 0 else None
        while True:
            if n == 0:
                server = self.main_server

            if server is self.main_server:
                self.trigger_callback('status')

                now = time.time()
                if not server.state.is_blacklisted(now):
                    retry_at = server.state.last_try + server.state.retry_delay
                    if retry_at > now:
                        await sleep(retry_at - now)

            else:
                server = await self._random_server(self.main_server.protocol)

            self.chosen_servers.add(server)
            try:
                await server.connect(self, n)
            except (OSError, SOCKSError) as e:
                logger.warning(f'{server} connection error: {e}')
            finally:
                self.chosen_servers.remove(server)

            if server is self.main_server:
                await self._maybe_switch_main_server(SwitchReason.disconnected)


    async def _maybe_switch_main_server(self, reason):
        now = time.time()
        max_height = max((session.tip.height for session in self.sessions
            if session.tip is not None), default=0)
        for session in self.sessions:
            if session.tip is not None and session.tip.height > max_height - 2:
                session.server.state.last_good = now
        # Give a 60-second breather for a lagging server to catch up
        good_servers = [session.server for session in self.sessions
                        if session.server.state.last_good > now - 60]
        if not good_servers:
            logger.warning(f'no good servers available')
        elif self.main_server not in good_servers:
            if self.auto_connect():
                await self._set_main_server(random.choice(good_servers), reason)
            else:
                logger.warning(f'main server {self.main_server} is not good, but '
                               f'retaining it because auto-connect is off')

    async def _monitor_lagging_sessions(self):
        '''Monitor which sessions are lagging.

        If the main server is lagging switch the main server if auto_connect.
        '''
        while True:
            async with ignore_after(20):
                await self.sessions_changed_event.wait()
            await self._maybe_switch_main_server(SwitchReason.lagging)

    async def _monitor_wallets(self, group):
        tasks = self._active_wallets

        while True:
            job, wallet = await self._wallet_jobs.get()

            if job == 'add':
                if wallet not in tasks:
                    tasks[wallet] = await group.spawn(
                        self._supervise_wallet(wallet)
                    )
                    if self.decoy_enabled:
                        self.decoy_wallets_changed_event.set()

            elif job == 'remove':
                if wallet in tasks:
                    tasks.pop(wallet).cancel()
                    if self.decoy_enabled:
                        self.decoy_wallets_changed_event.set()

            elif job == 'undo_verifications':
                above_height = wallet
                for wallet in tasks:
                    wallet.undo_verifications(above_height)

            elif job == 'check_verifications':
                for wallet in tasks:
                    wallet.txs_changed_event.set()

            else:
                logger.error(f'unknown wallet job {job}')

    async def _monitor_accounts(self, group):
        account_tasks = {}
        while True:
            job, account = await self.account_jobs.get()
            if job == 'add':
                if account not in account_tasks:
                    account_tasks[account] = await group.spawn(self._supervise_account(account))
            elif job == 'remove':
                if account in account_tasks:
                    account_tasks.pop(account).cancel()
            else:
                logger.error(f'unknown account job {job}')

    async def _supervise_wallet(self, wallet):
        """Keep an individual wallet maintenance worker alive."""
        while True:
            try:
                await self._maintain_wallet(wallet)
                logger.error(
                    "wallet maintenance task exited unexpectedly for %s; restarting",
                    wallet
                )
            except CancelledError:
                raise
            except Exception:
                logger.exception(
                    "wallet maintenance task failed for %s; restarting",
                    wallet
                )
            await sleep(3)

    async def _supervise_account(self, account):
        """Keep an individual account maintenance worker alive."""
        while True:
            try:
                await self._maintain_account(account)
                logger.error(
                    "account maintenance task exited unexpectedly for %s; restarting",
                    account
                )
            except CancelledError:
                raise
            except Exception:
                logger.exception(
                    "account maintenance task failed for %s; restarting",
                    account
                )
            await sleep(3)

    async def _monitor_main_chain(self):
        main_chain = None
        while True:
            await self.check_main_chain_event.wait()
            self.check_main_chain_event.clear()
            main_session = await self._main_session()
            new_main_chain = main_session.chain
            if main_chain != new_main_chain and main_chain:
                _chain, above_height = main_chain.common_chain_and_height(new_main_chain)
                logger.info(f'main chain updated; undoing wallet verifications '
                            f'above height {above_height:,d}')
                await self._wallet_jobs.put(('undo_verifications', above_height))
            # It has been observed that we may receive headers after all the history events that
            # relate to the height of those headers. Queueing a check here will cover those new
            # headers and also due to sequential nature of jobs undo any existing ones first.
            await self._wallet_jobs.put(('check_verifications', None))
            main_chain = new_main_chain
            self.trigger_callback('updated')
            self.trigger_callback('main_chain', main_chain, new_main_chain)

    async def _set_main_server(self, server, reason):
        '''Set the main server to something new.'''
        assert isinstance(server, SVServer), f"got invalid server value: {server}"
        logger.info(f'switching main server to {server}: {reason.name}')
        old_main_session = self.main_session()
        self.main_server = server

        # A different server gets a fresh rate-limit history.
        self._rate_limit_delay = 0
        self._rate_limit_until = 0

        self.check_main_chain_event.set()
        main_session = self.main_session()
        # Disconnect the old main session, if any, in order to lose scripthash
        # subscriptions.
        if old_main_session:
            if reason == SwitchReason.user_set:
                old_main_session.server.retry_delay = 0
            await old_main_session.close()
        self.trigger_callback('status')


    def _record_rate_limit(self, session=None):
        """Increase the cooldown if the current main server rate-limits requests."""

        # Ignore rate-limit responses from a server we have already left.
        if session is not None and session.server is not self.main_server:
            return

        self._rate_limit_delay = min(
            30,
            max(2, self._rate_limit_delay * 2)
        )
        self._rate_limit_until = time.monotonic() + self._rate_limit_delay

        self.logger.warning(
            "Main server rate-limited requests; backing off for %d seconds",
            self._rate_limit_delay
        )

    async def _wait_for_rate_limit(self):
        """Wait until the current server's rate-limit cooldown expires."""
        while True:
            remaining = self._rate_limit_until - time.monotonic()
            if remaining <= 0:
                return

            await asyncio.sleep(min(remaining, 1.0))


    def _read_config(self):
        # Remove obsolete key
        app_state.config.set_key('server_blacklist', None)

        # Priority server list (user-defined)
        priority_servers = [
            ('electrumx.gorillapool.io', {'s': '50002'}),
            ('sv.electrumr.sv', {'s': '50002'}),
            ('sv2.electrumr.sv', {'s': '50002'}),
            #('electrum.api.sv', {'s': '50002'}),
            #('neptune.api.sv', {'s': '50002'}),
            #('alpha-esv.api.sv', {'s': '50002'}),
            ('sv.satoshi.io', {'s': '50002'}),
            ('sv2.satoshi.io', {'s': '50002'}),
            ('sv3.satoshi.io', {'s': '50002'}),
            ('esv.bitails.io', {'s': '50002'}),
            #('electrum.server.sv', {'s': '50002'}),
            ('bsv.aftrek.org', {'s': '50002'}),
        ]

        # Load priority servers into SVServer first
        for host, data in priority_servers:
            for protocol in 'st':
                if protocol in data:
                    SVServer.unique(host, data[protocol], protocol)

        # Load fallback defaults if needed
        count = len(SVServer.all_servers)
        logger.info(f'read {count:,d} servers from config file')
        if count < 5:
            for host, data in Net.DEFAULT_SERVERS.items():
                for protocol in 'st':
                    if protocol in data:
                        SVServer.unique(host, data[protocol], protocol)

        # Load main server from config or select one
        main_server = app_state.config.get('server', None)
        if isinstance(main_server, str):
            try:
                main_server = SVServer.from_string(main_server)
                app_state.config.set_key('server', main_server, True)
            except Exception:
                pass
        if not isinstance(main_server, SVServer):
            logger.info('choosing from prioritized server list')
            main_server = self._random_server_nowait('s')
            if not main_server:
                raise RuntimeError('no servers available')

        # Load proxy settings
        proxy = app_state.config.get('proxy', None)
        if isinstance(proxy, str):
            proxy = SVProxy.from_string(proxy)

        logger.info(f'main server: {main_server}; proxy: {proxy}')
        return main_server, proxy




    async def _request_transactions(self, wallet, missing_hashes: List[bytes]) -> bool:
        wallet.request_count += len(missing_hashes)
        wallet.progress_event.set()
        had_timeout = False

        session = await self._main_session()

        initial_batch_size = 20
        max_concurrent_batches = 10

        session.logger.debug(
            "requesting %d missing transactions in JSON-RPC batches "
            "of %d, with up to %d concurrent batches",
            len(missing_hashes),
            initial_batch_size,
            max_concurrent_batches
        )

        minimum_batch_size = 5
        max_small_batch_retries = 2
        batch_number = 0

        async def request_batch(batch, retry_count=0):
            nonlocal had_timeout, batch_number

            await self._wait_for_rate_limit()

            batch_number += 1
            rate_limited = 0

            try:
                async with session.send_batch() as rpc_batch:
                    for tx_hash in batch:
                        tx_id = hash_to_hex_str(tx_hash)
                        rpc_batch.add_request(
                            'blockchain.transaction.get',
                            [tx_id]
                        )

                results = rpc_batch.results

            except TaskTimeout:
                had_timeout = True

                session.logger.warning(
                    "Transaction JSON-RPC batch timed out "
                    "(%d transactions, retry %d)",
                    len(batch),
                    retry_count
                )

                # Split timed-out batches into smaller batches.
                if len(batch) > minimum_batch_size:
                    midpoint = len(batch) // 2
                    smaller_batches = (
                        batch[:midpoint],
                        batch[midpoint:]
                    )

                    session.logger.warning(
                        "Splitting timed-out transaction batch: "
                        "%d -> %d + %d",
                        len(batch),
                        len(smaller_batches[0]),
                        len(smaller_batches[1])
                    )

                    await asyncio.sleep(2)

                    for smaller_batch in smaller_batches:
                        await request_batch(smaller_batch)

                else:
                    # Retry small batches a limited number of times.
                    if retry_count < max_small_batch_retries:
                        delay = 5 * (retry_count + 1)

                        session.logger.warning(
                            "Retrying small transaction batch of %d "
                            "after %d seconds (%d/%d)",
                            len(batch),
                            delay,
                            retry_count + 1,
                            max_small_batch_retries
                        )

                        await asyncio.sleep(delay)
                        await request_batch(batch, retry_count + 1)

                    else:
                        session.logger.error(
                            "Transaction batch remains unresolved after "
                            "retries (%d transactions)",
                            len(batch)
                        )

                return

            except Exception as error:
                had_timeout = True

                if "Rate limit exceeded" in str(error):
                    self._record_rate_limit(session)

                session.logger.error(
                    "Transaction JSON-RPC batch failed "
                    "(%d transactions): %s",
                    len(batch),
                    error
                )
                return

            if len(results) != len(batch):
                had_timeout = True
                session.logger.error(
                    "Transaction batch returned %d results "
                    "for %d requests",
                    len(results),
                    len(batch)
                )
                return

            valid_transactions = []

            for tx_hash, result in zip(batch, results):
                wallet.response_count += 1
                wallet.progress_event.set()

                tx_id = hash_to_hex_str(tx_hash)

                try:
                    if isinstance(result, (Exception, CancelledError)):
                        raise result

                    tx_hex = result
                    tx = Transaction.from_hex(tx_hex)

                    if tx.hash() != tx_hash:
                        had_timeout = True

                        logger.error(
                            "Server returned transaction data that does "
                            "not match requested txid %s",
                            tx_id
                        )
                        continue

                    session.logger.debug(
                        f"received tx {tx_id} bytes: {len(tx_hex)//2}"
                    )

                except CancelledError:
                    had_timeout = True

                except TaskTimeout:
                    had_timeout = True

                except RPCError as error:
                    had_timeout = True

                    if "Rate limit exceeded" in str(error):
                        rate_limited += 1
                    else:
                        logger.exception(
                            "fetching transaction %s",
                            tx_id,
                            exc_info=error
                        )

                except Exception as default_error:
                    had_timeout = True

                    logger.exception(
                        "fetching transaction %s",
                        tx_id,
                        exc_info=default_error
                    )

                else:
                    valid_transactions.append((
                        tx_hash,
                        tx,
                        TxFlags.StateCleared | TxFlags.HasByteData
                    ))

            if valid_transactions:
                wallet.add_transactions(valid_transactions, external=True)

            if rate_limited:
                self._record_rate_limit(session)

                session.logger.warning(
                    "Server rate-limited %d of %d transaction requests",
                    rate_limited,
                    len(batch)
                )

        # Run up to five JSON-RPC batches concurrently.
        batches_per_group = initial_batch_size * max_concurrent_batches

        for group_start in range(
            0,
            len(missing_hashes),
            batches_per_group
        ):
            group = missing_hashes[
                group_start:group_start + batches_per_group
            ]

            async with TaskGroup() as batch_group:
                for batch_start in range(0, len(group), initial_batch_size):
                    batch = group[
                        batch_start:batch_start + initial_batch_size
                    ]

                    await batch_group.spawn(request_batch(batch))

        return had_timeout

    def _available_servers(self, protocol):
        now = time.time()
        unchosen = set(server for server in SVServer.all_servers.values()
            if server.host not in BAD_SERVER_HOSTS).difference(self.chosen_servers)
        return [server for server in unchosen
                if server.protocol == protocol and server.state.can_retry(now)]

    def _random_server_nowait(self, protocol):
        servers = self._available_servers(protocol)
        return random.choice(servers) if servers else None

    async def _random_server(self, protocol):
        while True:
            server = self._random_server_nowait(protocol)
            if server:
                return server
            await sleep(10)




    async def _request_proofs(self, wallet: 'Wallet', wanted_map) -> bool:
        '''Request and verify Merkle proofs using concurrent JSON-RPC batches.'''

        INITIAL_BATCH_SIZE = 20
        MAX_CONCURRENT_BATCHES = 10
        MINIMUM_BATCH_SIZE = 5
        MAX_PROOF_RETRIES = 3
        RETRY_DELAY = 2

        had_timeout = False
        retry_counts = {}

        session = await self._main_session()

        session.logger.debug(
            f'requesting {len(wanted_map)} proofs in batches of '
            f'{INITIAL_BATCH_SIZE}, with up to '
            f'{MAX_CONCURRENT_BATCHES} concurrent batches'
        )

        # Retrieve the headers needed to verify the proofs.
        headers = await session.headers_at_heights(wanted_map.values())

        async def retry_proofs(items, reason):
            '''Retry failed proofs with a bounded retry count per pass.'''
            retry_items = []

            for tx_hash, tx_height in items:
                key = (tx_hash, tx_height)
                retries = retry_counts.get(key, 0)

                if retries < MAX_PROOF_RETRIES:
                    retry_counts[key] = retries + 1
                    retry_items.append((tx_hash, tx_height))
                else:
                    session.logger.warning(
                        f'deferring proof for '
                        f'{hash_to_hex_str(tx_hash)} after '
                        f'{MAX_PROOF_RETRIES} retries in this pass: '
                        f'{reason}'
                    )

            if retry_items:
                await asyncio.sleep(RETRY_DELAY)
                await request_batch(retry_items)

        async def request_batch(chunk):
            nonlocal had_timeout

            if not chunk:
                return

            await self._wait_for_rate_limit()

            try:
                async with session.send_batch() as batch:
                    for tx_hash, tx_height in chunk:
                        tx_id = hash_to_hex_str(tx_hash)
                        batch.add_request(
                            REQUEST_MERKLE_PROOF,
                            [tx_id, tx_height]
                        )

                results = batch.results

            except CancelledError:
                raise

            except Exception as e:
                had_timeout = True
                error_text = str(e).lower()

                is_rate_limited = "rate limit exceeded" in error_text
                is_timeout = (
                    isinstance(e, TaskTimeout)
                    or "timed out" in error_text
                )

                if is_rate_limited:
                    self._record_rate_limit(session)

                # Split large failed batches rather than permanently
                # reducing the session's batch size.
                if (
                    (is_timeout or is_rate_limited)
                    and len(chunk) > MINIMUM_BATCH_SIZE
                ):
                    midpoint = len(chunk) // 2
                    first_half = chunk[:midpoint]
                    second_half = chunk[midpoint:]

                    session.logger.warning(
                        'Splitting failed Merkle proof batch: '
                        '%d -> %d + %d (%s)',
                        len(chunk),
                        len(first_half),
                        len(second_half),
                        'rate limit' if is_rate_limited else 'timeout'
                    )

                    if is_rate_limited:
                        await self._wait_for_rate_limit()
                    else:
                        await asyncio.sleep(RETRY_DELAY)

                    await request_batch(first_half)
                    await request_batch(second_half)
                    return

                # Small batches and other failures receive bounded retries.
                session.logger.warning(
                    'Merkle proof batch failed (%d requests): %s',
                    len(chunk),
                    e
                )

                await retry_proofs(
                    chunk,
                    str(e)
                )
                return

            if len(results) != len(chunk):
                had_timeout = True

                session.logger.error(
                    f'Merkle proof batch returned {len(results)} results '
                    f'for {len(chunk)} requests'
                )

                await retry_proofs(
                    chunk,
                    'mismatched batch result count'
                )
                return

            rate_limited_items = []
            failed_items = []
            valid_proofs = []

            for (tx_hash, tx_height), result in zip(chunk, results):
                tx_id = hash_to_hex_str(tx_hash)

                try:
                    if isinstance(result, CancelledError):
                        raise result

                    if isinstance(result, Exception):
                        raise result

                    branch = [
                        hex_str_to_hash(item)
                        for item in result['merkle']
                    ]
                    tx_pos = result['pos']
                    proven_root = _root_from_proof(
                        tx_hash, branch, tx_pos
                    )
                    header = headers[tx_height]

                except CancelledError:
                    raise

                except Exception as e:
                    had_timeout = True

                    if "rate limit exceeded" in str(e).lower():
                        rate_limited_items.append(
                            (tx_hash, tx_height)
                        )
                    else:
                        logger.error(
                            f'getting proof for {tx_id}: {e}'
                        )
                        failed_items.append(
                            (tx_hash, tx_height)
                        )

                else:
                    if header.merkle_root == proven_root:
                        # Make sure the proof's block is still on
                        # the currently selected chain.
                        try:
                            current_chain = self.chain()
                            current_header = (
                                current_chain.header_at_height(tx_height)
                                if current_chain else None
                            )
                        except MissingHeader:
                            current_header = None

                        if (
                            current_header is None
                            or current_header.hash != header.hash
                        ):
                            logger.debug(
                                f'ignoring proof for {tx_id}: block at '
                                f'height {tx_height} is no longer on '
                                f'the selected chain'
                            )
                            continue

                        logger.debug(
                            f'received valid proof for {tx_id}'
                        )

                        valid_proofs.append((
                            tx_hash,
                            tx_height,
                            header.timestamp,
                            tx_pos,
                            tx_pos,
                            branch
                        ))

                    else:
                        had_timeout = True
                        hhts = hash_to_hex_str

                        logger.error(
                            f'invalid proof for tx {tx_id} in block '
                            f'{hhts(header.hash)}; got '
                            f'{hhts(proven_root)} expected '
                            f'{hhts(header.merkle_root)}'
                        )

                        failed_items.append(
                            (tx_hash, tx_height)
                        )

            if valid_proofs:
                wallet.add_transaction_proofs(valid_proofs)

            if rate_limited_items:
                self._record_rate_limit(session)

                session.logger.warning(
                    'Server rate-limited %d Merkle proof requests',
                    len(rate_limited_items)
                )

                await retry_proofs(
                    rate_limited_items,
                    'rate limit exceeded'
                )

            if failed_items:
                await retry_proofs(
                    failed_items,
                    'individual proof request or verification failure'
                )

            if not rate_limited_items and not failed_items:
                await asyncio.sleep(0.1)

        # Process requests in groups of up to 25 concurrent batches.
        pending = list(wanted_map.items())
        group_size = INITIAL_BATCH_SIZE * MAX_CONCURRENT_BATCHES

        for group_start in range(0, len(pending), group_size):
            group = pending[group_start:group_start + group_size]

            async with TaskGroup() as group_tasks:
                for batch_start in range(0, len(group), INITIAL_BATCH_SIZE):
                    chunk = group[
                        batch_start:batch_start + INITIAL_BATCH_SIZE
                    ]
                    await group_tasks.spawn(request_batch(chunk))

        return had_timeout






    async def _monitor_on_status(self, group):
        """Maintain the status queue processor on the current main session."""
        while True:
            session = await self._main_session()

            if session._closed_event.is_set():
                continue

            try:
                async with TaskGroup() as status_group:
                    await status_group.spawn(
                        self._process_status_queue, session
                    )

                    await session._closed_event.wait()
                    await status_group.cancel_remaining()

            except (RPCError, BatchError, DisconnectSessionError, TaskTimeout) \
                    as error:
                blacklist = (
                    isinstance(error, DisconnectSessionError)
                    and error.blacklist
                )

                self.logger.error(
                    "Main-session status monitor disconnecting session: %s (%s)",
                    error,
                    type(error).__name__,
                    exc_info=True,
                )

                if session in self.sessions:
                    await session.disconnect(
                        str(error), blacklist=blacklist
                    )

            while session in self.sessions:
                await sleep(0.1)

            self.logger.info(
                "Main session closed; status processing will resume "
                "on the next connection"
            )


    async def _process_status_queue(self, session):
        """Coalesce pending status notifications and process them in batches."""
        max_timeout_retries = 2
        retry_delay = 2
        consecutive_timeouts = 0

        while True:
            notifications = []
            start = 0

            try:
                notifications.append(
                    await self._on_status_queue.get()
                )
                await sleep(0.02)

                # Drain all notifications currently waiting in the queue.
                while not self._on_status_queue.empty():
                    notifications.append(
                        self._on_status_queue.get_nowait()
                    )

                # Keep only the latest status for each script hash.
                latest_notifications = {}
                for script_hash, status in notifications:
                    latest_notifications[script_hash] = status

                notifications = list(latest_notifications.items())

                # Process unique notifications in manageable RPC batches.
                for start in range(0, len(notifications), 400):
                    batch = notifications[start:start + 400]
                    await session._process_status_batch(batch)

                # A complete successful cycle resets the timeout counter.
                consecutive_timeouts = 0

            except (CancelledError, RPCError, BatchError,
                    DisconnectSessionError, TaskTimeout) as error:

                # Restore notifications not yet successfully processed,
                # including those removed during the coalescing phase.
                pending = notifications[start:]

                while not self._on_status_queue.empty():
                    pending.append(
                        self._on_status_queue.get_nowait()
                    )

                # Coalesce again, preserving the newest status.
                latest_pending = {}
                for script_hash, status in pending:
                    latest_pending[script_hash] = status

                for notification in latest_pending.items():
                    self._on_status_queue.put_nowait(notification)

                # Retry transient timeouts only while the session is usable.
                if isinstance(error, TaskTimeout):
                    if session.is_closing() or session._closed_event.is_set():
                        raise

                    consecutive_timeouts += 1

                    if consecutive_timeouts > max_timeout_retries:
                        self.logger.warning(
                            "Status processing timed out repeatedly; "
                            "allowing the existing reconnect mechanism to run"
                        )
                        raise

                    self.logger.warning(
                        f"Status processing timed out; retrying in "
                        f"{retry_delay} seconds "
                        f"({consecutive_timeouts}/{max_timeout_retries})"
                    )

                    await sleep(retry_delay)
                    continue

                raise



    async def _monitor_txs(self, wallet: 'Wallet') -> None:
        '''Raises: RPCError, BatchError, TaskTimeout, DisconnectSessionError'''
        # When the wallet receives notification of new transactions, it signals that this
        # monitoring loop should awaken. The loop retrieves all outstanding transaction data and
        # proofs in parallel. However, the prerequisite for needing a proof for a transaction is
        # first having it's data. So after fetching transactions, it becomes necessary to fetch
        # proofs again, and loop at least twice. So this loop only blocks if it knows for sure
        # there are no outstanding needs for either transaction data or proof.
        retry_delay = 2

        while True:
            await self._wait_for_rate_limit()

            # The set of transactions we know about, but lack the actual transaction data for.
            wanted_tx_map = wallet.missing_transactions()
            # The set of transactions we have data for, but not proof for.
            wanted_proof_map = wallet.unverified_transactions()

            coros = []
            if wanted_tx_map:
                coros.append(self._request_transactions(wallet, wanted_tx_map))
            if wanted_proof_map:
                coros.append(self._request_proofs(wallet, wanted_proof_map))
            if not coros:
                for account in wallet.get_accounts():
                    account.poll_used_key_detection(every_n_seconds=20)

                await wallet.txs_changed_event.wait()
                wallet.txs_changed_event.clear()

            if coros:
                async with TaskGroup() as group:
                    tasks = [
                        await group.spawn(coro)
                        for coro in coros
                    ]

                failed = any(
                    task.result()
                    for task in tasks
                )

                if failed:
                    await sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 30)
                else:
                    retry_delay = 2

    async def _monitor_active_keys(self, account) -> None:
        '''Raises: RPCError, TaskTimeout'''
        session = await self._main_session()
        additional_keys = set(account.existing_active_keys())
        while True:
            session.logger.info(f'subscribing to {len(additional_keys):,d} new keys for {account}')
            # Do in reverse to require fewer account re-sync loops
            pairs = [ (k, script_type, scripthash_hex(script)) for k in additional_keys
                for script_type, script in account.get_possible_scripts_for_id(k) ]
            pairs.reverse()
            await session.subscribe_to_triples(account, pairs)
            additional_keys = await account.new_activated_keys()
            session = await self._main_session()

    async def _monitor_inactive_keys(self, account) -> None:
        '''Raises: RPCError, TaskTimeout'''
        while True:
            keys = await account.new_deactivated_keys()
            session = await self._main_session()
            session.logger.info(f'unsubscribing from {len(keys):,d} '+
                f'deactivated keys for {account}')
            pairs = [ (k, script_type, scripthash_hex(script)) for k in keys
                for script_type, script in account.get_possible_scripts_for_id(k) ]
            await session.unsubscribe_from_pairs(account, pairs)

    async def _maintain_wallet(self, wallet):
        logger.info('maintaining wallet %s', wallet)
        try:
            while True:
                session = await self._main_session()

                try:
                    async with TaskGroup() as group:
                        await group.spawn(self._monitor_txs, wallet)

                        # Stop wallet monitoring when its main session closes.
                        await session._closed_event.wait()
                        await group.cancel_remaining()

                except (RPCError, BatchError, DisconnectSessionError, TaskTimeout) as error:
                    blacklist = isinstance(error, DisconnectSessionError) and error.blacklist

                    # Never disconnect a replacement session because of an
                    # error originating from an older session.
                    if session is self.main_session():
                        logger.error(
                            "Wallet monitor disconnecting main session for %s: %s (%s)",
                            wallet,
                            error,
                            type(error).__name__,
                            exc_info=True,
                        )
                        await session.disconnect(
                            str(error),
                            blacklist=blacklist
                        )

                # Wait for the old session to be fully removed before
                # restarting wallet monitoring.
                while session in self.sessions:
                    await sleep(0.1)

        finally:
            logger.info('stopped maintaining %s', wallet)



    async def _monitor_electrumr_sync(self, account):
        """Detect used future keys and recover incomplete ElectrumR syncs."""
        if account.type() in (
            AccountType.IMPORTED_ADDRESS,
            AccountType.IMPORTED_PRIVATE_KEY,
        ):
            return

        lookahead_count = 20
        request_delay = 0.25
        initial_delay = 45
        check_interval = 120
        recovery_cooldown = 300

        derive_script_template = getattr(
            account, "derive_script_template", None
        )
        get_next_derivation_index = getattr(
            account, "get_next_derivation_index", None
        )

        if not callable(derive_script_template) or not callable(
            get_next_derivation_index
        ):
            return

        while True:
            session = await self._main_session()

            # This is the existing ElectrumR capability gate.
            # ElectrumX accounts do not receive any watchdog requests.
            if not session.history_pages_supported:
                return

            await account._synchronized_event.wait()
            await sleep(initial_delay)

            if session is not self.main_session():
                continue

            if not account._synchronized_event.is_set():
                continue

            used_keys = []
            probe_failed = False

            probe_start_indexes = None
            try:
                probe_start_indexes = (
                    get_next_derivation_index(RECEIVING_SUBPATH),
                    get_next_derivation_index(CHANGE_SUBPATH),
                )
                for derivation_parent in (
                    RECEIVING_SUBPATH,
                    CHANGE_SUBPATH,
                ):
                    next_index = (
                        probe_start_indexes[0]
                        if derivation_parent == RECEIVING_SUBPATH
                        else probe_start_indexes[1]
                    )
                    for offset in range(lookahead_count):
                        index = next_index + offset
                        derivation_path = (
                            tuple(derivation_parent) + (index,)
                        )

                        script_template = derive_script_template(
                            derivation_path
                        )
                        script_hash = scripthash_hex(
                            script_template.to_script()
                        )

                        response = await session.send_request(
                            "blockchain.scripthash.get_history_count",
                            [script_hash],
                        )

                        if type(response) in (int, float):
                            count = response
                        elif isinstance(response, dict):
                            if response.get("exact") is not True:
                                raise ValueError(
                                    "ElectrumR returned an inexact "
                                    "history count"
                                )
                            count = response.get("total")
                        else:
                            raise ValueError(
                                "Unexpected history count response"
                            )

                        if (
                            type(count) not in (int, float)
                            or count < 0
                            or (
                                type(count) is float
                                and not count.is_integer()
                            )
                        ):
                            raise ValueError(
                                "Invalid ElectrumR history count"
                            )

                        count = int(count)

                        if count > 0:
                            used_keys.append(
                                (derivation_parent, index, count)
                            )

                        await sleep(request_delay)

            except (RPCError, TaskTimeout) as error:
                self.logger.warning(
                    "ElectrumR watchdog probe failed for %s: %s",
                    account,
                    error,
                )
                probe_failed = True

            except Exception:
                self.logger.exception(
                    "ElectrumR watchdog encountered an error for %s",
                    account,
                )
                probe_failed = True

            if probe_failed:
                await sleep(check_interval)
                continue

            current_indexes = (
                get_next_derivation_index(RECEIVING_SUBPATH),
                get_next_derivation_index(CHANGE_SUBPATH),
            )

            if (
                not account._synchronized_event.is_set()
                or current_indexes != probe_start_indexes
            ):
                self.logger.debug(
                    "ElectrumR watchdog discarded probe for %s: "
                    "account synchronization changed during probing",
                    account,
                )
                await sleep(check_interval)
                continue

            if used_keys:
                self.logger.warning(
                    "ElectrumR watchdog found %d used future keys "
                    "for %s",
                    len(used_keys),
                    account,
                )

                for derivation_parent, index, count in used_keys:
                    self.logger.warning(
                        "Future used key: chain=%s index=%d "
                        "history_count=%d",
                        derivation_parent,
                        index,
                        count,
                    )

                async with self._electrumr_recovery_lock:
                    current_session = self.main_session()

                    if current_session is not session:
                        continue

                    now = time.monotonic()

                    if (
                        self._electrumr_last_recovery is not None
                        and now - self._electrumr_last_recovery
                        < recovery_cooldown
                    ):
                        self.logger.info(
                            "ElectrumR recovery cooldown active; "
                            "skipping disconnect"
                        )
                    else:
                        self._electrumr_last_recovery = now

                        self.logger.warning(
                            "Disconnecting ElectrumR session to "
                            "recover incomplete wallet synchronization"
                        )

                        await session.disconnect(
                            "automatic ElectrumR synchronization recovery"
                        )

            else:
                self.logger.info(
                    "ElectrumR watchdog found no used future keys "
                    "for %s",
                    account,
                )

            await sleep(check_interval)


    async def _maintain_account(self, account):
        '''Put all tasks for a single account in a group so they can be cancelled together.'''
        logger.info(f'maintaining account {account}')
        try:
            while True:
                logger.info(f'renewing maintaining account {account}')
                try:
                    async with TaskGroup() as group:
                        await group.spawn(self._monitor_active_keys, account)
                        await group.spawn(self._monitor_inactive_keys, account)
                        await group.spawn(account.synchronize_loop)
                        await group.spawn(
                            self._monitor_electrumr_sync, account
                        )

                        # None of the above bvlock on things that necessarily are network events.
                        # So we explicitly detect that and handle it.
                        session = await self._main_session()
                        await session._closed_event.wait()
                        await group.cancel_remaining()
                except (RPCError, BatchError, DisconnectSessionError, TaskTimeout) as error:
                    blacklist = isinstance(error, DisconnectSessionError) and error.blacklist
                    session = self.main_session()
                    if session:
                        logger.error(
                            "Account monitor disconnecting main session for %s: %s (%s)",
                             account,
                             error,
                            type(error).__name__,
                            exc_info=True,
                        )
                        await session.disconnect(str(error), blacklist=blacklist)
                subs = SVSession._subs_by_account.pop(account, None)
                if subs is not None:
                    for script_hash in subs:
                        SVSession._keyinstance_map.pop(script_hash, None)

                account.request_count = 0
                account.response_count = 0
                wallet = account.get_wallet()
                wallet.request_count = 0
                wallet.response_count = 0
        finally:
            await SVSession.unsubscribe_account(account, self.main_session())
            logger.info(f'stopped maintaining account {account}')


    async def _collect_historical_decoys(self):
        """Run one bounded historical decoy collection pass."""
        try:
            local_height = self.get_local_height()

            if local_height <= 0:
                self.logger.warning(
                    "Skipping historical decoy collection: "
                    "local chain height unavailable"
                )
                return

            self.logger.info(
                "Starting historical decoy collection at local height %d",
                local_height,
            )

            requests_made = await self.decoy_collector.collect_historical(
                local_height,
                self.proxy,
            )

            self.logger.info(
                "Historical decoy collection finished; "
                "%d metadata requests completed",
                requests_made,
            )

        except asyncio.CancelledError:
            raise

        except Exception:
            self.logger.exception(
                "Historical decoy collection failed"
            )


    async def _collect_decoys(self):
        """Prepare a shared candidate pool for per-wallet subscriptions."""
        try:
            # Collect historical candidates before preparing subscriptions.
            await self._collect_historical_decoys()

            # Ensure the in-memory pool includes all persisted candidates.
            self.decoy_manager.load_pool()

            candidates = self.decoy_manager.candidates
            local_count = sum(
                1 for candidate in candidates
                if candidate["history_source"] == "local-random"
            )

            # Maintain at least 20 candidates and at least one local blank.
            needed = max(0, DECOY_SUBSCRIPTION_COUNT - len(candidates))

            if local_count == 0:
                needed = max(needed, 1)

            if needed:
                added = self.decoy_collector.collect_blank(needed)
                self.logger.info(
                    "Added %d local blank decoys to the pool",
                    added,
                )

            self.logger.info(
                "Decoy candidate pool ready: %d total, %d historical, "
                "%d local",
                len(self.decoy_manager.candidates),
                len(self.decoy_manager.candidates) - sum(
                    1 for candidate in self.decoy_manager.candidates
                    if candidate["history_source"] == "local-random"
                ),
                sum(
                    1 for candidate in self.decoy_manager.candidates
                    if candidate["history_source"] == "local-random"
                ),
            )

        except Exception:
            self.logger.exception("Failed to prepare decoy subscriptions")

        finally:
            self.decoy_hashes_ready_event.set()


    async def _monitor_decoy_subscriptions(self):
        """Maintain decoy subscriptions for active wallets on the main session."""
        await self.decoy_hashes_ready_event.wait()

        while True:
            session = await self._main_session()
            subscribed_hashes = set()

            while True:
                # Clear before taking the snapshot. If the wallet set changes
                # during preparation or subscription, the event remains set.
                self.decoy_wallets_changed_event.clear()

                server_identity = (
                    session.server.host,
                    session.server.port,
                    session.server.protocol,
                )

                all_hashes = []

                for wallet in list(self._active_wallets):
                    try:
                        secret = wallet.get_decoy_subscription_secret()
                        wallet_hashes = (
                            self.decoy_manager.select_hashes_for_wallet(
                                secret,
                                server_identity,
                                DECOY_SUBSCRIPTION_COUNT,
                            )
                        )
                        all_hashes.extend(wallet_hashes)
                    except Exception:
                        self.logger.exception(
                            "Failed to select decoys for wallet"
                        )

                desired_hashes = list(dict.fromkeys(all_hashes))
                new_hashes = [
                    script_hash for script_hash in desired_hashes
                    if script_hash not in subscribed_hashes
                ]

                if new_hashes:
                    self.logger.info(
                        "Subscribing %d additional decoy scripts "
                        "for %d active wallets",
                        len(new_hashes),
                        len(self._active_wallets),
                    )

                    try:
                        failed_hashes = await session.subscribe_to_decoys(
                            new_hashes
                        )
                        failed_hashes = set(failed_hashes or [])

                        subscribed_hashes.update(
                            script_hash for script_hash in new_hashes
                            if script_hash not in failed_hashes
                        )

                    except asyncio.CancelledError:
                        if session._closed_event.is_set():
                            self.logger.info(
                                "Decoy subscription interrupted because "
                                "the main session closed"
                            )
                            break

                        # Preserve cancellation of the monitor itself.
                        raise

                    except (TaskTimeout, RPCError) as e:
                        self.logger.warning(
                            "Decoy subscription setup failed: %s", e
                        )

                    except Exception:
                        self.logger.exception(
                            "Unexpected error subscribing to decoys"
                        )

                # Wait for either a wallet-set change or session closure.
                wallet_change_task = asyncio.create_task(
                    self.decoy_wallets_changed_event.wait()
                )
                session_closed_task = asyncio.create_task(
                    session._closed_event.wait()
                )

                try:
                    done, pending = await asyncio.wait(
                        (wallet_change_task, session_closed_task),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in (wallet_change_task, session_closed_task):
                        if not task.done():
                            task.cancel()

                    await asyncio.gather(
                        wallet_change_task,
                        session_closed_task,
                        return_exceptions=True,
                    )

                if session_closed_task in done:
                    break

            while session in self.sessions:
                await sleep(0.1)

            self.logger.info(
                "Main session closed; decoy subscriptions will be "
                "restored on the next connection"
            )

    async def _main_session(self):
        while True:
            session = self.main_session()
            if session:
                return session
            await self.sessions_changed_event.wait()

    async def _random_session(self):
        while not self.sessions:
            logger.info('waiting for new session')
            await self.sessions_changed_event.wait()
        return random.choice(self.sessions)

    #
    # API exposed to SVSession
    #

    async def session_established(self, session):
        self.sessions.append(session)
        self.sessions_changed_event.set()
        self.sessions_changed_event.clear()
        self.trigger_callback('sessions')
        if session.server is self.main_server:
            self.trigger_callback('status')
            return True
        return False

    async def session_closed(self, session):
        self.sessions.remove(session)
        self.sessions_changed_event.set()
        self.sessions_changed_event.clear()
        if session.server is self.main_server:
            self.trigger_callback('status')
        self.trigger_callback('sessions')

    #
    # External API
    #

    async def shutdown_wait(self):
        self.future.cancel()
        await self.shutdown_complete_event.wait()
        if len(self.sessions) != 0:
            logger.debug("Networks shutdown leaked %d sessions", len(self.sessions))
        logger.debug('stopped')

    def auto_connect(self):
        return app_state.config.get('auto_connect', True)

    def is_connected(self):
        return self.main_session() is not None

    def main_session(self):
        '''Returns the session, if any, connected to main_server.'''
        for session in self.sessions:
            if session.server is self.main_server:
                return session
        return None

    def get_servers(self):
        return SVServer.all_servers.values()

    def add_wallet(self, wallet: 'Wallet') -> None:
        app_state.async_.spawn(self._wallet_jobs.put, ('add', wallet))

    def remove_wallet(self, wallet: 'Wallet') -> None:
        app_state.async_.spawn(self._wallet_jobs.put, ('remove', wallet))

    def add_account(self, account):
        app_state.async_.spawn(self.account_jobs.put, ('add', account))

    def remove_account(self, account):
        app_state.async_.spawn(self.account_jobs.put, ('remove', account))

    def chain(self):
        main_session = self.main_session()
        if main_session:
            return main_session.chain
        return app_state.headers.longest_chain()

    def get_local_height(self) -> int:
        chain = self.chain()
        # This can be called from network_dialog.py when there is no chain
        return chain.height if chain else 0

    def get_server_height(self) -> int:
        main_session = self.main_session()
        if main_session and main_session.tip:
            return main_session.tip.height
        return 0

    def backfill_headers_at_heights(self, heights: List[int]) -> None:
        app_state.async_.spawn(self._backfill_headers_at_heights, heights)

    async def _backfill_headers_at_heights(self, heights: List[int]) -> None:
        main_session = self.main_session()
        if main_session:
            await main_session._request_headers_at_heights(heights)
            self.trigger_callback('on_header_backfill')

    def set_server(self, server, auto_connect) -> None:
        config = app_state.config
        config.set_key('server', server, True)
        if config.get('server') is server:
            app_state.config.set_key('auto_connect', auto_connect, False)
            app_state.async_.spawn(self._set_main_server, server, SwitchReason.user_set)

    def set_proxy(self, proxy) -> None:
        if str(proxy) == str(self.proxy):
            return
        app_state.config.set_key("proxy", proxy, False)
        # See if config accepted the update
        if str(app_state.config.get('proxy')) == str(proxy):
            self.proxy = proxy
            logger.info(f"Set proxy to {proxy}")
            app_state.async_.spawn(self._restart_network)

    def sessions_by_chain(self):
        '''Return a map {chain: sessions} for each chain being followed by any session.'''
        result = defaultdict(list)
        for session in self.sessions:
            if session.chain:
                result[session.chain].append(session)
        return result

    def status(self) -> Dict[str, Any]:
        return {
            'server': str(self.main_server),
            'blockchain_height': self.get_local_height(),
            'server_height': self.get_server_height(),
            'spv_nodes': len(self.sessions),
            'connected': self.is_connected(),
            'auto_connect': self.auto_connect(),
        }

    # FIXME: this should be removed; its callers need to be fixed
    def request_and_wait(self, method, args):
        async def send_request():
            # We'll give 10 seconds for the wallet to reconnect..
            async with timeout_after(10):
                session = await self._main_session()
            return await session.send_request(method, args)

        return app_state.async_.spawn_and_wait(send_request)

    def broadcast_transaction_and_wait(self, transaction: Union[str, Transaction]) -> str:
        print(f"broadcast_transaction_and_wait called with type: {type(transaction)}")
        if isinstance(transaction, str):
            # transaction is already a hex string
            tx_hex = transaction
            print("Using tx hex string directly")
        else:
            serialized = transaction.serialize()
            print(f"Serialized transaction type: {type(serialized)}")
            if isinstance(serialized, bytes):
                tx_hex = serialized.hex()
            elif isinstance(serialized, str):
                # serialize() returned a hex string already
                tx_hex = serialized
            else:
                raise TypeError(f"Unexpected type from serialize(): {type(serialized)}")
            print("Prepared tx_hex:", tx_hex[:20] + "...")

        return self.request_and_wait('blockchain.transaction.broadcast', [tx_hex])



    def create_checkpoint(self, height=None):
        '''Handy utility to dump a checkpoint for networks.py when preparing a new release.'''
        headers_obj = app_state.headers
        chain = headers_obj.longest_chain()
        if height is None:
            height = max(0, chain.height - 6)
        prev_work = headers_obj.chainwork_to_height(chain, height - 1)
        header_info = self.request_and_wait('blockchain.block.header', [height, height])
        header_hex = header_info['header']
        merkle_root = header_info['root']

        print(
            f"    CHECKPOINT = CheckPoint(bytes.fromhex(\n"
            f"        '{header_hex[:80]}'\n"
            f"        '{header_hex[80:]}'\n"
            f"    ), height={height}, prev_work={hex(prev_work)})\n"
            f"\n"
            f"    VERIFICATION_BLOCK_MERKLE_ROOT = (\n"
            f"        '{merkle_root}'\n"
            f"    )\n"
        )


JSON.register(SVServerState, SVServer, SVProxy)

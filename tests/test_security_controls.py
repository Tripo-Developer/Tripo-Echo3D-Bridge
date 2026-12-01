"""Tests for WebSocket Origin filtering, pairing tokens, and explicit upload confirmation."""
import asyncio
import json
import os
import queue
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus

from desktop_app import RelayRuntime
from echo3d_bridge.server import MAX_MESSAGE_BYTES, Relay, is_allowed_origin


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class OriginAllowlistTests(unittest.TestCase):
    def test_studio_and_echo3d_origin_rules(self):
        self.assertTrue(is_allowed_origin('/', None))
        self.assertTrue(is_allowed_origin('/', 'https://studio.tripo3d.ai'))
        self.assertTrue(is_allowed_origin('/', 'https://www.tripo3d.com'))
        self.assertTrue(is_allowed_origin('/', 'http://127.0.0.1:60710'))
        self.assertTrue(is_allowed_origin('/', 'http://localhost:60710'))
        self.assertFalse(is_allowed_origin('/', 'null'))
        self.assertFalse(is_allowed_origin('/', ''))
        self.assertFalse(is_allowed_origin('/', 'http://studio.tripo3d.ai'))
        self.assertFalse(is_allowed_origin('/', 'https://evil.example'))
        self.assertFalse(is_allowed_origin('/', 'https://console.echo3d.com'))

        self.assertTrue(is_allowed_origin('/echo3d', 'https://console.echo3d.com'))
        self.assertTrue(is_allowed_origin('/echo3d', 'http://127.0.0.1:60710'))
        self.assertFalse(is_allowed_origin('/echo3d', 'https://studio.tripo3d.ai'))

        with patch.dict(os.environ, {'TRIPO_BRIDGE_ALLOWED_ORIGINS': 'https://staging.example.com'}):
            self.assertTrue(is_allowed_origin('/', 'https://staging.example.com'))

    def test_runtime_rejects_disallowed_browser_origin(self):
        port = _free_port()
        with tempfile.TemporaryDirectory() as folder:
            events = queue.Queue()
            runtime = RelayRuntime(events, Path(folder), port=port, retry_interval=0.05)
            runtime.start()
            try:
                while True:
                    event, _payload = events.get(timeout=5)
                    if event == 'ready':
                        break

                async def try_bad_origin():
                    with self.assertRaises(InvalidStatus) as ctx:
                        async with connect(
                            f'ws://127.0.0.1:{port}/',
                            origin='https://evil.example',
                            proxy=None,
                        ):
                            pass
                    self.assertEqual(ctx.exception.response.status_code, 403)

                asyncio.run(try_bad_origin())
            finally:
                runtime.stop()


class PairingAndConfirmationTests(unittest.TestCase):
    def test_pairing_token_enforced_for_echo3d(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as folder:
                relay = Relay(
                    inbox=Path(folder),
                    pairing_token='secret-token-123',
                    require_pairing_for=('echo3d',),
                )
                async with serve(relay.handle, '127.0.0.1', 0, max_size=MAX_MESSAGE_BYTES) as server:
                    port = server.sockets[0].getsockname()[1]
                    async with connect(f'ws://127.0.0.1:{port}/echo3d', proxy=None) as ws:
                        await ws.send(json.dumps({
                            'type': 'handshake',
                            'payload': {'protocolVersion': '1.1.0'},
                        }))
                        reply = json.loads(await asyncio.wait_for(ws.recv(), 2))
                        self.assertFalse(reply['payload']['success'])
                        self.assertIn('pairing token', reply['payload']['message'])

                    async with connect(f'ws://127.0.0.1:{port}/echo3d', proxy=None) as ws:
                        await ws.send(json.dumps({
                            'type': 'handshake',
                            'payload': {'protocolVersion': '1.1.0', 'pairingToken': 'secret-token-123'},
                        }))
                        reply = json.loads(await asyncio.wait_for(ws.recv(), 2))
                        self.assertTrue(reply['payload']['success'])

        asyncio.run(scenario())

    def test_explicit_confirmation_gates_and_cancels_delivery(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as folder:
                emitted = []
                relay = Relay(
                    event_sink=lambda event, payload: emitted.append((event, payload)),
                    inbox=Path(folder),
                    require_confirmation=True,
                )
                async with serve(relay.handle, '127.0.0.1', 0, max_size=MAX_MESSAGE_BYTES) as server:
                    port = server.sockets[0].getsockname()[1]
                    async with connect(f'ws://127.0.0.1:{port}/', proxy=None) as studio, \
                               connect(f'ws://127.0.0.1:{port}/echo3d', proxy=None) as receiver:
                        for ws in (studio, receiver):
                            await ws.send(json.dumps({
                                'type': 'handshake',
                                'payload': {'protocolVersion': '1.1.0'},
                            }))
                            ack = json.loads(await asyncio.wait_for(ws.recv(), 2))
                            self.assertTrue(ack['payload']['success'])

                        glb = b'glTF' + b'\x00' * 16
                        header = json.dumps({
                            'type': 'file_transfer',
                            'payload': {
                                'fileId': 'model-1',
                                'fileName': 'chair.glb',
                                'fileType': 'glb',
                                'chunkIndex': 0,
                                'chunkTotal': 1,
                                'chunkSize': len(glb),
                            },
                        }).encode('utf-8')
                        await studio.send(header + glb)
                        for _ in range(4):
                            await asyncio.wait_for(studio.recv(), 2)

                        with self.assertRaises(asyncio.TimeoutError):
                            await asyncio.wait_for(receiver.recv(), 0.2)

                        pending = [p for e, p in emitted if e == 'confirmation_pending']
                        self.assertEqual(len(pending), 1)
                        delivery_id = pending[0]['deliveryId']
                        self.assertEqual(len(relay.unconfirmed()), 1)

                        self.assertTrue(await relay.set_delivery_decision(delivery_id, True))
                        frame = await asyncio.wait_for(receiver.recv(), 2)
                        self.assertIsInstance(frame, bytes)
                        self.assertIn(b'chair.glb', frame)

                        # Now test cancellation for a second model
                        header2 = json.dumps({
                            'type': 'file_transfer',
                            'payload': {
                                'fileId': 'model-2',
                                'fileName': 'lamp.glb',
                                'fileType': 'glb',
                                'chunkIndex': 0,
                                'chunkTotal': 1,
                                'chunkSize': len(glb),
                            },
                        }).encode('utf-8')
                        await studio.send(header2 + glb)
                        for _ in range(4):
                            await asyncio.wait_for(studio.recv(), 2)
                        pending2 = [p for e, p in emitted if e == 'confirmation_pending']
                        self.assertEqual(len(pending2), 2)
                        self.assertTrue(await relay.set_delivery_decision(pending2[1]['deliveryId'], False))
                        self.assertEqual(relay.unconfirmed(), [])
                        self.assertEqual(len(relay.pending()), 1)  # only the first unacked model

        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()

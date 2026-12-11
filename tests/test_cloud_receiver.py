import asyncio
import base64
import hashlib
import json
import struct
import tempfile
import threading
import unittest
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from cloud_receiver import (
    CredentialVerificationError,
    Ledger,
    Receiver,
    UploadRejected,
    UploadUncertain,
    forget_tokens,
    upload,
    validate_glb,
    verify_credentials,
)
from echo3d_bridge.server import Relay, MAX_MESSAGE_BYTES, CHUNK_BYTES


def glb(padding=0):
    data = json.dumps({'asset': {'version': '2.0'}, 'scene': 0, 'scenes': [{}]}).encode()
    data += b' ' * ((-len(data)) % 4 + padding)
    return struct.pack('<4sIIII', b'glTF', 2, 20 + len(data), len(data), 0x4E4F534A) + data


def envelope(kind, **payload):
    return json.dumps(dict(type=kind, payload=payload))


CREDS = {'key': 'test-collection', 'clientId': 'test-client-id', 'clientSecret': 'not-a-real-secret',
         'secKey': 'not-a-real-security-key'}
TOKEN = {'access_token': 'test-access-token', 'token_type': 'Bearer', 'expires_in': 3600}


def oauth(handler, token_calls=None, token=TOKEN):
    """MockTransport that answers the OAuth token request itself and hands every other request to `handler`."""
    def route(request):
        if request.url.path == '/oauth/token':
            if token_calls is not None:
                token_calls.append(request)
            return httpx.Response(200, json=token)
        return handler(request)
    return httpx.MockTransport(route)


class CloudUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'tiny.glb'
        self.path.write_bytes(glb())
        self.creds = dict(CREDS)
        forget_tokens()

    def tearDown(self):
        forget_tokens()
        self.temp.cleanup()

    def test_valid_glb_hash(self):
        self.assertEqual(validate_glb(self.path), hashlib.sha256(glb()).hexdigest())

    def test_invalid_glb(self):
        for data in [b'', b'glTF', b'not a valid GLB file', glb()[:-1], glb() + b'junk']:
            self.path.write_bytes(data)
            with self.assertRaises(ValueError):
                validate_glb(self.path)

    def test_invalid_chunk(self):
        data = bytearray(glb())
        struct.pack_into('<I', data, 16, 0x1234)
        self.path.write_bytes(data)
        with self.assertRaises(ValueError):
            validate_glb(self.path)

    def test_multipart_exact_fields_and_binary(self):
        calls = []
        def handler(request):
            body = request.read()
            calls.append(request)
            self.assertEqual(str(request.url), 'https://api.echo3d.com/upload')
            self.assertEqual(request.method, 'POST')
            self.assertIn('multipart/form-data', request.headers['Content-Type'])
            self.assertEqual(request.headers['Authorization'], 'Bearer test-access-token')
            form = {'key': 'test-collection', 'secKey': 'not-a-real-security-key',
                    'target_type': '2', 'noProcessingWait': 'true', 'allowDuplicate': 'false'}
            for key, value in form.items():
                self.assertIn(f'name="{key}"'.encode(), body)
                self.assertIn(value.encode(), body)
            # The API client and the token authenticate the request; they are never part of the form.
            for leaked in (b'clientId', b'clientSecret', b'test-client-id', b'not-a-real-secret', b'test-access-token'):
                self.assertNotIn(leaked, body)
            self.assertIn(glb(), body)
            self.assertIn(b'filename="_cat.glb"', body)
            return httpx.Response(200, json={'id': 'asset-123'})
        self.assertEqual(upload(self.path, '../cat.glb', self.creds, oauth(handler)), 'asset-123')
        self.assertEqual(len(calls), 1)

    def test_token_requested_with_basic_auth_and_reused(self):
        token_calls, upload_calls = [], []
        def handler(request):
            upload_calls.append(request)
            self.assertEqual(request.headers['Authorization'], 'Bearer test-access-token')
            return httpx.Response(200, json={'id': 'asset-1'})
        transport = oauth(handler, token_calls)
        self.assertEqual(upload(self.path, 'a.glb', self.creds, transport), 'asset-1')
        self.assertEqual(upload(self.path, 'b.glb', self.creds, transport), 'asset-1')
        self.assertEqual(len(upload_calls), 2)
        self.assertEqual(len(token_calls), 1)  # cached, not requested for every upload
        request = token_calls[0]
        self.assertEqual(str(request.url), 'https://api.echo3d.com/oauth/token')
        self.assertEqual(request.headers['Authorization'],
                         'Basic ' + base64.b64encode(b'test-client-id:not-a-real-secret').decode())
        self.assertEqual(request.read(), b'grant_type=client_credentials')

    def test_short_lived_token_is_not_reused(self):
        token_calls = []
        short = {'access_token': 'short-lived', 'token_type': 'Bearer', 'expires_in': 30}
        transport = oauth(lambda r: httpx.Response(200, json={'id': 'a'}), token_calls, short)
        upload(self.path, 'a.glb', self.creds, transport)
        upload(self.path, 'b.glb', self.creds, transport)
        self.assertEqual(len(token_calls), 2)

    def test_rejected_cached_token_is_replaced_and_upload_retried_once(self):
        tokens = iter(['old-token', 'new-token'])
        seen = []
        def route(request):
            if request.url.path == '/oauth/token':
                return httpx.Response(200, json={'access_token': next(tokens), 'token_type': 'Bearer', 'expires_in': 3600})
            seen.append(request.headers['Authorization'])
            if request.headers['Authorization'] == 'Bearer old-token' and len(seen) > 1:
                return httpx.Response(401, headers={'WWW-Authenticate': 'Bearer error="invalid_token"'},
                                      json={'error': 'invalid_token', 'error_description': 'The token expired.'})
            return httpx.Response(200, json={'id': 'asset-2'})
        transport = httpx.MockTransport(route)
        self.assertEqual(upload(self.path, 'a.glb', self.creds, transport), 'asset-2')  # caches old-token
        self.assertEqual(upload(self.path, 'b.glb', self.creds, transport), 'asset-2')  # old-token now rejected
        self.assertEqual(seen, ['Bearer old-token', 'Bearer old-token', 'Bearer new-token'])

    def test_freshly_issued_token_that_is_rejected_is_not_retried(self):
        token_calls, upload_calls = [], []
        def handler(request):
            upload_calls.append(request)
            return httpx.Response(401, headers={'WWW-Authenticate': 'Bearer error="invalid_token"'},
                                  json={'error': 'invalid_token', 'error_description': 'A valid access token is required.'})
        with self.assertRaises(UploadRejected) as caught:
            upload(self.path, 'a.glb', self.creds, oauth(handler, token_calls))
        self.assertEqual((len(upload_calls), len(token_calls)), (1, 1))
        self.assertIn('invalid_token', str(caught.exception))
        for secret in ('not-a-real-secret', 'test-access-token', 'test-client-id'):
            self.assertNotIn(secret, str(caught.exception))

    def test_invalid_token_error_without_challenge_header_is_still_a_token_rejection(self):
        with self.assertRaises(UploadRejected):
            upload(self.path, 'a.glb', self.creds,
                   oauth(lambda r: httpx.Response(401, json={'error': 'invalid_token'})))

    def test_token_failure_is_rejected_before_any_upload(self):
        def route(request):
            self.assertEqual(request.url.path, '/oauth/token')
            return httpx.Response(401, headers={'WWW-Authenticate': 'Basic realm="echo3D"'},
                                  json={'error': 'invalid_client', 'error_description': 'Client authentication failed.'})
        with self.assertRaises(UploadRejected) as caught:
            upload(self.path, 'a.glb', self.creds, httpx.MockTransport(route))
        self.assertIn('invalid_client', str(caught.exception))
        self.assertNotIn('not-a-real-secret', str(caught.exception))

    def test_token_network_failure_is_rejected_before_any_upload(self):
        def route(request):
            raise httpx.ConnectError('not-a-real-secret', request=request)
        with self.assertRaises(UploadRejected) as caught:
            upload(self.path, 'a.glb', self.creds, httpx.MockTransport(route))
        self.assertNotIn('not-a-real-secret', str(caught.exception))

    def test_missing_api_client_is_rejected_without_network(self):
        def forbidden(request):
            raise AssertionError('no request may be sent')
        for creds in ({'key': 'k'}, {'key': 'k', 'clientId': 'only-an-id'},
                      {'key': 'k', 'email': 'a@b.c', 'userKey': 'legacy-key'}):
            with self.assertRaises(UploadRejected) as caught:
                upload(self.path, 'a.glb', creds, httpx.MockTransport(forbidden))
            self.assertIn('API client', str(caught.exception))

    def test_unusable_token_responses_are_rejected(self):
        payloads = ({}, {'access_token': ''}, {'access_token': 'bad token'}, {'access_token': 'abc\r\nX-Injected: 1'},
                    {'access_token': 'abc', 'token_type': 'mac'}, {'access_token': 5}, {'access_token': 'a' * 5000})
        for payload in payloads:
            forget_tokens()
            with self.assertRaises(UploadRejected):
                upload(self.path, 'a.glb', self.creds,
                       httpx.MockTransport(lambda r, p=payload: httpx.Response(200, json=p)))

    def test_http200_plain_text_is_not_success(self):
        for body in ['Key test-collection not found!', 'Processing did not complete in expected time. Your file was queued sucessfully and added to your collection.', 'OK']:
            with self.assertRaises(UploadUncertain):
                upload(self.path, 'cat.glb', self.creds, oauth(lambda r: httpx.Response(200, text=body)))

    def test_invalid_json_receipt(self):
        for data in [{}, [], {'id': ''}, {'id': 1}, {'id': 'bad\nreceipt'}, {'id': 'ok', 'error': 'bad key'}, {'error': 'bad key'}]:
            with self.assertRaises(UploadUncertain):
                upload(self.path, 'cat.glb', self.creds, oauth(lambda r: httpx.Response(200, json=data)))

    def test_http_errors_no_redirect_or_retries(self):
        for status in [302, 400, 401, 403, 429, 500]:
            calls = []
            def handler(r):
                calls.append(r)
                return httpx.Response(status, headers={'Location': 'https://example.invalid'}, text='not-a-real-secret')
            with self.assertRaises(UploadUncertain) as cm:
                upload(self.path, 'cat.glb', self.creds, oauth(handler))
            self.assertNotIn('not-a-real-secret', str(cm.exception))
            self.assertEqual(len(calls), 1)

    def test_timeout_not_retried(self):
        calls = []
        def handler(r):
            calls.append(r)
            raise httpx.ReadTimeout('not-a-real-secret', request=r)
        with self.assertRaises(UploadUncertain) as cm:
            upload(self.path, 'cat.glb', self.creds, oauth(handler))
        self.assertNotIn('not-a-real-secret', str(cm.exception))
        self.assertEqual(len(calls), 1)

    def test_response_limit(self):
        with self.assertRaises(UploadUncertain):
            upload(self.path, 'cat.glb', self.creds, oauth(lambda r: httpx.Response(200, content=b'x' * (1024 * 1024 + 1))))

    def test_ledger_persists(self):
        path = Path(self.temp.name) / 'receipts.sqlite3'
        ledger = Ledger(path)
        ledger.set('collection-a', 'delivery', 'sha', 'accepted', 'entry')
        ledger.close()
        ledger = Ledger(path)
        self.assertEqual(ledger.get('collection-a', 'delivery'), ('sha', 'accepted', 'entry'))
        self.assertIsNone(ledger.get('collection-b', 'delivery'))
        ledger.close()

    def test_ledger_delete_uncertain_never_removes_an_accepted_receipt(self):
        ledger = Ledger(Path(self.temp.name) / 'receipts.sqlite3')
        ledger.set('s', 'pending', 'sha', 'uncertain')
        ledger.set('s', 'done', 'sha', 'accepted', 'entry')
        ledger.delete_uncertain('s', 'pending')
        ledger.delete_uncertain('s', 'done')
        self.assertIsNone(ledger.get('s', 'pending'))
        self.assertEqual(ledger.get('s', 'done'), ('sha', 'accepted', 'entry'))
        ledger.close()

    def test_verify_credentials_accepts_valid_client_and_collection(self):
        queries = []
        def query_ok(request):
            queries.append(request)
            self.assertEqual(request.url.path, '/query')
            self.assertEqual(request.url.params.get('key'), self.creds['key'])
            self.assertEqual(request.url.params.get('secKey'), self.creds['secKey'])
            self.assertEqual(request.headers.get('authorization'), 'Bearer test-access-token')
            return httpx.Response(200, json={'apiKey': self.creds['key'], 'db': {}})
        self.assertTrue(verify_credentials(self.creds, oauth(query_ok)))
        self.assertEqual(len(queries), 1)

    def test_verify_credentials_flags_all_three_when_all_gibberish(self):
        def all_bad(request):
            if request.url.path == '/oauth/token':
                return httpx.Response(401, json={'error': 'invalid_client'})
            return httpx.Response(404, text='Collection not found')
        with self.assertRaises(CredentialVerificationError) as ctx:
            verify_credentials({'key': 'bad-key', 'clientId': 'bad-id', 'clientSecret': 'bad-secret'},
                               httpx.MockTransport(all_bad))
        self.assertEqual(ctx.exception.fields, ('key', 'clientId', 'clientSecret'))
        self.assertIn('填写错误', ctx.exception.ui_message)

    def test_verify_credentials_flags_only_api_client_when_collection_exists(self):
        def bad_client_good_collection(request):
            if request.url.path == '/oauth/token':
                return httpx.Response(401, json={'error': 'invalid_client'})
            return httpx.Response(401, json={'error': 'invalid_token'})
        with self.assertRaises(CredentialVerificationError) as ctx:
            verify_credentials({'key': 'real-key', 'clientId': 'bad-id', 'clientSecret': 'bad-secret'},
                               httpx.MockTransport(bad_client_good_collection))
        self.assertEqual(ctx.exception.fields, ('clientId', 'clientSecret'))

    def test_verify_credentials_flags_only_collection_key_on_404(self):
        with self.assertRaises(CredentialVerificationError) as ctx:
            verify_credentials(self.creds, oauth(lambda _r: httpx.Response(404, text='Collection not found')))
        self.assertEqual(ctx.exception.fields, ('key',))
        self.assertIn('Collection key', ctx.exception.ui_message)

    def test_verify_credentials_flags_security_key_when_rejected(self):
        with self.assertRaises(CredentialVerificationError) as ctx:
            verify_credentials(self.creds, oauth(lambda _r: httpx.Response(403, text='Invalid secKey')))
        self.assertEqual(ctx.exception.fields, ('secKey',))


class CloudIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.ledger = Ledger(self.root / 'receipts.sqlite3')
        self.relay = Relay(inbox=self.root / 'inbox', receipt_timeout=5, import_timeout=10)
        self.server = await serve(self.relay.handle, '127.0.0.1', 0, max_size=MAX_MESSAGE_BYTES, compression=None)
        self.url = 'ws://127.0.0.1:' + str(self.server.sockets[0].getsockname()[1])
        self.receiver_task = None
        self.calls = []

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        if self.receiver_task:
            await asyncio.wait_for(self.receiver_task, 3)
        self.ledger.close()
        self.temp.cleanup()

    def start_receiver(self, *, dry_run=False, fail=False, reject=False):
        def uploader(path, name, credentials):
            self.calls.append((path.read_bytes(), name))
            if fail:
                raise UploadUncertain('Simulated uncertain timeout')
            if reject:
                raise UploadRejected('Simulated authentication rejection')
            return upload(path, name, dict(CREDS),
                          oauth(lambda r: httpx.Response(200, json={'id': 'asset-test'})))
        self.receiver = Receiver(self.ledger, 'scope', {}, dry_run=dry_run, uploader=uploader)
        self.receiver_task = asyncio.create_task(self.receiver.run(self.url + '/echo3d'))

    async def send_model(self, data, name='test.glb'):
        async with connect(self.url + '/', max_size=MAX_MESSAGE_BYTES) as ws:
            await ws.send(envelope('handshake', protocolVersion='1.1.0'))
            await ws.recv()
            total = (len(data) + CHUNK_BYTES - 1) // CHUNK_BYTES
            for index in range(total):
                part = data[index*CHUNK_BYTES:(index+1)*CHUNK_BYTES]
                await ws.send(envelope('file_transfer', fileId='studio-file', fileName=name, fileType='glb', chunkIndex=index, chunkTotal=total, chunkSize=len(part)).encode() + part)
                ack = json.loads(await ws.recv())
                self.assertTrue(ack['payload']['success'])
            for _ in range(3):
                await ws.recv()
        return next((self.root / 'inbox').glob('*/metadata.json'))

    async def wait_until(self, test):
        for _ in range(300):
            if test():
                return
            await asyncio.sleep(.01)
        self.fail('Condition did not become true')

    async def test_multichunk_cloud_accepts_and_bridge_delivered(self):
        self.start_receiver()
        data = glb(5 * 1024 * 1024)
        meta = await self.send_model(data)
        await self.wait_until(lambda: json.loads(meta.read_text())['delivered'])
        self.assertEqual(self.calls, [(data, 'test.glb')])
        delivery = meta.parent.name
        self.assertEqual(self.ledger.get('scope', delivery)[1:], ('accepted', 'asset-test'))

    async def test_authentication_rejection_leaves_no_blocking_receipt(self):
        self.start_receiver(reject=True)
        meta = await self.send_model(glb())
        await self.wait_until(lambda: len(self.calls) == 1)
        await self.wait_until(lambda: self.receiver.current is None)
        # Refused before echo3D processed anything: nothing is recorded, so a retry is not blocked.
        self.assertIsNone(self.ledger.get('scope', meta.parent.name))
        self.assertFalse(json.loads(meta.read_text())['delivered'])

    async def test_redelivery_of_accepted_is_not_uploaded_again(self):
        meta = await self.send_model(glb())
        self.ledger.set('scope', meta.parent.name, hashlib.sha256(glb()).hexdigest(), 'accepted', 'old-asset')
        self.start_receiver()
        await self.wait_until(lambda: json.loads(meta.read_text())['delivered'])
        self.assertEqual(self.calls, [])

    async def test_uncertain_attempt_keeps_queue_and_blocks_retry(self):
        self.start_receiver(fail=True)
        meta = await self.send_model(glb())
        await self.wait_until(lambda: self.ledger.get('scope', meta.parent.name) is not None)
        await self.wait_until(lambda: self.receiver.current is None)
        self.assertFalse(json.loads(meta.read_text())['delivered'])
        self.assertEqual(self.ledger.get('scope', meta.parent.name)[1], 'uncertain')
        self.assertEqual(len(self.calls), 1)

    async def test_previous_uncertain_never_sends_request(self):
        meta = await self.send_model(glb())
        self.ledger.set('scope', meta.parent.name, hashlib.sha256(glb()).hexdigest(), 'uncertain')
        self.start_receiver()
        await self.wait_until(lambda: self.receiver.task is not None and self.receiver.task.done())
        self.assertEqual(self.calls, [])
        self.assertFalse(json.loads(meta.read_text())['delivered'])

    async def test_id_reused_with_different_bytes_is_blocked(self):
        meta = await self.send_model(glb())
        self.ledger.set('scope', meta.parent.name, 'different-hash', 'accepted', 'old-asset')
        self.start_receiver()
        await self.wait_until(lambda: self.receiver.task is not None and self.receiver.task.done())
        self.assertEqual(self.calls, [])
        self.assertFalse(json.loads(meta.read_text())['delivered'])

    async def test_dry_run_keeps_queue_and_never_calls_cloud(self):
        self.start_receiver(dry_run=True)
        meta = await self.send_model(glb())
        await self.wait_until(lambda: self.receiver.task is not None and self.receiver.task.done())
        self.assertEqual(self.calls, [])
        self.assertFalse(json.loads(meta.read_text())['delivered'])
        self.assertIsNone(self.ledger.get('scope', meta.parent.name))

    async def test_invalid_glb_keeps_queue_and_never_calls_cloud(self):
        self.start_receiver()
        meta = await self.send_model(b'glTF-but-invalid')
        await self.wait_until(lambda: self.receiver.task is not None and self.receiver.task.done())
        self.assertEqual(self.calls, [])
        self.assertFalse(json.loads(meta.read_text())['delivered'])

    async def test_socket_drop_during_http_preserves_receipt(self):
        started, release = threading.Event(), threading.Event()
        def uploader(path, name, credentials):
            started.set()
            release.wait(timeout=2)
            return 'accepted-after-disconnect'
        self.receiver = Receiver(self.ledger, 'scope', {}, uploader=uploader)
        self.receiver_task = asyncio.create_task(self.receiver.run(self.url + '/echo3d'))
        meta = await self.send_model(glb())
        await self.wait_until(started.is_set)
        await self.relay.peers['echo3d'].close()
        self.server.close()
        release.set()
        await self.server.wait_closed()
        await self.receiver_task
        self.assertEqual(self.ledger.get('scope', meta.parent.name)[1:], ('accepted', 'accepted-after-disconnect'))
        self.assertFalse(json.loads(meta.read_text())['delivered'])

    async def test_invalid_chunk_order_rejected(self):
        class Socket:
            async def send(self, value):
                raise AssertionError('Must not ACK invalid frame')
        receiver = Receiver(self.ledger, 'scope', {})
        raw = envelope('file_transfer', fileId='id', fileName='a.glb', fileType='glb', chunkIndex=1, chunkTotal=2, chunkSize=1).encode() + b'a'
        with self.assertRaises(ValueError):
            await receiver.frame(Socket(), raw)


if __name__ == '__main__':
    unittest.main()

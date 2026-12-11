"""Local Tripo Bridge -> echo3D receiver. No credentials are saved or logged."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import os
import re
import sqlite3
import struct
import sys
import tempfile
import threading
import time
from urllib.parse import quote, quote_plus
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed
from echo3d_bridge.server import parse_message, MAX_MESSAGE_BYTES, MAX_FILE_BYTES, CHUNK_BYTES
from echo3d_bridge.settings import APP_DATA

API_URL = 'https://api.echo3D.com/upload'
TOKEN_URL = 'https://api.echo3D.com/oauth/token'
QUERY_URL = 'https://api.echo3D.com/query'
# Only these credentials go into the upload form / collection query. clientId / clientSecret are sent to TOKEN_URL and nowhere else.
FORM_CREDENTIALS = ('key', 'secKey')
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_TOKEN_RESPONSE_BYTES = 64 * 1024
MAX_VERIFY_SAMPLE_BYTES = 16 * 1024
UPLOAD_TIMEOUT = 1800  # 30 minutes for large (up to 256 MiB) cross-border GLB uploads
TOKEN_REFRESH_MARGIN = 60  # seconds before expiry after which a cached access token is not reused

_token_lock = threading.Lock()
_token_cache = {}  # sha256(clientId, clientSecret) -> (access_token, time.monotonic() deadline); memory only


class UploadUncertain(Exception):
    pass


class UploadRejected(Exception):
    """echo3D refused the request on authentication before processing anything, so a retry is safe."""


class CredentialVerificationError(UploadRejected):
    """Pre-connect credential check failed; fields identifies which form inputs were rejected."""

    def __init__(self, message: str, fields: tuple[str, ...] = (), *, ui_message: str = ''):
        super().__init__(message)
        self.fields = tuple(fields)
        self.ui_message = ui_message or message


class Ledger:
    """Persist the intent BEFORE sending. A crash cannot silently trigger a retry."""
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        os.chmod(path, 0o600)
        self.db.execute('CREATE TABLE IF NOT EXISTS receipts (scope TEXT, delivery TEXT, sha TEXT, state TEXT, entry TEXT, PRIMARY KEY(scope,delivery))')
        self.db.commit()

    def get(self, scope, delivery):
        return self.db.execute('SELECT sha,state,entry FROM receipts WHERE scope=? AND delivery=?', (scope, delivery)).fetchone()

    def set(self, scope, delivery, sha, state, entry=''):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO receipts VALUES (?,?,?,?,?)', (scope, delivery, sha, state, entry))

    def delete_uncertain(self, scope, delivery):
        with self.db:
            self.db.execute("DELETE FROM receipts WHERE scope=? AND delivery=? AND state='uncertain'", (scope, delivery))

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None


def validate_glb(path):
    size = path.stat().st_size
    with path.open('rb') as stream:
        head = stream.read(12)
        if len(head) != 12 or struct.unpack('<4sII', head) != (b'glTF', 2, size):
            raise ValueError('Not a GLB v2 file with a matching length header')
        offset, first = 12, True
        while offset < size:
            chunk = stream.read(8)
            if len(chunk) != 8:
                raise ValueError('Truncated GLB chunk')
            length, kind = struct.unpack('<II', chunk)
            if length % 4 or offset + 8 + length > size or (first and kind != 0x4E4F534A):
                raise ValueError('Invalid GLB chunk layout')
            if first:
                obj = json.loads(stream.read(length))
                if not isinstance(obj, dict) or not isinstance(obj.get('asset'), dict) or obj['asset'].get('version') != '2.0':
                    raise ValueError('Missing GLB v2 asset metadata')
            else:
                stream.seek(length, 1)
            offset += 8 + length
            first = False
        if first or offset != size:
            raise ValueError('Missing or incomplete GLB JSON chunk')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(part)
    return digest.hexdigest()


def safe_error_detail(body, credentials):
    """Show bounded server diagnostics, never reflected authentication values."""
    sensitive = re.compile(r'(?:key|token|secret|password|authorization|cookie|email)', re.I)
    def clean(obj):
        if isinstance(obj, dict):
            return {k: '[REDACTED]' if sensitive.search(k) else clean(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [clean(v) for v in obj]
        return obj
    text = body.decode('utf-8', 'replace')
    try:
        text = json.dumps(clean(json.loads(text)), ensure_ascii=True)
    except (ValueError, TypeError):
        # Remove labeled credentials even when the server returns plain text/HTML.
        text = re.sub(r'(?i)((?:[a-z_]*key|token|secret|password|authorization|cookie|email)\s*[=:]\s*)[^\s<>&,;]+', r'\1[REDACTED]', text)
    for value in sorted((str(v) for v in credentials.values() if v), key=len, reverse=True):
        for form in {value, quote(value, safe=''), quote_plus(value), json.dumps(value)[1:-1]}:
            text = text.replace(form, '[REDACTED]')
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    text = re.sub(r'[\x00-\x1f\x7f-\x9f]', ' ', text)
    text = ' '.join(text.split())
    return text[:1200] + (' [truncated]' if len(text) > 1200 else '') if text else '(empty response body)'


def bridge_failure_message(exc, limit=900):
    """Bounded one-line failure reason for the Bridge transfer panel.

    Upload errors already carry redacted echo3D detail from safe_error_detail;
    the receiver terminal keeps the full text.
    """
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', str(exc))
    text = ' '.join(text.split())
    if not text:
        return 'Upload failed without a diagnostic; inspect receiver terminal'
    return text[:limit] + (' [truncated]' if len(text) > limit else '')


def _read_body(response, limit, error, message):
    body = bytearray()
    for part in response.iter_bytes():
        body.extend(part)
        if len(body) > limit:
            raise error(message)
    return bytes(body)


def _token_cache_id(credentials):
    return hashlib.sha256(f"{credentials['clientId']}\0{credentials['clientSecret']}".encode()).hexdigest()


def forget_tokens():
    """Drop every cached access token, e.g. when the receiver disconnects."""
    with _token_lock:
        _token_cache.clear()


def _forget_token(credentials):
    with _token_lock:
        _token_cache.pop(_token_cache_id(credentials), None)


def get_access_token(credentials, transport=None, *, refresh=False):
    """Return (access_token, freshly_fetched) using the OAuth 2.0 client credentials flow.

    Tokens last about an hour and have no refresh token, so one is reused from memory until shortly before it
    expires. Neither the client secret nor a token is ever written to disk.
    """
    client_id, client_secret = credentials.get('clientId'), credentials.get('clientSecret')
    if not client_id or not client_secret:
        raise UploadRejected('echo3D now requires an OAuth API client: enter its Client ID and Client secret '
                             '(echo3D console, Collections & Sharing > Security > API clients)')
    cache_id = _token_cache_id(credentials)
    with _token_lock:
        cached = _token_cache.get(cache_id)
        if cached and not refresh and time.monotonic() < cached[1]:
            return cached[0], False
        _token_cache.pop(cache_id, None)
    try:
        with httpx.Client(timeout=httpx.Timeout(30, connect=15), follow_redirects=False,
                          trust_env=False, transport=transport) as client:
            with client.stream('POST', TOKEN_URL, data={'grant_type': 'client_credentials'},
                               auth=(client_id, client_secret)) as response:
                body = _read_body(response, MAX_TOKEN_RESPONSE_BYTES, UploadRejected,
                                  'echo3D token response exceeded safety limit')
                status = response.status_code
    except httpx.HTTPError:
        raise UploadRejected('Could not reach echo3D to get an access token; check the network') from None
    if status != 200:
        hint = '; check the Client ID and Client secret' if status in (400, 401) else ''
        raise UploadRejected(f'echo3D refused the API client (HTTP {status}; echo3D: {safe_error_detail(body, credentials)}){hint}')
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeError):
        obj = None
    token = obj.get('access_token') if isinstance(obj, dict) else None
    token_type = obj.get('token_type', 'Bearer') if isinstance(obj, dict) else None
    # Bearer token characters only: nothing that could break out of the Authorization header.
    if (not isinstance(token, str) or len(token) > 4096 or not re.fullmatch(r'[A-Za-z0-9\-._~+/]+=*', token)
            or not isinstance(token_type, str) or token_type.lower() != 'bearer'):
        raise UploadRejected('echo3D did not return a usable access token')
    expires_in = obj.get('expires_in')
    lifetime = expires_in - TOKEN_REFRESH_MARGIN if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) else 0
    if lifetime > 0:
        with _token_lock:
            _token_cache[cache_id] = (token, time.monotonic() + lifetime)
    return token, True


def _read_sample(response, limit):
    sample = bytearray()
    truncated = False
    for part in response.iter_bytes():
        remaining = limit - len(sample)
        if len(part) > remaining:
            sample.extend(part[:remaining])
            truncated = True
            break
        sample.extend(part)
    return bytes(sample), truncated


def _collection_exists_unauthenticated(key, transport=None):
    """Return False only when echo3D explicitly reports HTTP 404 for the collection key."""
    if not key:
        return False
    try:
        with httpx.Client(timeout=httpx.Timeout(10, connect=8), follow_redirects=False,
                          trust_env=False, transport=transport) as client:
            with client.stream('GET', QUERY_URL, params={'key': key}) as response:
                _read_sample(response, 512)
                return response.status_code != 404
    except httpx.HTTPError:
        return True


def verify_credentials(credentials, transport=None):
    """Verify API client ID/secret AND target Collection key (plus optional Security key) against echo3D before connecting."""
    missing = tuple(name for name in ('key', 'clientId', 'clientSecret') if not (credentials or {}).get(name))
    if missing:
        raise CredentialVerificationError(
            'Collection key, API client ID and API client secret are required',
            missing,
            ui_message='请填写标红的必填项',
        )
    try:
        token, _fresh = get_access_token(credentials, transport, refresh=True)
    except UploadRejected as exc:
        text = str(exc)
        if 'Could not reach echo3D' in text:
            raise CredentialVerificationError(
                text, (), ui_message='无法连接 echo3D 验证密钥，请检查网络后重试'
            ) from None
        bad_fields = ['clientId', 'clientSecret']
        if not _collection_exists_unauthenticated(credentials['key'], transport):
            bad_fields.insert(0, 'key')
            ui_msg = '填写错误：Collection key、API client ID 或 API client secret 无效'
        else:
            ui_msg = '填写错误：API client ID 或 API client secret 无效'
        raise CredentialVerificationError(text, tuple(bad_fields), ui_message=ui_msg) from None

    params = {name: credentials[name] for name in FORM_CREDENTIALS if credentials.get(name)}
    try:
        with httpx.Client(timeout=httpx.Timeout(20, connect=15), follow_redirects=False,
                          trust_env=False, transport=transport) as client:
            with client.stream('GET', QUERY_URL, params=params,
                               headers={'Authorization': f'Bearer {token}'}) as response:
                status = response.status_code
                sample, truncated = _read_sample(response, MAX_VERIFY_SAMPLE_BYTES)
    except httpx.HTTPError:
        raise CredentialVerificationError(
            'Could not reach echo3D to verify the collection; check the network',
            (),
            ui_message='无法连接 echo3D 验证 Collection key，请检查网络后重试',
        ) from None

    shown = dict(credentials, accessToken=token)
    if status == 200:
        stripped = sample.lstrip()
        if truncated:
            if stripped.startswith(b'{') and (b'"apiKey"' in sample or b'"db"' in sample):
                return True
        else:
            try:
                obj = json.loads(sample)
            except (ValueError, UnicodeError):
                obj = None
            if isinstance(obj, dict) and not obj.get('error') and ('apiKey' in obj or 'db' in obj):
                return True
        raise CredentialVerificationError(
            f'Unexpected collection response from echo3D: {safe_error_detail(sample, shown)}',
            ('key',),
            ui_message='填写错误：Collection key 验证未通过',
        )

    detail = safe_error_detail(sample, shown)
    if status == 404:
        raise CredentialVerificationError(
            f'Collection not found (HTTP 404; echo3D: {detail})',
            ('key',),
            ui_message='填写错误：Collection key 无效（未找到该 Collection）',
        )
    if status in (400, 401, 403):
        lower = sample.decode('utf-8', 'replace').lower()
        if 'seckey' in lower or 'security key' in lower or 'secret key' in lower:
            fields = ('secKey',)
            ui_msg = '填写错误：Security key 无效，或该 Collection 开启了 Security key'
        elif credentials.get('secKey'):
            fields = ('key', 'secKey')
            ui_msg = '填写错误：Collection key 或 Security key 无效'
        else:
            fields = ('key',)
            ui_msg = '填写错误：Collection key 无效，或当前 API client 无权访问该 Collection'
        raise CredentialVerificationError(
            f'echo3D rejected collection access (HTTP {status}; echo3D: {detail})',
            fields,
            ui_message=ui_msg,
        )
    raise CredentialVerificationError(
        f'echo3D collection check failed (HTTP {status}; echo3D: {detail})',
        (),
        ui_message=f'echo3D 服务响应异常（HTTP {status}），请稍后重试',
    )


def _is_token_rejection(status, challenge, body):
    """401 from a bearer-protected endpoint: the token was missing, invalid or expired. Nothing was processed."""
    if status != 401:
        return False
    if 'bearer' in challenge.lower():
        return True
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeError):
        return False
    return isinstance(obj, dict) and obj.get('error') == 'invalid_token'


def _post_upload(path, safe_name, fields, token, transport):
    with httpx.Client(timeout=httpx.Timeout(UPLOAD_TIMEOUT, connect=30), follow_redirects=False,
                      trust_env=False, transport=transport) as client, path.open('rb') as model:
        with client.stream('POST', API_URL, data=fields, headers={'Authorization': f'Bearer {token}'},
                           files={'file': (safe_name, model, 'model/gltf-binary')}) as response:
            body = _read_body(response, MAX_RESPONSE_BYTES, UploadUncertain, 'Response exceeded safety limit')
            return response.status_code, response.headers.get('www-authenticate', ''), body


def upload(path, name, credentials, transport=None):
    """Fixed HTTPS destinations, no redirects, bounded responses, OAuth bearer authentication.

    The upload POST is repeated at most once, and only when echo3D rejected a cached access token before
    processing the request (documented 401 invalid_token); a freshly issued token is never retried.
    """
    fields = {name_: credentials[name_] for name_ in FORM_CREDENTIALS if credentials.get(name_)}
    fields.update(target_type='2', noProcessingWait='true', allowDuplicate='false')
    safe_name = re.sub(r'[^\w. -]', '_', name).lstrip(' .')[:160] or 'model.glb'
    if not safe_name.lower().endswith('.glb'):
        safe_name += '.glb'
    token, fresh = get_access_token(credentials, transport)
    try:
        while True:
            status, challenge, body = _post_upload(path, safe_name, fields, token, transport)
            if not _is_token_rejection(status, challenge, body):
                break
            _forget_token(credentials)
            if fresh:
                raise UploadRejected(f'echo3D rejected the access token (HTTP {status}; echo3D: '
                                     f'{safe_error_detail(body, dict(credentials, accessToken=token))}); '
                                     'check the API client Client ID and Client secret')
            token, fresh = get_access_token(credentials, transport, refresh=True)
    except httpx.HTTPError:
        # Do not trust environment proxies with authentication keys; the request may have been accepted.
        raise UploadUncertain('Network failure; the server may have accepted the upload. Inspect the collection before retrying') from None
    shown = dict(credentials, accessToken=token)
    # Show actual server diagnostics with reflected credentials redacted.
    if status != 200:
        raise UploadUncertain(f'HTTP {status}; echo3D: {safe_error_detail(body, shown)}; inspect the collection before retrying')
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeError):
        raise UploadUncertain(f'No structured asset receipt; echo3D: {safe_error_detail(body, shown)}; inspect the collection before retrying') from None
    if (not isinstance(obj, dict) or obj.get('error') or
            not isinstance(obj.get('id'), str) or
            not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', obj['id'])):
        raise UploadUncertain(f'Response did not include an asset id; echo3D: {safe_error_detail(body, shown)}; inspect the collection before retrying')
    # This proves acceptance, not completed processing, per noProcessingWait.
    return obj['id']


def collection_scope(key):
    return hashlib.sha256(key.encode()).hexdigest()[:24]


class Receiver:
    def __init__(self, ledger, scope, credentials=None, dry_run=False, uploader=upload, *,
                 log=None, pairing_token: str | None = None):
        self.ledger, self.scope, self.credentials = ledger, scope, credentials
        self.dry_run, self.uploader = dry_run, uploader
        self.log = log
        self.pairing_token = pairing_token
        self.current = None
        self.task = None

    def _say(self, text):
        if self.log:
            self.log(text)
        else:
            print(text, flush=True)

    async def send(self, ws, kind, **payload):
        await ws.send(json.dumps({'type': kind, 'payload': payload}))

    def cleanup(self):
        if self.current:
            self.current['stream'].close()
            self.current['path'].unlink(missing_ok=True)
            self.current = None

    async def finish(self, ws, transfer):
        delivery = transfer['id']
        try:
            sha = await asyncio.to_thread(validate_glb, transfer['path'])
            previous = self.ledger.get(self.scope, delivery)
            if previous and previous[0] != sha:
                raise UploadUncertain('Delivery id reused with different bytes; blocked')
            if self.dry_run:
                self._say(f'DRY RUN validated {transfer["size"]} bytes; SHA-256 {sha}. No cloud request. Bridge queue retained.')
                await self.send(ws, 'import_complete', fileId=delivery, success=False, message='Dry run only; not uploaded')
                return
            if previous and previous[1] == 'accepted':
                entry = previous[2]
                self._say(f'Already accepted; skipping duplicate delivery. Entry {entry}')
            elif previous:
                raise UploadUncertain(f'Delivery {delivery} has an unresolved prior attempt. Use receipts and resolve commands')
            else:
                self.ledger.set(self.scope, delivery, sha, 'uncertain')
                entry = await asyncio.to_thread(self.uploader, transfer['path'], transfer['name'], self.credentials)
                self.ledger.set(self.scope, delivery, sha, 'accepted', entry)
                self._say(f'ACCEPTED by echo3D. Entry {entry}. Processing may still be pending.')
            await self.send(ws, 'import_complete', fileId=delivery, success=True,
                            entryId=entry, message='echo3D accepted the asset; processing may still be pending')
        except ConnectionClosed:
            self._say('Bridge disconnected. Any accepted receipt is retained; reconnect to acknowledge without re-uploading.')
        except (ValueError, OSError, UploadUncertain, UploadRejected) as exc:
            if isinstance(exc, UploadRejected):
                # Refused on authentication before echo3D processed anything: allow a clean retry.
                self.ledger.delete_uncertain(self.scope, delivery)
            self._say(f'NOT CONFIRMED: {exc}')
            try:
                await self.send(ws, 'import_complete', fileId=delivery, success=False, message=bridge_failure_message(exc))
            except ConnectionClosed:
                pass
        finally:
            transfer['path'].unlink(missing_ok=True)
            if self.current is transfer:
                self.current = None

    async def frame(self, ws, raw):
        msg, body = parse_message(raw)
        p = msg.get('payload', {})
        if msg.get('type') != 'file_transfer':
            if msg.get('type') == 'transfer_cancelled':
                self._say('Bridge rejected or cancelled this delivery. Any in-flight request is NOT retried automatically.')
                # Do not cancel an in-flight HTTP thread or discard its receipt.
                if not self.task or self.task.done():
                    self.cleanup()
            elif msg.get('type') == 'error':
                raise ValueError('Bridge returned a protocol error')
            return
        if not isinstance(raw, bytes):
            raise ValueError('Expected binary frame')
        index, total, size = p.get('chunkIndex'), p.get('chunkTotal'), p.get('chunkSize')
        if any(type(x) is not int for x in (index, total, size)) or not 0 <= index < total <= 1024:
            raise ValueError('Invalid chunk sequence')
        if size != len(body) or not 0 < size <= CHUNK_BYTES or p.get('fileType') != 'glb':
            raise ValueError('Invalid chunk body')
        if not isinstance(p.get('fileId'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', p['fileId']):
            raise ValueError('Invalid delivery id')
        if not isinstance(p.get('fileName'), str) or not 1 <= len(p['fileName']) <= 512:
            raise ValueError('Invalid model name')
        if self.current is None:
            if index != 0:
                raise ValueError('First chunk must be zero')
            stream = tempfile.NamedTemporaryFile(prefix='echo3d-upload-', suffix='.glb', delete=False)
            self.current = dict(id=p['fileId'], name=p['fileName'], total=total,
                                index=0, size=0, stream=stream, path=Path(stream.name))
        t = self.current
        if (t['id'], t['name'], t['total'], t['index']) != (p['fileId'], p['fileName'], total, index):
            raise ValueError('Unexpected or interleaved transfer')
        if t['size'] + size > MAX_FILE_BYTES:
            raise ValueError('Model exceeds bridge limit of 256 MiB')
        t['stream'].write(body)
        t['size'] += size
        t['index'] += 1
        if t['index'] == total:
            t['stream'].flush()
            os.fsync(t['stream'].fileno())
            t['stream'].close()
        await self.send(ws, 'file_transfer_ack', fileId=t['id'], fileIndex=index, success=True)
        if t['index'] == total:
            self.task = asyncio.create_task(self.finish(ws, t))

    async def run(self, url='ws://127.0.0.1:60710/echo3d'):
        try:
            async with connect(url, max_size=MAX_MESSAGE_BYTES, compression=None, proxy=None) as ws:
                handshake_payload = {'protocolVersion': '1.1.0', 'clientName': 'echo3D cloud receiver'}
                if self.pairing_token is not None:
                    handshake_payload['pairingToken'] = self.pairing_token
                await self.send(ws, 'handshake', **handshake_payload)
                msg, body = parse_message(await asyncio.wait_for(ws.recv(), 10))
                if body or msg.get('type') != 'handshake_ack' or msg.get('payload', {}).get('success') is not True:
                    raise ValueError('Bridge handshake rejected; close the demo receiver first')
                self._say('Connected. Waiting for queued or new Tripo models. Ctrl+C stops.')
                async for raw in ws:
                    await self.frame(ws, raw)
        finally:
            # If the socket drops, finish recording any upload result before exiting.
            if self.task and not self.task.done():
                await asyncio.shield(self.task)
            elif self.task:
                await self.task
            self.cleanup()
            forget_tokens()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Validate transfers without contacting echo3D or consuming the bridge queue')
    parser.add_argument('--ledger', type=Path, default=APP_DATA / 'cloud-receipts.sqlite3')
    sub = parser.add_subparsers(dest='command')
    sub.add_parser('receipts', help='Show local receipts (no credentials)')
    resolve = sub.add_parser('resolve', help='Resolve an uncertain attempt AFTER checking the collection')
    resolve.add_argument('scope')
    resolve.add_argument('delivery')
    group = resolve.add_mutually_exclusive_group(required=True)
    group.add_argument('--accepted-entry', help='Existing asset id found in the collection')
    group.add_argument('--allow-retry', action='store_true', help='Only if you verified the asset was NOT created')
    args = parser.parse_args()
    ledger = Ledger(args.ledger)
    try:
        if args.command == 'receipts':
            for row in ledger.db.execute('SELECT scope,delivery,state,entry FROM receipts'):
                print(' | '.join(row))
            return
        if args.command == 'resolve':
            old = ledger.get(args.scope, args.delivery)
            if not old or old[1] != 'uncertain':
                parser.error('No uncertain receipt at that scope/delivery')
            if args.allow_retry:
                with ledger.db:
                    ledger.db.execute('DELETE FROM receipts WHERE scope=? AND delivery=?', (args.scope, args.delivery))
            else:
                ledger.set(args.scope, args.delivery, old[0], 'accepted', args.accepted_entry)
            print('Receipt updated. Restart the receiver to redeliver pending models.')
            return
        credentials = None
        scope = 'dry-run'
        if not args.dry_run:
            if not sys.stdin.isatty():
                parser.error('Live mode requires an interactive terminal for hidden credential prompts')
            print('Use a TEST collection. Every queued and new bridge model will upload until you stop.\nUploads use your collection storage/processing allowance. No credentials are saved.')
            key = getpass.getpass('Target collection key (hidden): ').strip()
            client_id = getpass.getpass('echo3D API client ID (hidden): ').strip()
            client_secret = getpass.getpass('echo3D API client secret (hidden): ').strip()
            sec_key = getpass.getpass('Collection Security Key, if enabled (hidden; otherwise Enter): ').strip()
            if not key or not client_id or not client_secret:
                parser.error('Collection key, API client ID and API client secret are required')
            if input('Type UPLOAD to authorize this local session: ').strip() != 'UPLOAD':
                return
            credentials = dict(key=key, clientId=client_id, clientSecret=client_secret)
            if sec_key:
                credentials['secKey'] = sec_key
            scope = collection_scope(key)
            print(f'Target collection fingerprint: {scope}')
            verify_credentials(credentials)
        asyncio.run(Receiver(ledger, scope, credentials, args.dry_run).run())
    finally:
        ledger.close()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nStopped. Check receipts/collection before retrying any interrupted upload.')
    except (OSError, ValueError, ConnectionClosed):
        print('Receiver stopped. Confirm Bridge is running, demo receiver is closed, and inspect receipts before retrying.')
        raise SystemExit(1) from None

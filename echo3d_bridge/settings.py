"""Per-user desktop settings, independent of the selected model directory."""
import ctypes
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path


def _app_data() -> Path:
    if sys.platform == 'darwin':
        base = Path.home() / 'Library' / 'Application Support'
    else:
        base = Path(os.environ.get('LOCALAPPDATA', str(Path.home())))
    return base / 'Tripo' / 'Echo3DBridge'


APP_DATA = _app_data()
DEFAULT_INBOX = APP_DATA / 'received'
SETTINGS_FILE = APP_DATA / 'settings.json'
CREDENTIALS_FILE = APP_DATA / 'credentials.dat'
CREDENTIAL_FIELDS = ('key', 'clientId', 'clientSecret', 'secKey')
_DPAPI_MAGIC = b'DPAPI1\0'


def load_inbox(settings_file: Path = SETTINGS_FILE) -> Path:
    if not settings_file.exists():
        return DEFAULT_INBOX.resolve()
    data = json.loads(settings_file.read_text(encoding='utf-8'))
    value = data.get('cacheDirectory')
    if not isinstance(value, str) or not value.strip() or not Path(value).is_absolute():
        raise ValueError('Invalid cache folder setting. Select a folder again.')
    return Path(value).resolve()


def validate_inbox(path: Path) -> Path:
    path = Path(path).expanduser()
    if not path.is_absolute():
        raise ValueError('Select an absolute path.')
    path = path.resolve()
    path.mkdir(parents=True, exist_ok=True)
    # Test actual create/write access, including network drives and ACLs.
    with tempfile.TemporaryFile(dir=path) as stream:
        stream.write(b'echo3d-cache-check')
        stream.flush()
        os.fsync(stream.fileno())
    return path


def clear_cached_transfers(root: Path, protected=()):
    """Delete transfer folders inside the cache directory.

    The directory itself, loose files, symlinks, and any folder that contains
    a transfer still in progress are kept.
    """
    try:
        root = Path(root).resolve()
    except OSError:
        return 0
    keep = set()
    for item in protected:
        try:
            path = Path(item).resolve()
        except OSError:
            continue
        current = path if path.is_dir() else path.parent
        while current != root and root in current.parents:
            if current.parent == root:
                keep.add(current)
                break
            current = current.parent
    if not root.is_dir():
        return 0
    removed = 0
    for entry in list(root.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            continue
        if resolved == root or root not in resolved.parents or resolved in keep:
            continue
        try:
            shutil.rmtree(entry)
            removed += 1
        except OSError:
            continue
    return removed


def save_inbox(path: Path, settings_file: Path = SETTINGS_FILE):
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                         dir=settings_file.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({'cacheDirectory': str(path)}, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(settings_file)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _dpapi_protect(raw: bytes) -> bytes:
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DataBlob), wintypes.LPCWSTR, ctypes.POINTER(DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    kernel32.SetLastError.argtypes = [wintypes.DWORD]
    kernel32.SetLastError.restype = None

    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = DataBlob(len(raw), buf)
    out_blob = DataBlob()
    try:
        if not crypt32.CryptProtectData(ctypes.byref(in_blob), 'TripoEcho3DBridge', None, None, None, 0x01, ctypes.byref(out_blob)):
            raise OSError('Windows DPAPI failed to protect credentials.')
        return _DPAPI_MAGIC + ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)
        # Clear any internal DPAPI Win32 thread error so Tcl/Tk file init is unaffected.
        kernel32.SetLastError(0)


def _dpapi_unprotect(payload: bytes) -> bytes:
    from ctypes import wintypes

    if not payload.startswith(_DPAPI_MAGIC):
        raise ValueError('Unrecognized credential format.')
    encrypted = payload[len(_DPAPI_MAGIC):]

    class DataBlob(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DataBlob), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    kernel32.SetLastError.argtypes = [wintypes.DWORD]
    kernel32.SetLastError.restype = None

    buf = ctypes.create_string_buffer(encrypted, len(encrypted))
    in_blob = DataBlob(len(encrypted), buf)
    out_blob = DataBlob()
    try:
        if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)):
            raise OSError('Windows DPAPI failed to unprotect credentials.')
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)
        kernel32.SetLastError(0)


def save_credentials(credentials: dict, credentials_file: Path = CREDENTIALS_FILE):
    """Persist verified echo3D credentials for the current OS user."""
    cleaned = {
        name: str(credentials.get(name) or '').strip()
        for name in CREDENTIAL_FIELDS
        if str(credentials.get(name) or '').strip()
    }
    raw = json.dumps(cleaned, ensure_ascii=False).encode('utf-8')
    blob = _dpapi_protect(raw) if sys.platform == 'win32' else raw
    credentials_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', dir=credentials_file.parent, delete=False) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(credentials_file)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_credentials(credentials_file: Path = CREDENTIALS_FILE) -> dict[str, str]:
    """Load remembered echo3D credentials for the current OS user, or {} if none saved."""
    if not credentials_file.is_file():
        return {}
    payload = credentials_file.read_bytes()
    raw = _dpapi_unprotect(payload) if sys.platform == 'win32' else payload
    data = json.loads(raw.decode('utf-8'))
    if not isinstance(data, dict):
        return {}
    return {
        name: value.strip()
        for name in CREDENTIAL_FIELDS
        for value in (data.get(name),)
        if isinstance(value, str) and value.strip()
    }

# Tripo Echo3D Bridge

Local desktop demo that hands a GLB from Tripo Studio to an echo3D receiver on the same machine. It does not sign in to Tripo, download assets, or upload anything to the echo3D cloud.

![Tripo echo3D Bridge window](capture.png)

The Bridge listens on `127.0.0.1:60710` only. A remote server cannot open that socket. Whatever receives the model has to run on the user's computer, then call echo3D from there.

## Choose an integration

This repository is a demonstration you can build on. It is not a finished echo3D integration. Decide which side owns the handoff:

- **Frontend.** A page in the user's browser connects to `ws://127.0.0.1:60710/echo3d`, reassembles the GLB, and calls your existing upload or import API. `web/echo3d-demo.html` and `web/echo3d-bridge-client.js` are a reference for that path. The demo page only displays the file, its SHA-256, and a download button.
- **Backend.** A process on the same computer connects to the same WebSocket, reassembles the GLB, and forwards it to your echo3D services. There is no backend SDK in this repository. Implement the handshake and chunk protocol yourself, or start from the browser client and move that logic server-side.

Tripo Studio connects to `ws://127.0.0.1:60710/`. Both sides use `handshake`, `file_transfer`, and a per-chunk `file_transfer_ack`.

The Bridge saves each model locally before echo3D is connected, then replies to Tripo with `import_complete` / `file_loaded` and `completionStage: local_saved`. That result means the file is on disk. It does not mean echo3D accepted it. When an echo3D client connects, pending models are delivered in order. The queue survives a Bridge restart. A dropped connection can deliver the same model again. Deduplicate with the stable `deliveryId`, which is the `fileId` on the delivery frame.

## Run

```powershell
python -m pip install -r requirements.txt
python desktop_main.py
```

Or start `dist/Tripo-Echo3D-Bridge.exe`. The target machine does not need Python.

### Cache folder

Received models go to `%LOCALAPPDATA%/Tripo/Echo3DBridge/received/` on Windows, and to `~/Library/Application Support/Tripo/Echo3DBridge/received/` on macOS. Each model has its own directory, so identical file names do not overwrite each other. The chosen root is stored in `settings.json` in that same Tripo folder.

In the window, expand **Local storage**, then use **Change…** to pick a writable folder. The change applies immediately and is kept across restarts. **Open folder** opens the current directory. The folder cannot be changed while a model is being saved or delivered. Files already on disk stay where they are.

### Desktop window

**Tripo Studio** opens the local sender at http://127.0.0.1:60710/bridge-client.html. **echo3D** asks for the collection key, an echo3D API client ID and secret, and an optional Security Key, then uploads queued models to echo3D. Those values stay in memory for the session and are not saved. echo3D authenticates every API request with an OAuth 2.0 access token, so create the API client first in the echo3D console under **Collections & Sharing > Security > API clients**. The secret is shown only once. The client acts as the user who created it, so create it from an account that can write to the target collection. The Bridge exchanges the client for a short-lived access token (about an hour) with the client-credentials flow, keeps the token in memory only, and requests a new one when it expires. The page at http://127.0.0.1:60710/demo only lists a received file and does not upload. Close it before connecting from the window; only one echo3D receiver can be connected.

The transfer title is the model name. It stays empty when nothing is transferring. **Saved to your computer** means the local copy is complete. **Delivered to echo3D** appears only after the receiver confirms. Logs stay visible and scroll inside the log panel. **Clear** empties them.

If port 60710 is taken, the status turns red (`Port in use` / `Waiting for port`) and the Bridge retries every 3 seconds. No dialog blocks the window. When the port is free, the status returns to green `Running` without a restart. Connected still reflects the live clients. Closing the window stops the retry immediately. If Windows refuses the bind (error 10013), the window reports access denied instead of a port conflict; fix the cause and start the Bridge again.

An unfinished transfer is left as a `.part` file and is cleaned up on disconnect. It is not reported as success.

## Try the demo

1. Start the Bridge.
2. Click **Tripo Studio** to open `bridge-client.html`, connect, and send a GLB. The page defaults to port 60710. The desktop window should show the file name, then **Saved to your computer**. **Open folder** shows the saved file.
3. Open http://127.0.0.1:60710/demo and click **Connect**. This preview does not upload to echo3D. To upload, click **echo3D** in the Bridge window and enter the collection credentials instead.
4. The demo lists the model with its SHA-256 and a download button. Models sent later are delivered the same way.

## Reference browser client

`onTransfer` is where a frontend integration calls your own upload or import flow. Return `{ success, message }` only after that work finishes. The helper assembles chunks and sends acknowledgements. It does not contain echo3D credentials or an upload API.

```js
import { Echo3DBridgeClient } from './web/echo3d-bridge-client.js'
const bridge = new Echo3DBridgeClient({
  role: 'echo3d',
  async onTransfer(glb, metadata) {
    await uploadToEcho3D(glb, metadata.fileName)
    return { success: true, message: 'echo3D import complete' }
  }
})
await bridge.connect()
```

Closing the desktop window releases port 60710.

## Package

Windows, from this folder:

```powershell
./build.ps1
```

The executable is `dist/Tripo-Echo3D-Bridge.exe`. **Publish Release** applies a timestamped Authenticode signature and verifies the publisher before creating the release ZIP.

The app checks the release CDN's `manifest.json` once a day and verifies its Ed25519 signature with the public key embedded at build time. The footer button checks again on click. On packaged Windows builds, a verified newer release for the same channel can be installed with a second click. The app checks the ZIP against the signed manifest's SHA-256 before replacing the executable after the window closes. A missing key, manifest or valid signature blocks installation. The Windows ZIP contains `Tripo-Echo3D-Bridge.exe` and `version.txt` (`__version__ = "x.y.z"`). `TRIPO_UPDATE_CHECK=0` turns checks off.

macOS, on a Mac:

```bash
bash ./build.sh
```

On Apple silicon, the script builds a `.app`, portable ZIP and drag-to-Applications DMG in `dist/`. A local build uses ad-hoc signing by default. To create signed and notarized local packages, set `TRIPO_MAC_SIGNING_IDENTITY` to the exact `Developer ID Application: … (TEAMID)` name in your keychain and `TRIPO_MAC_NOTARY_PROFILE` to a profile created with `xcrun notarytool store-credentials`. **Publish Release** builds on macOS 15 and requires Developer ID signing and Apple notarization.

### Release signing setup

Configure the following in GitHub Actions before publishing:

| Purpose | Repository variables | Repository secrets |
| --- | --- | --- |
| Update manifest | `WIN_UPDATE_PUBLIC_KEY` | `WIN_UPDATE_PRIVATE_KEY` |
| Windows Authenticode | `AZURE_SIGNING_CLIENT_ID`, `AZURE_SIGNING_TENANT_ID`, `AZURE_SIGNING_SUBSCRIPTION_ID`, `AZURE_SIGNING_ENDPOINT`, `AZURE_SIGNING_ACCOUNT`, `AZURE_SIGNING_PROFILE`, `TRIPO_WINDOWS_SIGNER_SUBJECT` | |
| macOS signing and notarization | | `APPLE_CERTIFICATE_P12`, `APPLE_CERTIFICATE_PASSWORD`, `APPLE_ID`, `APPLE_APP_PASSWORD`, `APPLE_TEAM_ID` |

- Generate the update key pair once in a trusted environment with `Ed25519PrivateKey.generate()` from `cryptography`. Store `key.private_bytes_raw().hex()` as the Actions secret and `key.public_key().public_bytes_raw().hex()` as the Actions variable. Installed clients pin that public key.
- For Windows, configure the Azure Artifact Signing public-trust profile with Tripo's verified signing identity. Grant the federated GitHub identity the **Artifact Signing Certificate Profile Signer** role on the profile. Set `TRIPO_WINDOWS_SIGNER_SUBJECT` to the exact certificate subject reported by `(Get-AuthenticodeSignature -LiteralPath <signed-exe>).SignerCertificate.Subject`. [Microsoft setup guide](https://learn.microsoft.com/en-us/azure/artifact-signing/how-to-signing-integrations)
- For macOS, use the same five Actions Secrets as ZBrush Bridge. Set `APPLE_CERTIFICATE_P12` to the base64-encoded Developer ID Application `.p12` export and `APPLE_CERTIFICATE_PASSWORD` to its export password. Set `APPLE_ID`, `APPLE_APP_PASSWORD` (an app-specific password) and `APPLE_TEAM_ID` for notarization. CI uses the Developer ID Application identity for that team from the imported certificate and checks the notarized DMG with Gatekeeper. [Apple signing and notarization guide](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution/)

Run **Publish Release** to create the signed release and **Upload Release** to distribute it to the CDN. The upload verifies the release manifest against the Windows ZIP and uploads the same signed manifest. Existing releases without a signed manifest cannot be restored with that workflow. For the first migration, users can install the new signed Windows build directly from GitHub Releases to get manifest verification on future updates. The new client still requires a version greater than its own for automatic installation.

Development check: `python -m unittest discover -s tests -v`. The listener binds both IPv4 and IPv6 loopback. `web/bridge-client.html` is an optional protocol tool on port 60710, not the Bridge window.

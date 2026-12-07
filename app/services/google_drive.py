"""Google Drive intake primitives. Video bytes are never persisted by this service."""
from __future__ import annotations
import base64, hashlib, hmac, json, time
from pathlib import Path
from urllib.parse import urlencode
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from app.config import settings

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

def client_config():
    raw = settings.google_drive_oauth_client_json.strip()
    if raw:
        return json.loads(raw)
    path = Path(settings.google_drive_oauth_client_file)
    if path.is_file():
        return json.loads(path.read_text())
    raise RuntimeError("Google Drive OAuth client is not configured in Railway")

def signed_state():
    secret = settings.oauth_state_secret or settings.ais_owner_token
    if not secret:
        raise RuntimeError("OAUTH_STATE_SECRET or AIS_OWNER_TOKEN must be configured")
    stamp = str(int(time.time()))
    nonce = hashlib.sha256(f"{time.time_ns()}".encode()).hexdigest()[:24]
    payload = f"{stamp}.{nonce}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"

def verify_state(state: str):
    secret = settings.oauth_state_secret or settings.ais_owner_token
    try:
        stamp, nonce, signature = state.split(".", 2)
        payload = f"{stamp}.{nonce}"
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        return abs(int(time.time()) - int(stamp)) <= 600 and hmac.compare_digest(signature, expected)
    except Exception:
        return False

def pkce_verifier(state: str) -> str:
    """Derive the same per-auth-flow PKCE verifier in connect and callback."""
    secret = settings.oauth_state_secret or settings.ais_owner_token
    if not secret:
        raise RuntimeError("OAUTH_STATE_SECRET or AIS_OWNER_TOKEN must be configured")
    digest = hmac.new(secret.encode(), f"ais-auto-pkce:{state}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

def make_flow(redirect_uri: str, state: str | None = None, code_verifier: str | None = None):
    kwargs = {"client_config": client_config(), "scopes": SCOPES, "redirect_uri": redirect_uri}
    if state:
        kwargs["state"] = state
    if code_verifier:
        kwargs["code_verifier"] = code_verifier
    return Flow.from_client_config(**kwargs)

def save_credentials(credentials: Credentials):
    path = Path(settings.google_drive_token_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(credentials.to_json())
    try:
        path.chmod(0o600)
    except OSError:
        pass

def get_credentials():
    path = Path(settings.google_drive_token_file)
    if not path.is_file():
        return None
    try:
        credentials = Credentials.from_authorized_user_file(str(path), SCOPES)
        if credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
            save_credentials(credentials)
        return credentials if credentials.valid else None
    except Exception:
        return None

def drive_service():
    credentials = get_credentials()
    if not credentials:
        raise RuntimeError("Google Drive is not connected")
    return build("drive", "v3", credentials=credentials, cache_discovery=False)

def list_folders():
    service = drive_service()
    result, token = [], None
    while True:
        response = service.files().list(
            q="mimeType='application/vnd.google-apps.folder' and trashed=false",
            pageSize=100, pageToken=token,
            fields="nextPageToken,files(id,name,mimeType,modifiedTime)",
            orderBy="name"
        ).execute()
        result.extend(response.get("files", []))
        token = response.get("nextPageToken")
        if not token or len(result) >= 500:
            break
    return result[:500]

def validate_folder(folder_id: str):
    folder = drive_service().files().get(fileId=folder_id, fields="id,name,mimeType,trashed").execute()
    if folder.get("mimeType") != "application/vnd.google-apps.folder" or folder.get("trashed"):
        raise ValueError("Selected Drive item is not an available folder")
    return folder

def list_video_files(folder_id: str):
    service = drive_service()
    result, token = [], None
    while True:
        response = service.files().list(
            q=f"'{folder_id}' in parents and trashed=false and mimeType contains 'video/'",
            pageSize=100, pageToken=token,
            fields="nextPageToken,files(id,name,mimeType,size,modifiedTime,webViewLink)",
            orderBy="name"
        ).execute()
        result.extend(response.get("files", []))
        token = response.get("nextPageToken")
        if not token or len(result) >= 2000:
            break
    return result[:2000]

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
 app_name:str='AIS AUTO'; app_env:str='production'; database_url:str='sqlite:////data/ais_auto.db'; storage_dir:str='/data/media'
 publish_mode:str='dry_run'; auto_publish_enabled:bool=False; youtube_privacy_status:str='private'; scheduler_timezone:str='Asia/Kolkata'
 token_encryption_key:str=''; oauth_state_secret:str=''; youtube_oauth_client_json:str=''; youtube_oauth_client_file:str='/data/secrets/youtube_oauth_client.json'; youtube_oauth_token_file:str='/data/secrets/youtube_token.enc'; ais_owner_token:str=''; google_drive_oauth_client_json:str=''; google_drive_oauth_client_file:str='/data/secrets/google_drive_oauth_client.json'; google_drive_token_file:str='/data/secrets/google_drive_token.json'; gemini_api_key:str=''; gemini_model:str='gemini-flash-latest'; thumbnail_model:str='gemini-3.1-flash-image'; thumbnail_image_size:str='2K'; drive_handoff_url:str=''; drive_handoff_token:str=''
 model_config=SettingsConfigDict(env_file='.env',extra='ignore')
settings=Settings()
Path(settings.storage_dir).mkdir(parents=True,exist_ok=True)
Path(settings.youtube_oauth_token_file).parent.mkdir(parents=True,exist_ok=True)

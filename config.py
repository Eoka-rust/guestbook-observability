from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"
    service_name: str = "guestbook"
    greeting: str = "Добро пожаловать в гостевую книгу!"
    database_url: str
    log_level: str = "INFO"
    db_connect_timeout_seconds: float = 3.0
    ready_db_timeout_seconds: float = 2.0


settings = Settings()

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "AI FrontDesk API"
    DATABASE_URL: str
    REDIS_URL: str
    GEMINI_API_KEY: str
    GEMINI_MODEL: str = "gemini-3.8-flash"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
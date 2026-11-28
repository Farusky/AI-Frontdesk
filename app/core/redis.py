from urllib.parse import urlparse
from arq import create_pool
from arq.connections import RedisSettings
from app.core.config import settings


def get_redis_settings() -> RedisSettings:
    parsed = urlparse(settings.REDIS_URL)
    is_tls = parsed.scheme == "rediss"
    return RedisSettings(
        host=parsed.hostname or "localhost",
        port=parsed.port or (6380 if is_tls else 6379),
        username=parsed.username,
        password=parsed.password,
        ssl=is_tls,
    )


async def create_arq_pool():
    return await create_pool(get_redis_settings())
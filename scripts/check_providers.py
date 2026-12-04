"""Manual provider connectivity smoke test (requires real API credentials in .env)."""

from __future__ import annotations

import asyncio

from app.core.config import get_settings
from app.providers.opensubtitles import OpenSubtitlesProvider
from app.providers.subdl import SubDLProvider
from app.schemas.subtitle import SubtitleSearchQuery


async def main() -> None:
    settings = get_settings()
    providers = [
        OpenSubtitlesProvider(settings),
        SubDLProvider(settings),
    ]
    try:
        for provider in providers:
            health = await provider.health_check()
            print(
                f"[{provider.name}] configured={health.configured} "
                f"healthy={health.healthy} err={health.last_error}"
            )
            if health.healthy:
                results = await provider.search(
                    SubtitleSearchQuery(
                        query="Interstellar",
                        release_year=2014,
                        languages=["fa", "en"],
                    )
                )
                print(f"  -> sample search returned {len(results)} results")
    finally:
        for provider in providers:
            await provider.close()


if __name__ == "__main__":
    asyncio.run(main())

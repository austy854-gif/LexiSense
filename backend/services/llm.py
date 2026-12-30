"""Single-turn chat completion through the official ``openai`` SDK.

``OPENAI_API_KEY`` is required for AI features. ``OPENAI_BASE_URL`` (read by
the SDK) points it at an OpenAI-compatible endpoint, and ``OPENAI_MODEL``
overrides the model.
"""

from openai import AsyncOpenAI

from utils.env import get_env

DEFAULT_MODEL = "gpt-5.2"
_TIMEOUT_SECONDS = 90.0
_MAX_RETRIES = 2


async def complete(api_key: str, system_message: str, user_message: str) -> str:
    """Return the model's text reply, or ``""`` when it sends none."""
    async with AsyncOpenAI(
        api_key=api_key, timeout=_TIMEOUT_SECONDS, max_retries=_MAX_RETRIES
    ) as client:
        response = await client.chat.completions.create(
            model=get_env("OPENAI_MODEL", DEFAULT_MODEL),
            store=False,
            messages=[
                {"role": "system", "content": system_message},
                {"role": "user", "content": user_message},
            ],
        )
    if not response.choices:
        return ""
    return response.choices[0].message.content or ""

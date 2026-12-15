"""Token estimate shared by document handling (attachments) and the model-API request check
(model_api_request, which also runs in the gateway interceptor — so no third-party imports here)."""

import math

CHARS_PER_TOKEN = 3   # deliberately conservative (English is ~4)


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)

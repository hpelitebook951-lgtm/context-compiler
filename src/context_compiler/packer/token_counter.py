import math
from typing import Any, Optional

tiktoken: Any
try:
    import tiktoken
except ImportError:
    tiktoken = None


class TokenCounter:
    """Computes exact LLM token counts via tiktoken with an offline fallback."""

    def __init__(self, encoding_name: str = "cl100k_base"):
        self.encoding_name = encoding_name
        self._encoder: Optional[Any] = None
        if tiktoken is not None:
            try:
                self._encoder = tiktoken.get_encoding(encoding_name)
            except Exception:
                # Fallback if air-gapped environment cannot fetch BPE ranks
                self._encoder = None

    def count(self, text: str) -> int:
        if not text:
            return 0
        if self._encoder is not None:
            return len(self._encoder.encode(text, disallowed_special=()))
        # ~3.7 chars per token is typical for Python source code
        return math.ceil(len(text) / 3.7)
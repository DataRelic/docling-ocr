"""Exact per-token text for a byte-level BPE tokenizer.

`tokenizer.decode([id])` on a single token of a multi-byte UTF-8 character (CJK, accents,
some symbols) yields U+FFFD. Here each token is turned into its raw bytes and fed through an
incremental UTF-8 decoder, so a token that only completes a character carries that character
and a token holding a partial character carries "" - concatenating the per-token texts gives
exactly the decoded string.
"""

from __future__ import annotations

import codecs
from functools import lru_cache


@lru_cache(maxsize=1)
def _byte_decoder() -> dict[str, int]:
    """Inverse of GPT-2's bytes_to_unicode table."""
    bs = list(range(ord("!"), ord("~") + 1)) + list(range(ord("¡"), ord("¬") + 1)) + list(range(ord("®"), ord("ÿ") + 1))
    cs = bs[:]
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return {chr(c): b for b, c in zip(bs, cs)}


class TokenTexts:
    """Maps token ids to (bytes, is_special) using a Hugging Face tokenizer."""

    def __init__(self, tokenizer):
        self.tok = tokenizer
        self.added = {i: a for i, a in tokenizer.added_tokens_decoder.items()}
        self.special_ids = {i for i, a in self.added.items() if a.special}
        self._cache: dict[int, bytes] = {}

    def is_special(self, token_id: int) -> bool:
        return token_id in self.special_ids

    def token_bytes(self, token_id: int) -> bytes:
        b = self._cache.get(token_id)
        if b is not None:
            return b
        a = self.added.get(token_id)
        if a is not None:
            b = a.content.encode("utf-8")
        else:
            piece = self.tok.convert_ids_to_tokens(token_id)
            dec = _byte_decoder()
            try:
                b = bytes(dec[c] for c in piece)
            except (KeyError, TypeError):
                b = self.tok.decode([token_id]).encode("utf-8")
        self._cache[token_id] = b
        return b

    def stream(self) -> "TokenTextStream":
        return TokenTextStream(self)


class TokenTextStream:
    """Incremental decoder: push token ids one at a time, get each token's text."""

    def __init__(self, tt: TokenTexts):
        self.tt = tt
        self.dec = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def push(self, token_id: int) -> tuple[str, bool]:
        special = self.tt.is_special(token_id)
        return self.dec.decode(self.tt.token_bytes(token_id)), special

    def flush(self) -> str:
        return self.dec.decode(b"", final=True)

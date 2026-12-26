"""Private placeholder tokens used while processing one page.

Removed or flagged content is replaced by a token so we can later tell which
slice it was in. Tokens carry a random per-request nonce, so page text cannot
forge them, and they are always stripped before anything is returned.
"""
import re
import secrets

# Hidden-content reason codes (letters only, so markdownify never escapes them).
REASONS = {
    "dn": "display:none / hidden",
    "vh": "visibility:hidden",
    "op": "opacity:0",
    "fs": "zero font size",
    "off": "positioned off-screen",
    "clip": "clipped away",
    "size": "zero-size box",
    "color": "text colour matches background",
    "tr": "transparent text",
    "cm": "HTML comment",
}

STRONG_PLACEHOLDER = "[removed: text addressed to AI]"


class Markers:
    def __init__(self) -> None:
        self.nonce = secrets.token_hex(6)
        self.re = re.compile(
            "\u27e6" + self.nonce + r":([a-z]+)(?::([a-z0-9]+))?(?::([a-z0-9]+))?\u27e7"
        )

    def _t(self, *parts: str) -> str:
        return "\u27e6" + ":".join((self.nonce,) + parts) + "\u27e7"

    def hidden(self, reason: str, injection: bool) -> str:
        return self._t("h", reason, "1" if injection else "0")

    def strong(self) -> str:  # visible AI instruction that was cut (rendered as placeholder)
        return self._t("s")

    def strong_count(self) -> str:  # same, but counted only (no placeholder text)
        return self._t("x")

    def weak(self) -> str:  # possible AI steering, kept
        return self._t("w")

    def table(self, i: int) -> str:
        return self._t("t", str(i))

    def heading(self, i: int) -> str:
        return self._t("g", str(i))

    def strip(self, text: str) -> str:
        return self.re.sub("", text)

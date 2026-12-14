"""Validation for user-chosen text colors."""
import re

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# Darkest app background; the color must stay readable on it.
_BG_HEX = "#1a0d03"
MIN_CONTRAST = 4.5  # WCAG AA for body text


def _luminance(hex_color: str) -> float:
    channels = []
    for i in (1, 3, 5):
        c = int(hex_color[i:i + 2], 16) / 255
        channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    r, g, b = channels
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_on_dark(hex_color: str) -> float:
    lighter = _luminance(hex_color) + 0.05
    darker = _luminance(_BG_HEX) + 0.05
    return lighter / darker


def normalize_text_color(value):
    """Return (color, error). Empty input clears the color: (None, None)."""
    value = (value or "").strip()
    if not value:
        return None, None
    if not _HEX_RE.match(value):
        return None, "Text color must look like #ff9a3d."
    value = value.lower()
    if contrast_on_dark(value) < MIN_CONTRAST:
        return None, "That text color is too dark to read. Pick a lighter one."
    return value, None

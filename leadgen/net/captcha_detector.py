"""Simple CAPTCHA detection — pauses scraping and notifies user."""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

CAPTCHA_INDICATORS = [
    r"captcha",
    r"recaptcha",
    r"hcaptcha",
    r"challenge-platform",
    r"cf-turnstile",
    r"verify you are human",
    r"please verify",
    r"unusual traffic",
    r"automated queries",
    r"bot detection",
]

_pattern = re.compile("|".join(CAPTCHA_INDICATORS), re.IGNORECASE)


def detect_captcha(html: str) -> bool:
    """Returns True if the HTML likely contains a CAPTCHA challenge."""
    return bool(_pattern.search(html[:5000]))

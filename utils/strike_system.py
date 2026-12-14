"""
utils/strike_system.py — VybeFlow Strike/Violation Response System
===================================================================

When users post hate speech, curse words, or abusive content, instead of
blocking the post silently, they see:
  1. A visual STRIKE notification with a cracked screen effect
  2. A Pac-Man "wakka-wakka" sound effect
  3. Strike counter (1/3, 2/3, 3/3 = banned)
  4. Educational message about community guidelines

This makes moderation feel more like a game/consequence system rather
than arbitrary censorship.
"""

import re
from typing import Optional

# Curse words / mild profanity that trigger a strike + visual/audio feedback
CURSE_PATTERNS = [
    r"\bshit",
    r"\basshole",
    r"\bdamn",
    r"\bcrap",
    r"\bhell\b",
    r"\bf[u]+ck",  # Match fuck, fuuuck, etc.
    r"\bbitches?\b",
    r"\bdumbass\b",
    r"\bidiot\b",
    r"\bmoron\b",
    r"\bstupid\b",
    r"\bassclown\b",
    r"\bprick\b",
    r"\bjerk\b",
]

# Hate speech / targeted slurs that trigger immediate strike
HATE_SPEECH_PATTERNS = [
    r"\b(fag+ot|f[a@]g)\b",
    r"\b(nigg+[ae]r)\b",  # Hard-r variant — always hate speech
    r"\bnigg+g+[a@]\b",  # Multiple g's typically indicate emphasis/slur (niggga, nigggga, etc.)
    r"\b(ch[i1]nk)\b",
    r"\b(sp[i1]c|sp[i1]ck)\b",
    r"\b(k[iy]ke)\b",
    r"\b(w[e3]tb[a@]ck)\b",
    r"\b(tr[a@]nn[yi]e?)\b",
    r"\b(r[e3]t[a@]rd)\b",
    r"\b(coon|c00n)\b",
    # Note: single "nigga" without context is NOT included here - checked via DIRECTED_NIGGA_PATTERNS only
]

# Directed "nigga" insults (context matters)
DIRECTED_NIGGA_PATTERNS = [
    r"\b(?:you|your|this|that|stupid|dumb|fucking|fuckin|ugly|fat|dirty|lil|little|punk.ass|bitch.ass)\s+n[i1]gg+[a@]\b",
    r"\bn[i1]gg+[a@]\s+(?:ass|bitch|hoe)\b",
    r"\bcall(?:ed|ing)?\s+(?:me|him|her|them|us)\s+(?:a\s+)?n[i1]gg+[a@]\b",
    r"\bn[i1]gg+[a@]s?\s+?(?:ain|aint|never|suck|stupid|dumb|ass|hoe|bitch)\b",  # "niggas suck" type statements
]


def check_for_violations(text: str) -> dict:
    """
    Scan text for curse words and hate speech.
    
    Returns:
    {
        'has_curse': bool,
        'has_hate': bool,
        'violation_type': 'curse' | 'hate' | None,
        'matched_terms': list of terms found,
    }
    """
    if not text:
        return {
            'has_curse': False,
            'has_hate': False,
            'violation_type': None,
            'matched_terms': [],
        }
    
    text_lower = text.lower()
    matched_terms = []
    has_curse = False
    has_hate = False
    
    # Check for curse words
    for pattern in CURSE_PATTERNS:
        if re.search(pattern, text_lower, re.IGNORECASE):
            has_curse = True
            # Extract the matched term for display
            match = re.search(pattern, text_lower, re.IGNORECASE)
            if match:
                matched_terms.append(match.group(0))
    
    # Check for hate speech
    for pattern in HATE_SPEECH_PATTERNS:
        if re.search(pattern, text_lower, re.IGNORECASE):
            has_hate = True
            match = re.search(pattern, text_lower, re.IGNORECASE)
            if match:
                matched_terms.append(match.group(0))
    
    # Check for directed nigga insults (context-sensitive)
    for pattern in DIRECTED_NIGGA_PATTERNS:
        if re.search(pattern, text_lower, re.IGNORECASE):
            has_hate = True
            match = re.search(pattern, text_lower, re.IGNORECASE)
            if match:
                matched_terms.append(match.group(0))
    
    # Hate speech is priority
    violation_type = None
    if has_hate:
        violation_type = 'hate'
    elif has_curse:
        violation_type = 'curse'
    
    return {
        'has_curse': has_curse,
        'has_hate': has_hate,
        'violation_type': violation_type,
        'matched_terms': list(set(matched_terms))[:3],  # Max 3 terms shown
    }


def generate_strike_response(violation_type: str, strike_number: int, username: str = "User") -> dict:
    """
    Generate the JSON response for a strike violation.
    
    Args:
        violation_type: 'curse' or 'hate'
        strike_number: Current strike count (1, 2, or 3)
        username: Username of violator
    
    Returns:
        dict with strike response, audio effect, visual effect, etc.
    """
    
    # Messages vary by violation type and strike number
    if violation_type == 'hate':
        titles = {
            1: "🚫 Hate Speech Strike 1/3",
            2: "⚠️  Hate Speech Strike 2/3 — FINAL WARNING",
            3: "🔴 BANNED — 3 Strikes for Hate Speech",
        }
        messages = {
            1: "Your post contains hate speech and violates our community guidelines. Keep VybeFlow inclusive and respectful.",
            2: "This is your FINAL WARNING. One more violation will result in a permanent ban from VybeFlow.",
            3: "You have been permanently banned for repeated hate speech violations. Your account has been suspended.",
        }
        emoji_base = "🚫"
    else:  # curse words
        titles = {
            1: "⚠️  Language Strike 1/3",
            2: "⚠️  Language Strike 2/3 — FINAL WARNING",
            3: "🔴 BANNED — 3 Strikes for Abusive Language",
        }
        messages = {
            1: "Your post contains excessive profanity/abusive language. Let's keep VybeFlow respectful.",
            2: "This is your FINAL WARNING. One more violation will result in a permanent ban from VybeFlow.",
            3: "You have been permanently banned for repeated abusive language violations. Your account has been suspended.",
        }
        emoji_base = "⚠️"
    
    return {
        "ok": False,
        "strike": True,
        "strike_type": violation_type,  # 'curse' or 'hate'
        "strike_number": strike_number,
        "strike_max": 3,
        "title": titles.get(strike_number, titles[1]),
        "message": messages.get(strike_number, messages[1]),
        "guideline": "Community Guidelines — Respectful Behavior Required",
        "visual_effect": {
            "type": "cracked_screen",
            "intensity": strike_number,  # 1 = light crack, 2 = more cracks, 3 = shattered
            "duration_ms": 2000,  # Animation lasts 2 seconds
        },
        "audio_effect": {
            "type": "pacman_wakka",  # Classic Pac-Man "wakka-wakka" sound
            "volume": 0.7,
            "plays": strike_number,  # 1 strike = 1 wakka, 2 strikes = 2 wakkas, etc.
            "url": "/static/audio/pacman-wakka.mp3",
        },
        "user_message": {
            "emoji": emoji_base,
            "title": titles.get(strike_number, titles[1]),
            "description": messages.get(strike_number, messages[1]),
            "action": "Appeal Ban" if strike_number == 3 else "Understand",
        },
        "redirect": "/blocked" if strike_number >= 3 else None,
    }

"""Deterministic, no-network classification used when every Gemini model is unavailable.

This is a safety net, not a replacement for the AI: it only ever runs when a request
already failed on quota/region/capacity errors AND the user typed a description, so
the app can still answer instead of showing "The AI service had a problem".

It matches the hint against the admin-managed guideline examples, returns a low
confidence and asks a follow-up question so the result is never presented as certain.
"""

import re

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Words that carry no category signal.
_STOP = {
    "a", "an", "the", "of", "from", "my", "in", "on", "at", "for", "and", "or", "with",
    "is", "it", "this", "that", "used", "old", "broken", "empty", "small", "big",
    "kitchen", "home", "house", "room", "one", "some", "please", "item", "waste",
}


def _tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOP}


def _score(phrase: str, hint: str, hint_tokens: set[str]) -> float:
    phrase_l = phrase.lower().strip()
    if not phrase_l:
        return 0.0
    # Whole-phrase match is a strong signal ("pet bottle" in the hint).
    if phrase_l in hint:
        return 3.0
    overlap = _tokens(phrase_l) & hint_tokens
    return float(len(overlap))


def guess(hint: str, guidelines: list[dict]) -> dict:
    """Best-effort classification dict shaped like the AI's structured output."""
    hint_l = hint.lower()
    hint_tokens = _tokens(hint)

    best = None
    best_score = 0.0
    for g in guidelines:
        score = 0.0
        for example in g.get("examples") or []:
            score = max(score, _score(example, hint_l, hint_tokens))
        for extra in (g.get("name", ""), g.get("key", "")):
            score = max(score, _score(extra, hint_l, hint_tokens))
        # A word from the description is a weaker signal than an example.
        if not score:
            score = 0.5 * len(_tokens(g.get("description", "")) & hint_tokens)
        if score > best_score:
            best, best_score = g, score

    if best is None or best_score <= 0:
        best = next((g for g in guidelines if g.get("key") == "general"), None) or (guidelines[0] if guidelines else {})
        best_score = 0.0

    confidence = 0.55 if best_score >= 3 else 0.45 if best_score >= 1 else 0.3
    steps = list(best.get("disposal_steps") or []) or [
        "Keep this item separate from wet waste.",
        "Hand it to your municipal collector or the nearest authorised centre.",
    ]
    options = [g.get("name", g.get("key", "")) for g in guidelines if g.get("key") != best.get("key")][:3]

    return {
        "item_name": hint.strip()[:80] or "Unknown item",
        "category": best.get("key", "general"),
        "subcategory": "",
        "confidence": confidence,
        "disposal_steps": steps[:6],
        "hazards": list(best.get("hazards") or [])[:4],
        "eco_tip": (
            "The AI is temporarily unavailable, so this is a best guess from your description. "
            "Add a clear photo for an accurate result."
        ),
        "needs_follow_up": True,
        "follow_up_question": "Which of these best describes the item?",
        "follow_up_options": options,
    }

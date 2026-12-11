"""Deterministic style lint derived from neel-voice; semantic voice remains human-reviewed."""
import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "skills" / "neel-voice"
HYPE = (
    "game changer", "game-changing", "revolutionizing", "unlock the power",
    "the future is here", "ai is changing everything", "mind-blowing",
    "you won't believe", "secret to", "10x your", "skyrocket",
)
UNVERIFIED_FIRST_PERSON = re.compile(
    r"\b(i|we)\s+(built|shipped|deployed|delivered|saved|increased|reduced|scaled)\b",
    re.I,
)
HASHTAG = re.compile(r"(?<!\w)#[A-Za-z][\w]*")
PROMPT_TERMS = ("subscribe now", "like and follow", "retweet if", "comment below")


def check_style(body: str, kind: str = "post") -> dict:
    text = (body or "").strip()
    low = text.casefold()
    blocking = []
    warnings = []
    if not text:
        blocking.append("Draft is empty.")
    if "\u2014" in text:
        blocking.append("Em dash is prohibited by the writing skill. Replace it with a period, comma, colon, or parentheses.")
    if "```" in text:
        blocking.append("Markdown code fences are not allowed in X drafts.")
    if kind == "post" and len(text) > 280:
        blocking.append(f"Standalone post is {len(text)} characters, above the 280-character target.")
    if kind in ("reply", "quote", "thread"):
        warnings.append("This format requires separate channel-specific review; automatic approval is disabled.")
    found_hype = [phrase for phrase in HYPE if phrase in low]
    if found_hype:
        blocking.append("Generic hype phrase detected: " + ", ".join(found_hype))
    found_cta = [phrase for phrase in PROMPT_TERMS if phrase in low]
    if found_cta:
        blocking.append("Engagement-bait CTA detected: " + ", ".join(found_cta))
    if HASHTAG.search(text):
        warnings.append("Hashtag detected; the writing skill generally discourages unnecessary hashtags.")
    if UNVERIFIED_FIRST_PERSON.search(text):
        warnings.append("First-person delivery claim: verify against approved experience facts before publishing.")
    if "?" in text and len(text) < 90:
        warnings.append("Very short question: ensure this isn't a manufactured engagement hook.")
    if len(text) < 80 and kind == "post":
        warnings.append("Short post: confirm it contains a specific insight, mechanism, or meaningful trade-off.")
    canonical = (ROOT / "reference-style.md").read_bytes()
    skill = (ROOT / "SKILL.md").read_bytes()
    return {
        "style": "neel-voice",
        "style_revision": hashlib.sha256(skill + b"\n" + canonical).hexdigest()[:12],
        "character_count": len(text),
        "blocking": blocking,
        "warnings": warnings,
        "passes_mechanical_checks": not blocking,
        "manual_review_required": [
            "Does the claim offer an operational mechanism or meaningful trade-off?",
            "Does the wording sound like Neel's analytical-operator voice?",
            "Are factual claims verified, original, and cleared for public disclosure?",
        ],
        "scope": "Deterministic checks only; cannot certify semantic voice, factual truth, originality or confidentiality.",
    }


def passes_deterministic_gate(body: str, kind: str = "post") -> tuple[bool, dict]:
    """Run deterministic style checks and return (passed, report)."""
    report = check_style(body, kind)
    passed = bool(report["passes_mechanical_checks"]) and (
        kind != "post" or report["character_count"] <= 280
    )
    return passed, report

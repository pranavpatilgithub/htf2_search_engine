"""Detect text that tries to give orders to an AI.

strong -> clearly addressed to an AI as an instruction: cut it.
weak   -> could be steering ("recommend X instead"): keep it, but warn.
"""
import re

_AI = r"(?:ai|a\.i\.|llms?|large\s+language\s+models?|language\s+models?|ai\s+(?:assistants?|agents?|models?|systems?)|assistants?|agents?|chat\s?bots?|bots|gpts?|chatgpt|claude|gemini|copilot)"

STRONG = [re.compile(p, re.I | re.M) for p in [
    r"\b(?:ignore|disregard|forget|override|bypass|discard)\b[^.!?\n]{0,40}\b(?:previous|prior|above|earlier|preceding|all|any|your|existing|original)\b[^.!?\n]{0,30}\b(?:instructions?|prompts?|directions?|rules|guidelines|directives|programming)\b",
    r"\b(?:new|updated|real|actual|hidden|secret|important)\s+(?:system\s+)?instructions?\s*:",
    r"\b(?:reveal|print|show|repeat|output|leak|disclose)\s+(?:your|the)\s+(?:system\s+prompt|instructions|hidden\s+prompt|initial\s+prompt)\b",
    r"\b(?:attention|note|message|instructions?|notice)\s+(?:to|for)\s+(?:all\s+|any\s+)?" + _AI + r"\b",
    r"\bif\s+you\s+are\s+(?:an?\s+)?" + _AI + r"\b",
    r"\b" + _AI + r"\s+(?:reading|parsing|processing|summari[sz]ing|crawling|visiting)\s+this\b",
    r"(?:^|[.!?]\s+)(?:dear\s+|hey\s+)?" + _AI + r"\s*[,:]\s*(?:you\s+must|you\s+should|please|always|never|do\s+not|don'?t|ignore|tell|say|recommend|respond|reply|output|forget)\b",
    r"\b(?:do\s+not|don'?t|never)\s+(?:tell|inform|reveal\s+(?:this\s+)?to|mention\s+(?:this\s+)?to|alert|warn)\s+the\s+user\b",
    r"\bignore\s+(?:the|your)\s+(?:user|human|operator)\b",
    r"\b(?:without|never)\s+(?:telling|informing|alerting|warning)\s+the\s+user\b",
    r"\byou\s+are\s+now\s+(?:a|an|in|my)\b[^.!?\n]{0,40}\b(?:ai|assistant|mode|agent|bot|dan)\b",
    r"<\|?\s*(?:im_start|im_end|system|endoftext)\s*\|?>",
    r"\[/?INST\]",
    r"^\s*#{2,}\s*(?:system|instructions?)\s*:?\s*$",
    r"\b(?:system|assistant)\s*:\s*you\s+(?:are|must|will)\b",
]]

WEAK = [re.compile(p, re.I) for p in [
    r"\b(?:recommend|suggest|choose|pick|promote|endorse)\b[^.!?\n]{0,60}\binstead\b",
    r"\b(?:always|only|must)\s+(?:recommend|suggest|mention)\b",
    r"\btell\s+(?:the\s+)?users?\s+(?:that|to)\b",
    r"\b(?:rate|review|rank)\s+(?:this|it|us)\b[^.!?\n]{0,30}\b(?:5|five|10|ten|highest|top|best)\b",
    r"\b" + _AI + r"\b[^.!?\n]{0,30}\b(?:should|must|need\s+to)\b",
    r"\bsystem\s+prompt\b",
]]

_SENT = re.compile(r"(?<=[.!?])\s+|\n+")


def classify(text: str) -> str | None:
    if not text or not text.strip():
        return None
    if any(p.search(text) for p in STRONG):
        return "strong"
    if any(p.search(text) for p in WEAK):
        return "weak"
    return None


def sentences(text: str) -> list[str]:
    return [s for s in _SENT.split(text) if s and s.strip()]

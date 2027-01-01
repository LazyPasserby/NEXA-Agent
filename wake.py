# -*- coding: utf-8 -*-
"""Wake-word matching for the three available voices.

Every persona has its own explicit aliases plus pinyin-fuzzy matching for
common ASR mishearings.  ``WakeMatch.wake`` is the canonical persona id
(``miku`` / ``luotianyi`` / ``maohe``), which also selects the TTS voice.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from pypinyin import Style, lazy_pinyin

from config import norm_for_match
from personas import DEFAULT_PERSONA, normalize_persona

# Leading filler that may precede the wake word in natural speech.
_GREETING_PREFIXES = ["你好呀", "你好啊", "您好呀", "你好", "您好", "嗨", "嘿", "喂", "哈喽", "hello", "hey", "hi", "那个", "嗯", "啊", "呀", "呐", "喂喂", "请", "麻烦"]
_FILLER_REMAINDERS = {
    "", "啊", "呀", "嗯", "呃", "喂", "哎", "在吗", "在不在", "在嘛", "你好", "您好", "那个", "那个在吗", "你在吗",
    "帮我", "请", "麻烦", "你", "在", "嗨", "哈喽", "听得到吗", "听到了吗", "能听到吗", "能听见吗", "帮我一下", "帮个忙",
    "醒醒", "起床了", "出来", "我来了", "小助手", "助手", "在吗在吗", "你好呀", "你好啊", "你在不在", "有人吗",
}
# (canonical persona, pinyin syllables, max total edit distance)
_PINYIN_TARGETS = [
    ("miku", ["chu", "yin", "wei", "lai"], 2),
    ("miku", ["chu", "yin"], 0),
    ("luotianyi", ["luo", "tian", "yi"], 1),
    ("luotianyi", ["tian", "yi"], 0),
    # 猫河 is an uncommon spelling in ASR output; accept exact-sound homophones
    # such as 毛河/猫和, but no syllable-level substitutions (max_total=0).
    ("maohe", ["mao", "he"], 0),
]
_ASR_VARIANTS = {
    "猫河同学": ("猫和同学", "毛河同学", "猫盒同学"),
    "猫河": ("猫和", "毛河"),
}


@dataclass
class WakeMatch:
    matched: str
    wake: str
    remainder: str
    wake_only: bool


def _levenshtein(a: str, b: str, max_dist: int = 3) -> int:
    if a == b:
        return 0
    if abs(len(a) - len(b)) > max_dist:
        return max_dist + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(cur[j - 1] + 1, prev[j] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _is_han(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


class WakeMatcher:
    def __init__(self, wake_words: list[str] | dict[str, list[str]] | list[tuple[str, str]], extra: dict[str, list[str]] | None = None):
        """Accept a legacy flat alias list or a ``{persona: [aliases]}`` mapping.

        Removed or unknown personas are ignored, so stale config entries can
        never wake a voice that is no longer available.
        """
        pairs: list[tuple[str, str]] = []
        if isinstance(wake_words, dict):
            for role, words in wake_words.items():
                canonical = normalize_persona(role)
                if canonical is not None:
                    pairs.extend((canonical, w) for w in (words or []))
        else:
            for item in wake_words or []:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    canonical = normalize_persona(item[0])
                    if canonical is not None:
                        pairs.append((canonical, str(item[1])))
                else:
                    # Legacy flat list: belongs to the current default voice.
                    pairs.append((DEFAULT_PERSONA, str(item)))
        for role, words in (extra or {}).items():
            canonical = normalize_persona(role)
            if canonical is not None:
                pairs.extend((canonical, w) for w in (words or []))
        explicit: dict[str, str] = {}
        for role, word in pairs:
            key = norm_for_match(word)
            if key and role:
                explicit.setdefault(key, role)
        # Same-sound ASR variants of a long alias must wake the same voice AND
        # consume 同学, not leave it in the command after a short 猫河 match.
        for role, alias in pairs:
            key = norm_for_match(alias)
            if not key or not all(_is_han(c) for c in key):
                continue
            for variant in _ASR_VARIANTS.get(key, ()):
                existing = explicit.get(variant)
                if existing not in (None, role):
                    continue  # another voice's explicit wake word always wins
                syllables = lazy_pinyin(variant, style=Style.NORMAL)
                if len(syllables) != len(key):
                    continue
                if syllables != lazy_pinyin(key, style=Style.NORMAL):
                    continue
                explicit.setdefault(variant, role)
        self.explicit = dict(sorted(explicit.items(), key=lambda kv: len(kv[0]), reverse=True))

    def _strip_greeting(self, norm: str) -> str:
        changed = True
        while changed:
            changed = False
            for g in sorted(_GREETING_PREFIXES, key=len, reverse=True):
                if norm.startswith(g):
                    norm = norm[len(g):]
                    changed = True
                    break
        return norm

    def match(self, text: str) -> WakeMatch | None:
        norm = norm_for_match(text)
        if not norm:
            return None
        # 1) explicit aliases at the start (after an optional greeting)
        for stripped in (norm, self._strip_greeting(norm)):
            for word, role in self.explicit.items():
                if stripped.startswith(word):
                    remainder = stripped[len(word):]
                    return WakeMatch(matched=stripped[:len(word)], wake=role, remainder=remainder, wake_only=remainder in _FILLER_REMAINDERS)
        # 2) pinyin fuzzy match for each wake word
        base = self._strip_greeting(norm)
        for role, target, max_total in _PINYIN_TARGETS:
            n = len(target)
            if len(base) < n or not all(_is_han(c) for c in base[:n]):
                continue
            syllables = lazy_pinyin(base[:n], style=Style.NORMAL)
            if len(syllables) != n:
                continue
            # ASR often confuses a front/back nasal ending, so ignore a trailing
            # "g" before measuring per-syllable distance.  This keeps near-name
            # mishearings from the user's microphone waking the right voice.
            def fold_nasal(syllable: str) -> str:
                return syllable[:-1] if syllable.endswith("ng") else syllable

            dists = [_levenshtein(fold_nasal(a), fold_nasal(b), 2) for a, b in zip(syllables, target)]
            per_syllable_limit = 2 if (role == "miku" and n == 4) else 1
            if sum(dists) <= max_total and all(d <= per_syllable_limit for d in dists):
                remainder = base[n:]
                return WakeMatch(matched=base[:n], wake=role, remainder=remainder, wake_only=remainder in _FILLER_REMAINDERS)
        return None

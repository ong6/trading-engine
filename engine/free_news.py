"""Offline issuer matching for editorial headlines; not the registered P15 mapper."""
from __future__ import annotations

import html
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

WORDS = re.compile(r"[^\W_]+", re.UNICODE)
SYMBOL = r"[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*"
TAG = re.compile(rf"(?<![\w$])(?:\$|(?:NASDAQ|NYSE|AMEX)\s*:\s*)({SYMBOL})(?![\w]|[.-]\w)",
                 re.IGNORECASE | re.ASCII)
PARENS = re.compile(rf"\(({SYMBOL})\)")
LISTING = re.compile(r"\s+-\s+|\s+\b(?:class [a-z0-9-]+ (?:common|ordinary|capital)|"
                     r"common stock|ordinary shares?|american depositary|capital stock|"
                     r"new common stock|ads each|depositary shares?)\b", re.I)
SUFFIX = re.compile(r"(?:[\s,.]+(?:incorporated|inc|corporation|corp|limited|ltd|plc|"
                    r"holdings?|group|company|co|s\.?a|n\.?v|a\.?g|technologies|platforms)"
                    r"[.,]*)+$", re.I)
SECONDARY = re.compile(r"\b(?:warrants?|preferred stock|preferred shares?|subscription rights)\b",
                       re.I)
GENERIC = frozenset("arm block capital core enterprise first gap group growth hold holdings "
                    "income intelligence international liberty national one open preferred "
                    "real select stock target technology trust united us visa world".split())
NUMBER = r"(?:\d{1,2}|two|three|four|five|six|seven|eight|nine|ten)"
LISTICLE = re.compile(rf"\b(?:{NUMBER}\s+(?:(?:best|top|great|cheap|growth|dividend|ai|tech|"
                      r"smart|unstoppable|reliable|high.yield|winning)\s+){0,3}"
                      r"(?:stocks?|picks|ways|things|reasons|lessons|tips|ideas|companies|etfs|"
                      r"funds|deals|products|alternatives|mistakes|charts|predictions)\b|"
                      r"(?:top|best)\s+\d{1,2}\b|(?:best|top)\s+(?:stocks|picks|deals)\s+to\b)",
                      re.I)


def _clean(text: str) -> str:
    return unicodedata.normalize("NFKC", html.unescape(text))


def _name_tokens(text: str) -> tuple[str, ...]:
    return tuple(WORDS.findall(text.casefold()))


@dataclass(frozen=True)
class HeadlineMatch:
    tickers: tuple[str, ...]
    listicle: bool


class HeadlineMatcher:
    """Index one caller-supplied, dated security directory. No web or store access."""

    def __init__(self, directory: Mapping[str, str | None]):
        self.symbols = frozenset(directory)
        names = defaultdict(set)
        self.initialisms = set()
        for symbol, name in directory.items():
            if not name or SECONDARY.search(name):
                continue
            name = LISTING.split(_clean(name), maxsplit=1)[0].strip(" ,.")
            short = SUFFIX.sub("", name).rstrip(" ,.")
            aliases = {name, short, re.sub(r"\.com$", "", short, flags=re.I)}
            for alias in aliases:
                tokens = _name_tokens(alias)
                if not tokens or (len(tokens) == 1 and (len(tokens[0]) < 4 or tokens[0] in GENERIC)):
                    continue
                names[tokens].add(symbol)
            words = _name_tokens(short)
            if len(words) >= 3 and "".join(w[0] for w in words).upper() == symbol:
                self.initialisms.add(symbol)
        # Retain ambiguous phrases as blockers: never descend into a shorter issuer name.
        self.phrases = {k: next(iter(v)) if len(v) == 1 else None for k, v in names.items()}
        self.longest = max(map(len, self.phrases), default=0)

    def match(self, title: str) -> HeadlineMatch:
        text = _clean(title)
        symbols = {t.upper() for t in TAG.findall(text)} | set(PARENS.findall(text))
        words = WORDS.findall(text)
        symbols.update(self.initialisms.intersection(words))
        found = set(self.symbols.intersection(symbols))
        folded = tuple(word.casefold() for word in words)
        i = 0
        while i < len(words):
            for end in range(min(i + self.longest, len(words)), i, -1):
                key = folded[i:end]
                if key not in self.phrases:
                    continue
                symbol = self.phrases[key]
                if symbol and (end > i + 1 or words[i][0].isupper()):
                    found.add(symbol)
                i = end
                break
            else:
                i += 1
        return HeadlineMatch(tuple(sorted(found)), bool(LISTICLE.search(text)))

    def rank(self, titles: Iterable[str]) -> list[tuple[str, HeadlineMatch]]:
        """Preserve the caller's order within each tier; demote lists, never discard them."""
        return sorted(((title, self.match(title)) for title in titles), key=lambda p: p[1].listicle)

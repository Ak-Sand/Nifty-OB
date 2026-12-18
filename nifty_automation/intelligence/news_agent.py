"""
News Agent — Real-time market news fetcher + sentiment analyzer.

Sources:
  1. Google News RSS  (unlimited, no key needed)
  2. Economic Times / Moneycontrol RSS
  3. NewsAPI.org       (free tier — 100 req/day, needs NEWSAPI_KEY env var)

Sentiment:
  - VADER (general NLP) + financial-specific keyword dictionary
  - Combined score → Bullish / Bearish / Neutral per headline
  - Aggregate "Market Mood" across all recent news
"""

from __future__ import annotations
import os
import time
import re
import html
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, field, asdict
from urllib.parse import quote_plus

import feedparser
import requests
from loguru import logger

try:
    from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
    _VADER_AVAILABLE = True
except ImportError:
    _VADER_AVAILABLE = False
    logger.warning("vaderSentiment not installed — using keyword-only sentiment")


# ══════════════════════════════════════════════════════════════════
# DATA CLASSES
# ══════════════════════════════════════════════════════════════════

@dataclass
class NewsItem:
    title: str
    source: str
    url: str
    published: str            # ISO string
    published_ts: float       # epoch
    sentiment: str            # BULLISH / BEARISH / NEUTRAL
    sentiment_score: float    # -1.0 to +1.0
    impact: str               # HIGH / MEDIUM / LOW
    keywords_matched: list    # which market keywords triggered
    category: str = ""        # e.g. "RBI", "FII/DII", "Earnings", "Global"

    def to_dict(self):
        return asdict(self)


# ══════════════════════════════════════════════════════════════════
# FINANCIAL KEYWORD DICTIONARY
# ══════════════════════════════════════════════════════════════════

# Positive (bullish) financial terms — Indian market context
_BULLISH_KEYWORDS: Dict[str, float] = {
    # Strong bullish
    "rally": 0.6, "surge": 0.7, "soar": 0.7, "breakout": 0.6, "all-time high": 0.8,
    "record high": 0.8, "52-week high": 0.7, "bull run": 0.8, "buying spree": 0.6,
    "fii buying": 0.7, "dii buying": 0.5, "rate cut": 0.6, "rate pause": 0.3,
    "strong earnings": 0.6, "beat estimates": 0.5, "outperform": 0.4,
    "upside": 0.4, "bullish": 0.6, "optimistic": 0.4, "recovery": 0.4,
    "rebound": 0.5, "bounce": 0.4, "green": 0.3, "gains": 0.4, "up": 0.2,
    "boom": 0.6, "upgrade": 0.5, "overweight": 0.4, "accumulate": 0.4,
    "inflows": 0.5, "stimulus": 0.5, "reform": 0.4, "gdp growth": 0.5,
    "positive": 0.3, "strong": 0.3, "support": 0.2, "momentum": 0.3,
    # Moderate bullish
    "stable": 0.2, "resilient": 0.3, "steady": 0.2, "healthy": 0.3,
    "dovish": 0.4, "easing": 0.3, "low inflation": 0.4,
}

# Negative (bearish) financial terms
_BEARISH_KEYWORDS: Dict[str, float] = {
    # Strong bearish
    "crash": -0.8, "plunge": -0.7, "tumble": -0.6, "selloff": -0.7, "sell-off": -0.7,
    "panic": -0.8, "bloodbath": -0.8, "meltdown": -0.7, "correction": -0.5,
    "bear market": -0.7, "52-week low": -0.7, "circuit breaker": -0.8,
    "fii selling": -0.7, "dii selling": -0.5, "rate hike": -0.6,
    "miss estimates": -0.5, "underperform": -0.4, "downside": -0.4,
    "bearish": -0.6, "pessimistic": -0.4, "fall": -0.3, "decline": -0.4,
    "slip": -0.3, "red": -0.3, "losses": -0.4, "down": -0.2, "drop": -0.4,
    "downgrade": -0.5, "underweight": -0.4, "outflows": -0.5,
    "recession": -0.7, "slowdown": -0.5, "deficit": -0.4, "weak": -0.3,
    "negative": -0.3, "volatile": -0.3, "uncertainty": -0.3, "risk": -0.2,
    # Moderate bearish
    "hawkish": -0.4, "tightening": -0.3, "inflation": -0.3, "high inflation": -0.5,
    "tariff": -0.4, "trade war": -0.5, "sanctions": -0.4, "geopolitical": -0.3,
    "war": -0.5, "crisis": -0.6, "default": -0.6, "debt": -0.3,
}

# NEWS RELEVANCE — keywords to filter for Indian market relevance
_MARKET_KEYWORDS = [
    "nifty", "sensex", "banknifty", "bank nifty", "nse", "bse",
    "rbi", "sebi", "fii", "dii", "fpi",
    "indian market", "india market", "dalal street", "stock market india",
    "rate cut", "rate hike", "repo rate", "monetary policy",
    "options", "futures", "derivatives", "expiry",
    "midcap", "smallcap", "largecap",
    "rupee", "inr", "crude oil", "gold price",
    "gdp india", "inflation india", "iip", "cpi", "wpi",
    "earnings", "quarterly results", "q4 results", "q3 results",
    "ipo", "listing", "buyback",
    "bulls", "bears", "rally", "crash", "correction",
    "global markets", "wall street", "nasdaq", "dow jones", "fed",
]

# Category detection patterns
_CATEGORY_PATTERNS = {
    "RBI/Policy": ["rbi", "repo rate", "rate cut", "rate hike", "monetary policy", "sebi"],
    "FII/DII": ["fii", "dii", "fpi", "inflows", "outflows", "foreign"],
    "Earnings": ["earnings", "quarterly", "results", "revenue", "profit", "loss"],
    "Global": ["fed", "wall street", "nasdaq", "dow", "global", "us market", "china", "crude"],
    "Technical": ["breakout", "support", "resistance", "nifty", "sensex", "rally", "correction"],
    "IPO/Corp": ["ipo", "listing", "buyback", "merger", "acquisition", "stake"],
}


# ══════════════════════════════════════════════════════════════════
# SENTIMENT ENGINE
# ══════════════════════════════════════════════════════════════════

class SentimentEngine:
    """Combined VADER + financial keyword sentiment scoring."""

    def __init__(self):
        self._vader = SentimentIntensityAnalyzer() if _VADER_AVAILABLE else None

    def analyze(self, text: str) -> Tuple[float, str]:
        """
        Returns (score, label).
        score: -1.0 (very bearish) to +1.0 (very bullish)
        label: BULLISH / BEARISH / NEUTRAL
        """
        text_lower = text.lower()

        # 1. VADER score (-1 to +1)
        vader_score = 0.0
        if self._vader:
            vs = self._vader.polarity_scores(text)
            vader_score = vs['compound']  # -1 to +1

        # 2. Financial keyword score
        fin_score = 0.0
        fin_matches = 0
        for kw, weight in _BULLISH_KEYWORDS.items():
            if kw in text_lower:
                fin_score += weight
                fin_matches += 1
        for kw, weight in _BEARISH_KEYWORDS.items():
            if kw in text_lower:
                fin_score += weight  # weight is already negative
                fin_matches += 1

        # Clamp financial score to [-1, 1]
        fin_score = max(-1.0, min(1.0, fin_score))

        # 3. Combined: 40% VADER + 60% financial (financial more reliable for markets)
        if self._vader and fin_matches > 0:
            combined = vader_score * 0.4 + fin_score * 0.6
        elif fin_matches > 0:
            combined = fin_score
        elif self._vader:
            combined = vader_score * 0.7  # Discount VADER-only (less market-specific)
        else:
            combined = 0.0

        combined = max(-1.0, min(1.0, combined))

        # Label thresholds
        if combined >= 0.15:
            label = "BULLISH"
        elif combined <= -0.15:
            label = "BEARISH"
        else:
            label = "NEUTRAL"

        return round(combined, 3), label

    def detect_impact(self, text: str, score: float) -> str:
        """Classify news impact level."""
        text_lower = text.lower()
        abs_score = abs(score)

        # High impact triggers
        high_triggers = [
            "circuit breaker", "all-time high", "record", "crash", "bloodbath",
            "rbi", "rate cut", "rate hike", "emergency", "ban", "scam",
            "war", "pandemic", "default", "crisis", "fed",
        ]
        if any(t in text_lower for t in high_triggers) or abs_score >= 0.6:
            return "HIGH"
        elif abs_score >= 0.3:
            return "MEDIUM"
        return "LOW"

    def detect_category(self, text: str) -> str:
        """Detect news category."""
        text_lower = text.lower()
        for category, patterns in _CATEGORY_PATTERNS.items():
            if any(p in text_lower for p in patterns):
                return category
        return "Market"


# ══════════════════════════════════════════════════════════════════
# NEWS FETCHER
# ══════════════════════════════════════════════════════════════════

class NewsAgent:
    """
    Fetches market news from RSS + NewsAPI, analyzes sentiment,
    caches results, provides aggregate Market Mood.
    """

    CACHE_TTL = 600  # 10 minutes
    MAX_ITEMS = 50   # Max news items to keep
    MAX_AGE_HOURS = 24  # Discard news older than this

    # RSS Feeds
    RSS_FEEDS = {
        "Google News": "https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en",
        "ET Markets": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
        "Moneycontrol": "https://www.moneycontrol.com/rss/marketreports.xml",
        "LiveMint": "https://www.livemint.com/rss/markets",
    }

    GOOGLE_QUERIES = [
        "NIFTY OR SENSEX market today",
        "NSE BSE India stock market",
        "RBI monetary policy India",
    ]

    def __init__(self):
        self._sentiment = SentimentEngine()
        self._cache: List[NewsItem] = []
        self._cache_ts: float = 0.0
        self._newsapi_key = os.getenv("NEWSAPI_KEY", "")
        self._seen_urls: set = set()  # deduplicate
        logger.info(f"NewsAgent initialized | VADER={'✓' if _VADER_AVAILABLE else '✗'} | "
                    f"NewsAPI={'✓' if self._newsapi_key else '✗ (set NEWSAPI_KEY env)'}")

    # ── Public API ──

    def get_news(self, force_refresh: bool = False) -> Dict:
        """
        Returns cached news + aggregate mood. Refreshes if cache expired.
        """
        now = time.time()
        if force_refresh or (now - self._cache_ts > self.CACHE_TTL) or not self._cache:
            self._refresh()

        items = [n.to_dict() for n in self._cache[:self.MAX_ITEMS]]
        mood = self._calculate_mood()

        return {
            "news": items,
            "mood": mood,
            "total": len(items),
            "last_refresh": datetime.fromtimestamp(self._cache_ts).strftime("%H:%M:%S"),
            "sources_active": self._count_sources(),
        }

    def get_mood_score(self) -> Tuple[float, str]:
        """
        Returns (score, label) for integration with confidence calculator.
        score: -1.0 to +1.0
        label: BULLISH / BEARISH / NEUTRAL
        """
        if not self._cache:
            return 0.0, "NEUTRAL"
        mood = self._calculate_mood()
        return mood["score"], mood["label"]

    def get_high_impact_news(self) -> List[NewsItem]:
        """Returns only HIGH impact news items (for Telegram alerts)."""
        return [n for n in self._cache if n.impact == "HIGH"]

    # ── Refresh pipeline ──

    def _refresh(self):
        """Fetch from all sources, deduplicate, score, sort."""
        logger.info("NewsAgent refreshing...")
        all_items: List[NewsItem] = []
        old_urls = set(n.url for n in self._cache)

        # 1. RSS feeds
        for name, url_template in self.RSS_FEEDS.items():
            try:
                if "{query}" in url_template:
                    for q in self.GOOGLE_QUERIES:
                        url = url_template.format(query=quote_plus(q))
                        items = self._fetch_rss(url, name)
                        all_items.extend(items)
                else:
                    items = self._fetch_rss(url_template, name)
                    all_items.extend(items)
            except Exception as e:
                logger.debug(f"RSS fetch error ({name}): {e}")

        # 2. NewsAPI (if key available)
        if self._newsapi_key:
            try:
                items = self._fetch_newsapi()
                all_items.extend(items)
            except Exception as e:
                logger.debug(f"NewsAPI fetch error: {e}")

        # 3. Deduplicate by URL and title similarity
        deduped = self._deduplicate(all_items)

        # 4. Filter by relevance
        relevant = [n for n in deduped if n.keywords_matched]

        # 5. Sort by timestamp (newest first)
        relevant.sort(key=lambda n: n.published_ts, reverse=True)

        # 6. Trim to max items
        self._cache = relevant[:self.MAX_ITEMS]
        self._cache_ts = time.time()

        # 7. Detect new high-impact items
        new_high_impact = [
            n for n in self._cache
            if n.impact == "HIGH" and n.url not in old_urls
        ]

        n_sources = self._count_sources()
        logger.info(f"NewsAgent refreshed | {len(self._cache)} items | "
                    f"{n_sources} sources | {len(new_high_impact)} new high-impact")

        return new_high_impact  # caller can use for Telegram alerts

    def _fetch_rss(self, url: str, source_name: str) -> List[NewsItem]:
        """Parse an RSS feed and return NewsItems."""
        items = []
        try:
            feed = feedparser.parse(url)
            cutoff = time.time() - (self.MAX_AGE_HOURS * 3600)

            for entry in feed.entries[:30]:  # limit per feed
                # Parse published date
                pub_ts = self._parse_date(entry)
                if pub_ts < cutoff:
                    continue

                title = self._clean_text(entry.get('title', ''))
                if not title:
                    continue

                link = entry.get('link', '')

                # Check relevance
                keywords_matched = self._check_relevance(title)

                # Sentiment
                score, label = self._sentiment.analyze(title)
                impact = self._sentiment.detect_impact(title, score)
                category = self._sentiment.detect_category(title)

                pub_str = datetime.fromtimestamp(pub_ts, tz=timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M")

                items.append(NewsItem(
                    title=title,
                    source=source_name,
                    url=link,
                    published=pub_str,
                    published_ts=pub_ts,
                    sentiment=label,
                    sentiment_score=score,
                    impact=impact,
                    keywords_matched=keywords_matched,
                    category=category,
                ))
        except Exception as e:
            logger.debug(f"RSS parse error ({source_name}): {e}")
        return items

    def _fetch_newsapi(self) -> List[NewsItem]:
        """Fetch from NewsAPI.org free tier."""
        items = []
        url = "https://newsapi.org/v2/everything"
        params = {
            "q": "(NIFTY OR SENSEX OR NSE OR BSE) AND (market OR stock OR trading)",
            "language": "en",
            "sortBy": "publishedAt",
            "pageSize": 20,
            "apiKey": self._newsapi_key,
        }
        resp = requests.get(url, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        cutoff = time.time() - (self.MAX_AGE_HOURS * 3600)

        for article in data.get("articles", []):
            title = self._clean_text(article.get("title", ""))
            if not title:
                continue

            # Parse date
            pub_str = article.get("publishedAt", "")
            try:
                pub_dt = datetime.fromisoformat(pub_str.replace("Z", "+00:00"))
                pub_ts = pub_dt.timestamp()
            except:
                pub_ts = time.time()

            if pub_ts < cutoff:
                continue

            keywords_matched = self._check_relevance(title)
            source_name = article.get("source", {}).get("name", "NewsAPI")

            score, label = self._sentiment.analyze(title)
            impact = self._sentiment.detect_impact(title, score)
            category = self._sentiment.detect_category(title)

            ist = timezone(timedelta(hours=5, minutes=30))
            pub_display = datetime.fromtimestamp(pub_ts, tz=ist).strftime("%Y-%m-%d %H:%M")

            items.append(NewsItem(
                title=title,
                source=source_name,
                url=article.get("url", ""),
                published=pub_display,
                published_ts=pub_ts,
                sentiment=label,
                sentiment_score=score,
                impact=impact,
                keywords_matched=keywords_matched,
                category=category,
            ))
        return items

    # ── Helpers ──

    def _check_relevance(self, text: str) -> List[str]:
        """Check if text contains market-relevant keywords."""
        text_lower = text.lower()
        return [kw for kw in _MARKET_KEYWORDS if kw in text_lower]

    def _deduplicate(self, items: List[NewsItem]) -> List[NewsItem]:
        """Remove duplicate news by URL and similar titles."""
        seen_urls = set()
        seen_titles = set()
        unique = []

        for item in items:
            if item.url in seen_urls:
                continue

            # Normalize title for similarity check
            norm_title = re.sub(r'[^a-z0-9\s]', '', item.title.lower()).strip()
            title_key = norm_title[:60]  # First 60 chars as key

            if title_key in seen_titles:
                continue

            seen_urls.add(item.url)
            seen_titles.add(title_key)
            unique.append(item)

        return unique

    def _clean_text(self, text: str) -> str:
        """Clean HTML entities and extra whitespace from text."""
        text = html.unescape(text)
        text = re.sub(r'<[^>]+>', '', text)  # strip HTML tags
        text = re.sub(r'\s+', ' ', text).strip()
        return text

    def _parse_date(self, entry) -> float:
        """Parse RSS entry date to epoch timestamp."""
        if hasattr(entry, 'published_parsed') and entry.published_parsed:
            try:
                import calendar
                return calendar.timegm(entry.published_parsed)
            except:
                pass
        if hasattr(entry, 'updated_parsed') and entry.updated_parsed:
            try:
                import calendar
                return calendar.timegm(entry.updated_parsed)
            except:
                pass
        return time.time()  # fallback to now

    def _calculate_mood(self) -> Dict:
        """
        Aggregate sentiment across all cached news.
        Recency-weighted: newer news has higher weight.
        """
        if not self._cache:
            return {"score": 0.0, "label": "NEUTRAL", "bullish_pct": 0,
                    "bearish_pct": 0, "neutral_pct": 0, "high_impact_count": 0}

        now = time.time()
        weighted_sum = 0.0
        weight_total = 0.0
        bullish = bearish = neutral = 0
        high_impact = 0

        for item in self._cache:
            # Recency weight: 1.0 for just posted, decays to 0.2 over 24h
            age_hours = (now - item.published_ts) / 3600
            recency_weight = max(0.2, 1.0 - (age_hours / self.MAX_AGE_HOURS) * 0.8)

            # Impact weight: HIGH=2x, MEDIUM=1.5x, LOW=1x
            impact_weight = {"HIGH": 2.0, "MEDIUM": 1.5, "LOW": 1.0}.get(item.impact, 1.0)

            weight = recency_weight * impact_weight
            weighted_sum += item.sentiment_score * weight
            weight_total += weight

            if item.sentiment == "BULLISH":
                bullish += 1
            elif item.sentiment == "BEARISH":
                bearish += 1
            else:
                neutral += 1

            if item.impact == "HIGH":
                high_impact += 1

        total = len(self._cache)
        mood_score = weighted_sum / weight_total if weight_total > 0 else 0.0
        mood_score = max(-1.0, min(1.0, mood_score))

        if mood_score >= 0.15:
            mood_label = "BULLISH"
        elif mood_score <= -0.15:
            mood_label = "BEARISH"
        else:
            mood_label = "NEUTRAL"

        return {
            "score": round(mood_score, 3),
            "label": mood_label,
            "bullish_pct": round(bullish / total * 100) if total else 0,
            "bearish_pct": round(bearish / total * 100) if total else 0,
            "neutral_pct": round(neutral / total * 100) if total else 0,
            "high_impact_count": high_impact,
        }

    def _count_sources(self) -> int:
        """Count unique sources in cache."""
        return len(set(n.source for n in self._cache))


# ══════════════════════════════════════════════════════════════════
# MODULE-LEVEL SINGLETON
# ══════════════════════════════════════════════════════════════════

_agent: Optional[NewsAgent] = None

def get_news_agent() -> NewsAgent:
    """Get or create the singleton NewsAgent."""
    global _agent
    if _agent is None:
        _agent = NewsAgent()
    return _agent

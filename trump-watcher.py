#!/usr/bin/env python3
"""
trump-watcher.py — Background Trump market signal watcher for Stockpot dashboard
Polls Bloomberg, NBC, Axios, The Hill + NewsAPI every 5 minutes and fires
macOS native notifications for new Trump market-relevant signals.
Runs independently of the browser — works when the dashboard is closed.

Usage:
  python3 trump-watcher.py             # run in foreground (Ctrl+C to stop)
  launchctl list | grep trumpwatcher   # check if background service is running
  tail -f ~/stockpot-dashboard/trump-watcher.log  # live log

Auto-start: ~/Library/LaunchAgents/com.danteagnew.trumpwatcher.plist
"""

import time
import subprocess
import urllib.request
import urllib.parse
import json
import re
import hashlib
import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime

# ── CONFIG ────────────────────────────────────────────────────────────────────
POLL_INTERVAL = 300  # seconds (5 min)
SEEN_FILE     = os.path.expanduser('~/.trump_watcher_seen.json')
LOG_FILE      = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'trump-watcher.log')
CONFIG_JS     = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.js')

# RSS feeds — direct fetch (no CORS issues in Python)
# These update within 2-5 min of publication and require no API keys
RSS_FEEDS = [
    ('Bloomberg Markets',  'https://feeds.bloomberg.com/markets/news.rss'),
    ('Bloomberg Politics', 'https://feeds.bloomberg.com/politics/news.rss'),
    ('NBC Politics',       'https://feeds.nbcnews.com/nbcnews/public/politics'),
    ('Axios',              'https://api.axios.com/feed/'),
    ('The Hill',           'https://thehill.com/news/feed/'),
    ('MarketWatch',        'https://feeds.content.dowjones.io/public/rss/mw_topstories'),
]

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
    'Accept':     'application/rss+xml, application/xml, text/xml, */*',
}

# ── KEYWORD FILTER ────────────────────────────────────────────────────────────
MARKET_RE = re.compile(
    r'tariff|trade|tax|econom|market|stock|rate|deal|sanction|ban|embargo|'
    r'china|import|export|billion|trillion|energy|oil|pharma|defense|manufactur|'
    r'crypto|bitcoin|federal reserve|interest rate|gdp|inflation|wall street|nasdaq|s&p',
    re.IGNORECASE
)

COMPANY_MAP = {
    'apple': 'AAPL',           'iphone': 'AAPL',
    'amazon': 'AMZN',          'aws': 'AMZN',
    'microsoft': 'MSFT',
    'google': 'GOOGL',         'alphabet': 'GOOGL',    'youtube': 'GOOGL',
    'meta': 'META',            'facebook': 'META',      'instagram': 'META',
    'tesla': 'TSLA',           'elon musk': 'TSLA',
    'nvidia': 'NVDA',
    'intel': 'INTC',
    'broadcom': 'AVGO',
    'eli lilly': 'LLY',        'lilly': 'LLY',         'ozempic': 'LLY',
    'lumentum': 'LITE',
    'micron': 'MU',
    'palantir': 'PLTR',
    'crowdstrike': 'CRWD',
    'vistra': 'VST',
    'take-two': 'TTWO',        'rockstar': 'TTWO',     'gta': 'TTWO',
    'ibm': 'IBM',
    'exxon': 'XOM',            'exxonmobil': 'XOM',
    'chevron': 'CVX',
    'occidental': 'OXY',       'conocophillips': 'COP',
    'halliburton': 'HAL',
    'lockheed': 'LMT',         'lockheed martin': 'LMT',
    'raytheon': 'RTX',         'northrop': 'NOC',
    'boeing': 'BA',            'general dynamics': 'GD',
    'us steel': 'X',           'u.s. steel': 'X',
    'cleveland-cliffs': 'CLF',
    'nucor': 'NUE',
    'pfizer': 'PFE',           'merck': 'MRK',
    'johnson': 'JNJ',          'abbvie': 'ABBV',       'amgen': 'AMGN',
    'jpmorgan': 'JPM',         'jp morgan': 'JPM',
    'goldman sachs': 'GS',     'bank of america': 'BAC',
    'citigroup': 'C',          'wells fargo': 'WFC',   'morgan stanley': 'MS',
    'walmart': 'WMT',          'nike': 'NKE',          'costco': 'COST',
    'coinbase': 'COIN',        'bitcoin': 'COIN',
    'taiwan semiconductor': 'TSM', 'tsmc': 'TSM',      'asml': 'ASML',
    'ford': 'F',               'general motors': 'GM', 'stellantis': 'STLA',
    'delta': 'DAL',            'united airlines': 'UAL',
    'american airlines': 'AAL','southwest': 'LUV',
    'alibaba': 'BABA',         'tiktok': 'BIDU',
    'netflix': 'NFLX',         'disney': 'DIS',
    'truth social': 'DJT',     'trump media': 'DJT',
    'qualcomm': 'QCOM',        'amd': 'AMD',
    'verizon': 'VZ',           'at&t': 'T',
}

# Your holdings — get HELD marker in notifications
PORTFOLIO = {'AVGO','CRWD','IBM','LLY','LITE','MU','MSFT','PLTR','QQQM','TTWO','TSLA','VOO','VST'}


# ── HELPERS ───────────────────────────────────────────────────────────────────

def log(msg):
    ts   = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f'[{ts}] {msg}'
    print(line, flush=True)
    try:
        with open(LOG_FILE, 'a') as f:
            f.write(line + '\n')
    except Exception:
        pass


def load_seen():
    try:
        with open(SEEN_FILE) as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_seen(seen):
    try:
        with open(SEEN_FILE, 'w') as f:
            json.dump(list(seen)[-1000:], f)
    except Exception as e:
        log(f'save_seen error: {e}')


def strip_html(text):
    return re.sub(r'<[^>]+>', ' ', text or '').strip()


def sig_hash(text):
    return hashlib.md5(text[:80].encode('utf-8', errors='replace')).hexdigest()


def extract_tickers(text):
    lower = text.lower()
    found = set()
    for name, ticker in COMPANY_MAP.items():
        if name in lower:
            found.add(ticker)
    for m in re.finditer(r'\$([A-Z]{1,5})\b', text):
        found.add(m.group(1))
    return sorted(found)


def load_newsapi_key():
    try:
        with open(CONFIG_JS) as f:
            content = f.read()
        m = re.search(r"NEWSAPI_KEY\s*=\s*['\"]([^'\"]{8,})['\"]", content)
        return m.group(1) if m else ''
    except Exception:
        return ''


def http_get_json(url, timeout=15):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def http_get_bytes(url, timeout=15):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def macos_notify(title, body, subtitle='Stockpot · Trump Tracker'):
    def esc(s):
        return (s or '').replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ')
    script = f'display notification "{esc(body[:180])}" with title "{esc(title)}" subtitle "{esc(subtitle)}"'
    try:
        subprocess.run(['osascript', '-e', script], capture_output=True, timeout=5)
    except Exception as e:
        log(f'osascript error: {e}')


# ── RSS PARSER ────────────────────────────────────────────────────────────────

def parse_rss_items(xml_bytes):
    """Return list of {title, description, link, pubDate} from RSS/Atom XML."""
    items = []
    try:
        root = ET.fromstring(xml_bytes)
        # Handle both RSS 2.0 and Atom
        ns = {'atom': 'http://www.w3.org/2005/Atom'}

        # RSS 2.0
        for item in root.findall('.//item'):
            title = strip_html(item.findtext('title') or '')
            desc  = strip_html(item.findtext('description') or '')
            link  = item.findtext('link') or ''
            pub   = item.findtext('pubDate') or ''
            items.append({'title': title, 'description': desc, 'link': link, 'pubDate': pub})

        # Atom
        if not items:
            for entry in root.findall('.//atom:entry', ns):
                title = strip_html(entry.findtext('atom:title', namespaces=ns) or '')
                desc  = strip_html(entry.findtext('atom:summary', namespaces=ns) or
                                   entry.findtext('atom:content', namespaces=ns) or '')
                link_el = entry.find('atom:link', ns)
                link = (link_el.get('href', '') if link_el is not None else '')
                pub  = entry.findtext('atom:published', namespaces=ns) or ''
                items.append({'title': title, 'description': desc, 'link': link, 'pubDate': pub})
    except Exception as e:
        log(f'RSS parse error: {e}')
    return items


# ── SOURCES ───────────────────────────────────────────────────────────────────

def fetch_rss_signals(seen, first_run):
    new_signals = []
    for name, url in RSS_FEEDS:
        try:
            xml_bytes = http_get_bytes(url)
            items = parse_rss_items(xml_bytes)
            for item in items:
                text  = (item['title'] + ' ' + item['description']).strip()
                lower = text.lower()
                # Must mention trump
                if 'trump' not in lower:
                    continue
                # Must be market-relevant
                tickers  = extract_tickers(text)
                relevant = tickers or MARKET_RE.search(text)
                if not relevant:
                    continue
                uid = sig_hash(text)
                if uid in seen:
                    continue
                seen.add(uid)
                if not first_run:
                    new_signals.append({
                        'title':   item['title'][:200],
                        'text':    text[:300],
                        'tickers': tickers,
                        'link':    item['link'],
                        'source':  name,
                    })
        except Exception as e:
            log(f'RSS fetch error ({name}): {type(e).__name__}: {str(e)[:80]}')
    return new_signals


def fetch_newsapi_signals(api_key, seen, first_run):
    if not api_key:
        return []
    new_signals = []
    try:
        q   = urllib.parse.quote('"trump" (stock OR tariff OR market OR economy OR trade OR energy)')
        url = f'https://newsapi.org/v2/everything?q={q}&sortBy=publishedAt&pageSize=25&language=en&apiKey={api_key}'
        data = http_get_json(url)
        for a in data.get('articles', []):
            text  = ((a.get('title') or '') + ' ' + (a.get('description') or '')).strip()
            lower = text.lower()
            if 'trump' not in lower:
                continue
            tickers  = extract_tickers(text)
            relevant = tickers or MARKET_RE.search(text)
            if not relevant:
                continue
            uid = sig_hash(text)
            if uid in seen:
                continue
            seen.add(uid)
            if not first_run:
                new_signals.append({
                    'title':   (a.get('title') or '')[:200],
                    'text':    text[:300],
                    'tickers': tickers,
                    'link':    a.get('url', ''),
                    'source':  'NewsAPI',
                })
    except Exception as e:
        log(f'NewsAPI error: {type(e).__name__}: {str(e)[:80]}')
    return new_signals


# ── NOTIFICATION BUILDER ──────────────────────────────────────────────────────

def build_notification(sig):
    held  = [t for t in sig['tickers'] if t in PORTFOLIO]
    other = [t for t in sig['tickers'] if t not in PORTFOLIO]
    parts = []
    if held:
        parts.append('HELD: ' + ' · '.join(held))
    if other:
        parts.append(' · '.join(other[:4]))

    title = '🇺🇸 Trump — ' + ', '.join(parts) if parts else '🇺🇸 Trump market signal'
    body  = sig['title'][:180]
    sub   = f"Stockpot · {sig['source']}"
    return title, body, sub


# ── MAIN LOOP ─────────────────────────────────────────────────────────────────

def main():
    log(f'Trump watcher starting — sources: {len(RSS_FEEDS)} RSS feeds + NewsAPI')
    seen      = load_seen()
    newsapi   = load_newsapi_key()
    first_run = True

    if newsapi:
        log('NewsAPI key found ✓')
    else:
        log('No NewsAPI key in config.js — add window.NEWSAPI_KEY for broader coverage')

    while True:
        rss_new  = fetch_rss_signals(seen, first_run)
        news_new = fetch_newsapi_signals(newsapi, seen, first_run)

        if first_run:
            log(f'Seeded {len(seen)} items — will notify on new ones from now on')
            first_run = False
            save_seen(seen)
        else:
            all_new = rss_new + news_new
            if all_new:
                save_seen(seen)
                held_mentions = [s for s in all_new if any(t in PORTFOLIO for t in s['tickers'])]
                other_signals  = [s for s in all_new if s not in held_mentions]
                log(f'{len(all_new)} new signal(s) — {len(held_mentions)} mention your holdings')

                # Portfolio mentions fire first and always — cap at 5 total notifications
                notif_queue = held_mentions + other_signals
                for sig in notif_queue[:5]:
                    title, body, sub = build_notification(sig)
                    macos_notify(title, body, sub)
                    log(f'  → notified [{sig["source"]}]: {title}')
                    time.sleep(0.5)

                if len(all_new) > 5:
                    macos_notify(
                        f'🇺🇸 {len(all_new)} Trump market signals',
                        f'Open Stockpot to review all — {len(all_new) - 5} more signals not shown',
                    )
            else:
                log('No new signals')

        time.sleep(POLL_INTERVAL)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        log('Trump watcher stopped by user')
        sys.exit(0)
    except Exception as e:
        log(f'FATAL ERROR: {e}')
        raise

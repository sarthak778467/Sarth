import io
import json
import os
import re
import uuid
import random
import logging
import asyncio
import traceback
import aiohttp
from datetime import datetime, timedelta
from urllib.parse import urlparse, quote as url_quote
from g4f.client import AsyncClient as G4FClient
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder, ContextTypes, MessageHandler,
    CommandHandler, CallbackQueryHandler, filters
)

# --- CONFIG ---
TELEGRAM_TOKEN = "7545064228:AAHYqBGcXGJpK1WUp68-uuLZjMjTiPEPb2o"
OXY_ACCOUNTS = [
    ("Pika1_MhRPr", "Pika=1234pika"),
    ("Pookie_rifmR", "Pookie_12345"),
    ("sarthak_wtBwm", "sarthak_wtBwm1"),
]
OXY_IDX = 0
OWNER_IDS = {7214730073, 8003049490}
DB_FILE = "users_db.json"
PARSER_THREADS = 25
GLOBAL_MAX_CONCURRENT = 50
AI_BATCH_SIZE = 200
AI_MAX_CALLS = 3
AI_ENABLED = True
AI_TIMEOUT = 15

# Logging setup
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger("AlephBot")

# ──────────────────────────────────────────────
#  DATABASE (unchanged)
# ──────────────────────────────────────────────
def load_db():
    if not os.path.exists(DB_FILE):
        return {}
    with open(DB_FILE, 'r') as f:
        return json.load(f)

def save_db(db_data):
    with open(DB_FILE, 'w') as f:
        json.dump(db_data, f, indent=2)

def get_user(user_id):
    uid = str(user_id)
    if uid not in db:
        db[uid] = {"banned": False, "uses": 0, "license_expiry": None, "verified": False}
        save_db(db)
    u = db[uid]
    if "license_expiry" not in u:
        u["license_expiry"] = None
    if "verified" not in u:
        u["verified"] = False
    if "credits" in u:
        del u["credits"]
    return u

def is_verified(user_id):
    if int(user_id) in OWNER_IDS:
        return True
    u = get_user(user_id)
    return u.get("verified", False)

def generate_captcha():
    ops = [("+", lambda a, b: a + b), ("-", lambda a, b: a - b), ("×", lambda a, b: a * b)]
    op_sym, op_fn = random.choice(ops)
    if op_sym == "×":
        a, b = random.randint(2, 9), random.randint(2, 9)
    elif op_sym == "-":
        a = random.randint(10, 50)
        b = random.randint(1, a)
    else:
        a, b = random.randint(10, 50), random.randint(10, 50)
    answer = op_fn(a, b)
    wrong1 = answer + random.choice([-3, -2, -1, 1, 2, 3])
    wrong2 = answer + random.choice([-6, -5, -4, 4, 5, 6])
    options = [answer, wrong1, wrong2]
    random.shuffle(options)
    return f"{a} {op_sym} {b}", answer, options

def user_has_license(user_id):
    uid = str(user_id)
    if int(uid) in OWNER_IDS:
        return True
    u = get_user(user_id)
    expiry = u.get("license_expiry")
    if not expiry:
        return False
    return datetime.fromisoformat(expiry) > datetime.now()

def get_license_remaining(user_id):
    uid = str(user_id)
    if int(uid) in OWNER_IDS:
        return "Unlimited (Owner)"
    u = get_user(user_id)
    expiry = u.get("license_expiry")
    if not expiry:
        return None
    exp_dt = datetime.fromisoformat(expiry)
    if exp_dt <= datetime.now():
        return None
    delta = exp_dt - datetime.now()
    days = delta.days
    hours, remainder = divmod(delta.seconds, 3600)
    minutes = remainder // 60
    if days > 0:
        return f"{days}d {hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"

db = load_db()
active_keys = {}
user_states = {}
cancel_flags = {}
captcha_pending = {}

LICENSE_DURATIONS = {
    "1h": ("1 Hour", timedelta(hours=1)),
    "6h": ("6 Hours", timedelta(hours=6)),
    "12h": ("12 Hours", timedelta(hours=12)),
    "1d": ("1 Day", timedelta(days=1)),
    "3d": ("3 Days", timedelta(days=3)),
    "7d": ("7 Days", timedelta(days=7)),
    "14d": ("14 Days", timedelta(days=14)),
    "30d": ("30 Days", timedelta(days=30)),
}

# ──────────────────────────────────────────────
#  VISUAL HELPERS (unchanged)
# ──────────────────────────────────────────────
DIV = "━━━━━━━━━━━━━━━━━━━━━━━━━"

def pbar(done, total, width=14):
    filled = int(width * done / total) if total else 0
    bar = "▓" * filled + "░" * (width - filled)
    pct = int(100 * done / total) if total else 0
    return f"`[{bar}]` *{pct}%*"

def esc(text):
    for ch in r'_*[]()~`>#+-=|{}.!':
        text = text.replace(ch, f'\\{ch}')
    return text

def back_kb(target='back_menu'):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("⬅️  Back to Menu", callback_data=target)
    ]])

def stop_kb(uid):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🛑  Stop", callback_data=f'stop_{uid}')
    ]])

def is_cancelled(uid):
    return cancel_flags.get(uid, False)

def main_menu_kb():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🧬  Keyword Maker", callback_data='mode_kw')
    ], [
        InlineKeyboardButton("💣  Dork Generator", callback_data='mode_gen')
    ], [
        InlineKeyboardButton("🌐  Deep Parser", callback_data='mode_parse')
    ], [
        InlineKeyboardButton("🪪  My License", callback_data='show_license')
    ], [
        InlineKeyboardButton("📖  Help", callback_data='show_help')
    ]])

COUNT_OPTIONS = [50, 100, 250, 500, 1000]

def count_kb(prefix):
    rows = []
    row = []
    for c in COUNT_OPTIONS:
        row.append(InlineKeyboardButton(str(c), callback_data=f"{prefix}_{c}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("✏️  Custom Number", callback_data=f"{prefix}_custom")])
    return rows

def extract_brand(site_input):
    site_input = site_input.strip().lower()
    if '/' in site_input or '.' in site_input:
        if not site_input.startswith('http'):
            site_input = 'https://' + site_input
        try:
            host = urlparse(site_input).hostname or site_input
        except Exception:
            host = site_input
        parts = host.replace('www.', '').split('.')
        return parts[0] if parts else site_input
    return site_input

# ──────────────────────────────────────────────
#  OXYLABS ROUND-ROBIN (auto-disables 401 accounts)
# ──────────────────────────────────────────────
disabled_oxy_accounts = set()

def get_oxy_auth():
    global OXY_IDX
    active = [(i, u, p) for i, (u, p) in enumerate(OXY_ACCOUNTS) if i not in disabled_oxy_accounts]
    if not active:
        logger.error("ALL Oxylabs accounts disabled! Re-enabling all.")
        disabled_oxy_accounts.clear()
        active = [(i, u, p) for i, (u, p) in enumerate(OXY_ACCOUNTS)]
    idx = OXY_IDX % len(active)
    OXY_IDX += 1
    _, user, passwd = active[idx]
    return aiohttp.BasicAuth(user, passwd), user

def disable_oxy_account(username):
    for i, (u, p) in enumerate(OXY_ACCOUNTS):
        if u == username:
            if i not in disabled_oxy_accounts:
                disabled_oxy_accounts.add(i)
                logger.warning("DISABLED Oxylabs account: %s (401 unauthorized)", username)
            return

OXY_API = "https://realtime.oxylabs.io/v1/queries"

# ──────────────────────────────────────────────
#  STOP WORDS, JUNK TERMS, etc. (unchanged)
# ──────────────────────────────────────────────
STOP_WORDS = {
    "the", "and", "for", "with", "from", "how", "what", "this", "that", "are",
    "was", "has", "have", "not", "but", "can", "all", "its", "you", "your",
    "will", "been", "would", "could", "should", "also", "more", "about", "than",
    "into", "over", "just", "like", "when", "where", "which", "their", "there",
    "then", "these", "those", "them", "they", "some", "very", "only", "most",
    "such", "each", "other", "between", "after", "before", "during", "while",
    "both", "same", "own", "our", "out", "off", "any", "few", "many", "much",
    "may", "might", "here", "who", "whom", "why", "does", "did", "had", "his",
    "her", "him", "she", "per", "via", "etc", "use", "used", "using", "new",
    "one", "two", "get", "got", "see", "now", "way", "let", "say", "top",
}

UHQ_PROBLEMS = [
    "login", "login error", "login issue", "login problem", "login failed",
    "password reset", "password error", "forgot password", "change password",
    "account locked", "account hacked", "account recovery", "account banned",
    "account suspended", "account verification", "account not working",
    "signup error", "register error", "sign in error", "sign in problem",
    "payment failed", "payment error", "billing issue", "subscription error",
    "not loading", "not working", "crash", "error code", "server error",
    "connection error", "timeout error", "404 error", "403 error", "500 error",
    "access denied", "blocked", "banned", "suspended", "restricted",
    "data breach", "data leak", "database dump", "credential leak",
    "config exposed", "api key leak", "admin panel exposed", "backup exposed",
    "vulnerability", "exploit", "injection", "bypass", "security flaw",
    "proxy", "vpn issue", "ssl error", "certificate error", "dns error",
    "email not working", "email error", "smtp error", "notification error",
    "download error", "upload failed", "sync error", "update failed",
    "premium crack", "free premium", "premium hack", "generator",
    "checker", "config", "combo", "dump", "leak", "breach",
]

UHQ_PLATFORMS = [
    "android", "iphone", "ios", "mobile", "desktop", "windows", "mac",
    "linux", "chrome", "firefox", "safari", "edge", "browser",
    "app", "web", "pc", "tablet", "ipad", "samsung", "pixel",
    "smart tv", "roku", "firestick", "xbox", "playstation",
]

UHQ_YEARS = ["2024", "2025", "2026"]

KW_SUFFIXES = [
    "login", "account", "password", "email", "database", "users",
    "combo", "premium", "free", "cracked", "config", "checker",
    "generator", "hack", "dump", "leak", "breach", "exploit",
    "admin", "panel", "dashboard", "signup", "register",
    "reset", "forgot", "recovery", "subscription", "membership",
    "order", "payment", "billing", "customer", "profile",
    "cart", "checkout", "shop", "store", "buy",
    "news", "article", "gallery", "event", "forum",
    "blog", "review", "category", "product", "catalog",
    "listing", "search", "archive", "portal", "index",
    "wordpress", "joomla", "drupal", "magento", "prestashop",
    "opencart", "phpmyadmin", "cpanel", "plesk", "webmail",
    "br", "tr", "id", "ru", "cn",
    "in", "mx", "ar", "th", "vn",
    "pk", "bd", "ng", "ke", "za",
]

KW_PREFIXES = [
    "free", "buy", "get", "crack", "hack", "dump",
    "site", "inurl", "sql",
]

KW_MODIFIERS = [
    "error code", "not working", "not loading", "not connecting", "failed",
    "black screen", "login issue", "update problem", "fix", "how to fix",
    "keeps crashing", "keeps buffering", "won't open", "won't load", "stuck",
    "something went wrong", "try again", "error", "issue", "problem",
    "price", "cost", "plans", "subscription", "basic plan", "premium plan",
    "family plan", "extra member fee", "cost per month", "pricing",
    "plan comparison", "cheapest plan", "student plan", "annual plan",
    "login", "sign in problem", "account locked", "change payment method",
    "cancel subscription", "refund", "billing issue", "account suspended",
    "forgot password", "reset password", "change email", "update payment",
    "account hacked", "account recovery", "verify account", "delete account",
    "review", "scam", "legit", "worth it", "alternatives",
    "vs", "comparison", "reddit", "review 2025", "review 2026",
    "singapore", "india", "usa", "malaysia", "canada", "uk",
    "australia", "philippines", "indonesia", "brazil", "mexico",
    "germany", "france", "japan", "south korea", "thailand",
    "nigeria", "kenya", "south africa", "egypt", "turkey",
    "smart tv", "iphone", "android", "windows", "mac", "firestick",
    "roku", "chromecast", "xbox", "playstation", "samsung tv", "lg tv",
    "login", "account", "password", "email", "database",
    "combo", "premium", "config", "admin", "panel", "dashboard",
    "signup", "register", "payment", "billing", "customer", "profile",
]

JUNK_TERMS = {
    "homepage", "logo", "png", "svg", "icon", "wallpaper", "background",
    "careers", "jobs", "hiring", "internship", "salary", "glassdoor",
    "wikipedia", "wiki", "stock", "stock price", "market cap", "investor",
    "ipo", "earnings", "revenue", "net worth", "ceo", "founder",
    "download free", "crack", "keygen", "torrent", "mod apk", "pirate",
    "meme", "gif", "tiktok", "youtube", "trailer", "soundtrack",
    "address", "headquarters", "phone number", "contact us",
    "history", "founded", "about us", "mission statement",
}

INTENT_PHRASES = {
    "error", "not working", "not loading", "not connecting", "failed",
    "black screen", "fix", "how to fix", "issue", "problem", "crash",
    "buffer", "won't", "stuck", "something went wrong", "try again",
    "price", "cost", "plan", "subscription", "pricing", "fee",
    "cheap", "per month", "annual",
    "login", "sign in", "account", "locked", "hacked", "recovery",
    "reset", "password", "forgot", "verify", "verification", "suspended",
    "cancel", "refund", "billing", "payment", "change email",
    "update", "delete account",
    "review", "scam", "legit", "worth it", "alternative", "vs",
    "comparison", "reddit", "complaint",
    "combo", "config", "dump", "leak", "breach", "exploit",
    "database", "admin", "panel", "dashboard", "phpmyadmin", "cpanel",
    "register", "signup", "checkout", "cart", "order",
}

SUGGEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    )
}

# BLACKLISTED_DOMAINS is kept but NOT used in the parser anymore
BLACKLISTED_DOMAINS = {
    "google.com", "google.co.uk", "google.ca", "google.com.au", "google.de",
    "google.fr", "google.es", "google.it", "google.co.in", "google.co.jp",
    "google.com.br", "google.ru", "google.pl", "google.nl",
    "googleapis.com", "googleusercontent.com", "gstatic.com",
    "youtube.com", "youtu.be",
    "facebook.com", "fb.com", "instagram.com", "twitter.com", "x.com",
    "tiktok.com", "linkedin.com", "pinterest.com", "reddit.com",
    "snapchat.com", "tumblr.com", "threads.net", "whatsapp.com",
    "amazon.com", "amazon.co.uk", "amazon.de", "amazon.fr", "amazon.ca",
    "amazon.co.jp", "amazon.in", "amazon.com.au", "amazon.es", "amazon.it",
    "ebay.com", "ebay.co.uk", "ebay.de",
    "apple.com", "icloud.com", "microsoft.com", "live.com", "outlook.com",
    "office.com", "bing.com", "msn.com", "windows.com",
    "netflix.com", "hulu.com", "disneyplus.com", "disney.com",
    "hbomax.com", "max.com", "peacocktv.com", "paramountplus.com",
    "primevideo.com", "crunchyroll.com", "spotify.com",
    "wikipedia.org", "wikimedia.org", "wiktionary.org",
    "yahoo.com", "yahoo.co.jp",
    "paypal.com", "stripe.com", "visa.com", "mastercard.com",
    "chase.com", "bankofamerica.com", "wellsfargo.com", "citi.com",
    "github.com", "gitlab.com", "bitbucket.org", "stackoverflow.com",
    "stackexchange.com", "npmjs.com", "pypi.org",
    "cloudflare.com", "akamai.com", "fastly.com",
    "aws.amazon.com", "azure.microsoft.com", "cloud.google.com",
    "archive.org", "web.archive.org",
    "quora.com", "medium.com", "substack.com", "blogger.com",
    "wordpress.com", "wordpress.org", "wix.com", "squarespace.com",
    "godaddy.com", "namecheap.com",
    "nytimes.com", "bbc.com", "bbc.co.uk", "cnn.com", "foxnews.com",
    "washingtonpost.com", "theguardian.com", "reuters.com",
    "forbes.com", "bloomberg.com", "wsj.com", "cnbc.com",
    "t.me", "telegram.org", "discord.com", "discord.gg",
    "zoom.us", "teams.microsoft.com", "slack.com",
    "twitch.tv", "vimeo.com", "dailymotion.com",
    "dropbox.com", "drive.google.com", "onedrive.live.com",
    "adobe.com", "canva.com", "figma.com",
    "w3schools.com", "developer.mozilla.org", "docs.python.org",
    "play.google.com", "apps.apple.com", "chrome.google.com",
    "trustpilot.com", "yelp.com", "tripadvisor.com",
    "imdb.com", "rottentomatoes.com",
    "indeed.com", "glassdoor.com", "monster.com",
    "walmart.com", "target.com", "bestbuy.com", "costco.com",
    "aliexpress.com", "alibaba.com", "wish.com", "etsy.com",
    "craigslist.org", "zillow.com", "realtor.com",
    "booking.com", "airbnb.com", "expedia.com", "hotels.com",
    "uber.com", "lyft.com", "doordash.com", "grubhub.com",
    "support.google.com", "help.netflix.com", "support.apple.com",
}

def _is_blacklisted_url(url):
    # This function is kept but NOT called from the parser anymore
    try:
        host = urlparse(url).hostname
        if not host:
            return True
        host = host.lower().lstrip("www.")
        if host in BLACKLISTED_DOMAINS:
            return True
        for bd in BLACKLISTED_DOMAINS:
            if host.endswith("." + bd):
                return True
        return False
    except Exception:
        return True

# ──────────────────────────────────────────────
#  SUGGEST ENGINES (unchanged)
# ──────────────────────────────────────────────
async def _fetch_google_suggest(session, query):
    try:
        params = {"client": "chrome", "q": query}
        async with session.get(
            "https://suggestqueries.google.com/complete/search",
            params=params, headers=SUGGEST_HEADERS,
            timeout=aiohttp.ClientTimeout(total=8)
        ) as r:
            if r.status != 200:
                return []
            text = await r.text()
            try:
                data = json.loads(text)
                if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list):
                    return [s.strip().lower() for s in data[1] if isinstance(s, str)]
            except json.JSONDecodeError:
                pass
            match = re.search(r'\((\[.+\])\)', text)
            if match:
                data = json.loads(match.group(1))
                if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list):
                    out = []
                    for item in data[1]:
                        if isinstance(item, list) and len(item) >= 1 and isinstance(item[0], str):
                            out.append(item[0].strip().lower())
                        elif isinstance(item, str):
                            out.append(item.strip().lower())
                    return out
            return []
    except Exception:
        return []

async def _fetch_bing_suggest(session, query):
    try:
        url = f"https://api.bing.com/osjson.aspx?query={url_quote(query)}"
        async with session.get(url, headers=SUGGEST_HEADERS, timeout=aiohttp.ClientTimeout(total=8)) as r:
            if r.status != 200:
                return []
            data = await r.json(content_type=None)
            if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list):
                return [s.strip().lower() for s in data[1] if isinstance(s, str)]
            return []
    except Exception:
        return []

async def _fetch_ddg_suggest(session, query):
    try:
        url = f"https://duckduckgo.com/ac/?q={url_quote(query)}"
        async with session.get(url, headers=SUGGEST_HEADERS, timeout=aiohttp.ClientTimeout(total=8)) as r:
            if r.status != 200:
                return []
            data = await r.json(content_type=None)
            if isinstance(data, list):
                return [item.get("phrase", "").strip().lower() for item in data
                        if isinstance(item, dict) and item.get("phrase")]
            return []
    except Exception:
        return []

async def _fetch_yahoo_suggest(session, query):
    try:
        url = f"https://search.yahoo.com/sugg/gossip/gossip-us-ura/?command={url_quote(query)}&output=json"
        async with session.get(url, headers=SUGGEST_HEADERS, timeout=aiohttp.ClientTimeout(total=8)) as r:
            if r.status != 200:
                return []
            data = await r.json(content_type=None)
            if isinstance(data, dict):
                results = data.get("gossip", {}).get("results", [])
                return [item.get("key", "").strip().lower() for item in results
                        if isinstance(item, dict) and item.get("key")]
            return []
    except Exception:
        return []

async def _fetch_brave_suggest(session, query):
    try:
        url = f"https://search.brave.com/api/suggest?q={url_quote(query)}"
        async with session.get(url, headers=SUGGEST_HEADERS, timeout=aiohttp.ClientTimeout(total=8)) as r:
            if r.status != 200:
                return []
            data = await r.json(content_type=None)
            if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list):
                return [s.strip().lower() for s in data[1] if isinstance(s, str)]
            return []
    except Exception:
        return []

SUGGEST_ENGINES = [
    ("Google", _fetch_google_suggest),
    ("Bing", _fetch_bing_suggest),
    ("DuckDuckGo", _fetch_ddg_suggest),
    ("Yahoo", _fetch_yahoo_suggest),
    ("Brave", _fetch_brave_suggest),
]

def _is_junk(kw, seed):
    kw = kw.strip().lower()
    seed = seed.strip().lower()
    if not kw or kw == seed:
        return True
    parts = kw.split()
    if len(parts) == 2:
        other = parts[1] if parts[0] == seed else (parts[0] if parts[1] == seed else None)
        if other and len(other) == 1:
            return True
    for junk in JUNK_TERMS:
        if junk in kw:
            return True
    has_intent = False
    for phrase in INTENT_PHRASES:
        if phrase in kw:
            has_intent = True
            break
    if not has_intent:
        return True
    return False

async def _scrape_all_engines(session, query):
    tasks = [fetcher(session, query) for _, fetcher in SUGGEST_ENGINES]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    combined = set()
    for r in results:
        if isinstance(r, list):
            combined.update(r)
    return combined

# ──────────────────────────────────────────────
#  AI PROMPTS & HELPERS (unchanged)
# ──────────────────────────────────────────────
AI_PROMPTS = [
    (
        "You are a keyword research expert. Given the brand/site '{brand}', generate {count} unique, "
        "diverse search keywords that people would use on Google related to this brand. "
        "CRITICAL: Every single keyword MUST contain the word '{brand}'. "
        "Include variations like: login pages, account access, data leaks, config files, "
        "admin panels, subdomains, API endpoints, error pages, backup files, user databases, "
        "password resets, alternative sites, tools, scripts, tutorials, and exploits. "
        "Output ONLY the keywords, one per line. No numbering, no explanations, no extra text."
    ),
    (
        "Generate {count} Google search keywords for '{brand}'. "
        "CRITICAL: Every keyword MUST contain the word '{brand}'. "
        "Focus on: exposed files (sql, env, log, bak, cfg), cloud storage leaks (s3, azure, gcs), "
        "open directories, git repos, credential dumps, payment pages, checkout systems, "
        "API keys, tokens, secrets, internal tools, staging servers, debug pages, phpinfo, "
        "wp-admin, cPanel, webmail, database errors, and stack traces. "
        "Output ONLY keywords, one per line. No numbering, no extra text."
    ),
    (
        "You are an OSINT specialist. Generate {count} unique search queries for '{brand}'. "
        "CRITICAL: Every query MUST contain the word '{brand}'. "
        "Cover: employee info, org structure, tech stack, CDN, mail servers, DNS records, "
        "SSL certificates, WHOIS data, social media profiles, job postings with tech details, "
        "conference talks, GitHub repos, npm packages, Docker images, Kubernetes configs, "
        "CI/CD pipelines, monitoring dashboards, status pages, and changelogs. "
        "Output ONLY queries, one per line. No numbering, no extra text."
    ),
    (
        "Generate {count} long-tail search keywords for '{brand}'. "
        "CRITICAL: Every keyword MUST contain the word '{brand}'. "
        "Include: year-specific queries (2024, 2025, 2026), region-specific variations, "
        "competitor comparisons, 'how to' guides, troubleshooting queries, "
        "review and rating searches, pricing queries, feature requests, "
        "integration keywords, migration keywords, and security audit terms. "
        "Output ONLY keywords, one per line. No numbering, no extra text."
    ),
    (
        "Create {count} niche search dork keywords for '{brand}'. "
        "CRITICAL: Every keyword MUST contain the word '{brand}'. "
        "Include: filetype-specific (pdf, xlsx, doc, csv, xml, json), inurl patterns, "
        "intitle patterns, cache/archive queries, site-specific (pastebin, github, "
        "trello, jira, confluence, slack, discord), and deep web references. "
        "Output ONLY raw keywords, one per line. No numbering, no extra text."
    ),
]

g4f_client = G4FClient()

def _clean_ai_line(line):
    line = line.strip()
    line = re.sub(r'^[\d]+[\.\)\-\:\s]+', '', line).strip()
    line = line.strip('*-\u2022\u2013\u2014').strip()
    line = line.lower()
    return line

async def _single_ai_call(brand, brand_lower, prompt_idx, per_call, existing_sample):
    prompt = AI_PROMPTS[prompt_idx].format(brand=brand, count=per_call)
    prompt += "\n\nAvoid duplicating these existing keywords:\n" + "\n".join(existing_sample)
    try:
        response = await asyncio.wait_for(
            g4f_client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
            ),
            timeout=AI_TIMEOUT
        )
        text = response.choices[0].message.content or ""
        results = set()
        rejected = 0
        for line in text.splitlines():
            cleaned = _clean_ai_line(line)
            if not cleaned or len(cleaned) <= 2 or len(cleaned) >= 200 or cleaned.startswith("http"):
                continue
            if brand_lower not in cleaned:
                rejected += 1
                continue
            results.add(cleaned)
        logger.info("AI call %d: +%d keywords, %d rejected for '%s'", prompt_idx, len(results), rejected, brand)
        return results
    except asyncio.TimeoutError:
        logger.warning("AI call %d timed out after %ds for '%s'", prompt_idx, AI_TIMEOUT, brand)
        return set()
    except Exception as e:
        logger.error("AI call %d error: %s", prompt_idx, e)
        return set()

async def ai_expand_keywords(brand, existing_kw, target_count, status_msg):
    if not AI_ENABLED:
        return set()
    brand_lower = brand.lower()
    needed = max(target_count - len(existing_kw), 200)
    num_calls = min(AI_MAX_CALLS, len(AI_PROMPTS))
    per_call = max(needed // num_calls, AI_BATCH_SIZE)
    sample = random.sample(list(existing_kw), min(15, len(existing_kw)))
    tasks = [
        _single_ai_call(brand, brand_lower, i, per_call, sample)
        for i in range(num_calls)
    ]
    results = await asyncio.gather(*tasks)
    new_kw = set()
    for r in results:
        new_kw.update(r)
    logger.info("AI total: +%d keywords from %d parallel calls for '%s'", len(new_kw), num_calls, brand)
    try:
        await status_msg.edit_text(
            f"🧬 *Keyword Maker — Step 3/4*\n{DIV}\n\n"
            f"   🏷️ Brand: `{esc(brand)}`\n"
            f"   🤖 AI done: `{num_calls}` calls\n"
            f"   📝 New from AI: `{len(new_kw)}`\n\n"
            f"{pbar(1, 1)}",
            parse_mode=ParseMode.MARKDOWN_V2)
    except Exception:
        pass
    return new_kw

async def generate_keywords(session, brand, max_count, status_msg, sem, uid=0):
    all_kw = set()
    brand_lower = brand.lower()
    total_steps = 3

    # ── Step 1/3: Multi-engine suggest scraping ──
    if is_cancelled(uid):
        return list(all_kw)

    probes = [brand]
    for m in KW_MODIFIERS:
        probes.append(f"{brand} {m}")
        probes.append(f"{m} {brand}")
    probes = list(dict.fromkeys(probes))

    total_q = len(probes)
    done_q = 0
    last_edit = 0

    try:
        await status_msg.edit_text(
            f"🧬 *Keyword Maker — Step 1/{total_steps}*\n{DIV}\n\n"
            f"   🏷️ Brand: `{esc(brand)}`\n"
            f"   🔍 Scraping 5 engines: `0/{total_q}`\n"
            f"   📝 Keywords: `0`\n\n"
            f"{pbar(0, total_q)}",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=stop_kb(uid))
    except Exception:
        pass

    suggest_session = aiohttp.ClientSession(headers=SUGGEST_HEADERS)
    try:
        scrape_batch = 10
        for i in range(0, total_q, scrape_batch):
            if len(all_kw) >= max_count or is_cancelled(uid):
                break
            batch = probes[i:i + scrape_batch]
            batch_results = await asyncio.gather(
                *[_scrape_all_engines(suggest_session, q) for q in batch],
                return_exceptions=True
            )
            for r in batch_results:
                if isinstance(r, set):
                    for kw in r:
                        if kw and len(kw) > 2 and brand_lower in kw and not _is_junk(kw, brand_lower):
                            all_kw.add(kw)
            done_q += len(batch)
            now = asyncio.get_event_loop().time()
            if now - last_edit > 2 or done_q >= total_q:
                last_edit = now
                try:
                    await status_msg.edit_text(
                        f"🧬 *Keyword Maker — Step 1/{total_steps}*\n{DIV}\n\n"
                        f"   🏷️ Brand: `{esc(brand)}`\n"
                        f"   🔍 Scraping 5 engines: `{done_q}/{total_q}`\n"
                        f"   📝 Keywords: `{len(all_kw)}`\n\n"
                        f"{pbar(done_q, total_q)}",
                        parse_mode=ParseMode.MARKDOWN_V2,
                        reply_markup=stop_kb(uid))
                except Exception:
                    pass
    finally:
        await suggest_session.close()

    logger.info("KW Step1: after suggest scraping got %d keywords for '%s'", len(all_kw), brand)

    # ── Step 2/3: Expansion pass (scrape top results deeper) ──
    if len(all_kw) < max_count and not is_cancelled(uid):
        try:
            await status_msg.edit_text(
                f"🧬 *Keyword Maker — Step 2/{total_steps}*\n{DIV}\n\n"
                f"   🏷️ Brand: `{esc(brand)}`\n"
                f"   🔄 Expanding top keywords\\.\\.\\.\n"
                f"   📝 Keywords: `{len(all_kw)}`\n\n"
                f"{pbar(1, total_steps)}",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=stop_kb(uid))
        except Exception:
            pass

        expand_probes = []
        expand_seen = set()
        intent_deepeners = [
            "error", "fix", "not working", "login", "reset",
            "price", "plan", "review", "cancel", "refund",
            "account", "billing", "scam", "vs", "problem",
        ]
        top_kw = list(all_kw)[:40]
        for kw in top_kw:
            for intent in intent_deepeners:
                if intent not in kw:
                    p = f"{kw} {intent}"
                    if p not in expand_seen:
                        expand_seen.add(p)
                        expand_probes.append(p)
            if len(expand_probes) > max(max_count - len(all_kw), 200) * 2:
                break

        if expand_probes:
            suggest_session = aiohttp.ClientSession(headers=SUGGEST_HEADERS)
            try:
                exp_batch = 15
                done_exp = 0
                total_exp = len(expand_probes)
                for i in range(0, total_exp, exp_batch):
                    if len(all_kw) >= max_count or is_cancelled(uid):
                        break
                    batch = expand_probes[i:i + exp_batch]
                    batch_results = await asyncio.gather(
                        *[_scrape_all_engines(suggest_session, q) for q in batch],
                        return_exceptions=True
                    )
                    for r in batch_results:
                        if isinstance(r, set):
                            for kw in r:
                                if kw and len(kw) > 2 and brand_lower in kw and not _is_junk(kw, brand_lower):
                                    all_kw.add(kw)
                    done_exp += len(batch)
                    if done_exp % 30 == 0 or done_exp >= total_exp:
                        try:
                            await status_msg.edit_text(
                                f"🧬 *Keyword Maker — Step 2/{total_steps}*\n{DIV}\n\n"
                                f"   🏷️ Brand: `{esc(brand)}`\n"
                                f"   🔄 Expanding: `{done_exp}/{total_exp}`\n"
                                f"   📝 Keywords: `{len(all_kw)}`\n\n"
                                f"{pbar(done_exp, total_exp)}",
                                parse_mode=ParseMode.MARKDOWN_V2,
                                reply_markup=stop_kb(uid))
                        except Exception:
                            pass
            finally:
                await suggest_session.close()

        logger.info("KW Step2: after expansion got %d keywords for '%s'", len(all_kw), brand)

    # ── Step 3/3: AI Expansion ──
    if len(all_kw) < max_count and AI_ENABLED and not is_cancelled(uid):
        try:
            await status_msg.edit_text(
                f"🧬 *Keyword Maker — Step 3/{total_steps}*\n{DIV}\n\n"
                f"   🏷️ Brand: `{esc(brand)}`\n"
                f"   🤖 AI expanding keywords\\.\\.\\.\n"
                f"   📝 Keywords: `{len(all_kw)}`\n\n"
                f"{pbar(2, total_steps)}",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=stop_kb(uid))
        except Exception:
            pass
        ai_kw = await ai_expand_keywords(brand, all_kw, max_count, status_msg)
        all_kw.update(ai_kw)
        logger.info("KW Step3: after AI expansion got %d keywords for '%s'", len(all_kw), brand)

    all_kw = {kw for kw in all_kw if brand_lower in kw}
    brand_words = set(brand_lower.split())
    extracted = set()
    for kw in all_kw:
        words = kw.strip().split()
        remaining = [w for w in words if w not in brand_words]
        if not remaining:
            continue
        if len(remaining) <= 2 and all(len(w) > 1 for w in remaining):
            extracted.add(" ".join(remaining))
        elif len(remaining) > 2:
            for i in range(len(remaining) - 1):
                pair = f"{remaining[i]} {remaining[i+1]}"
                if all(len(w) > 1 for w in [remaining[i], remaining[i+1]]):
                    extracted.add(pair)
    logger.info("KW filter: %d total -> %d keywords for '%s'", len(all_kw), len(extracted), brand)
    kw_list = list(extracted)
    random.shuffle(kw_list)
    return kw_list[:max_count]

# ──────────────────────────────────────────────
#  PRESET TEMPLATES (will be loaded from dork_templates.json)
# ──────────────────────────────────────────────
def _load_dork_templates():
    import json as _json
    _dork_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dork_templates.json")
    try:
        with open(_dork_file, "r") as f:
            return _json.load(f)
    except Exception:
        return {"combo": [], "shopping": [], "cc": []}

_DORK_DATA = _load_dork_templates()

PRESET_COMBO = {
    "key": "combo",
    "label": "Site Targeted Combo",
    "icon": "🎯",
    "desc": "12K+ vuln dorks — SQLi, login, config, password dumps",
    "templates": _DORK_DATA.get("combo", []),
}

PRESET_SHOPPING = {
    "key": "shopping",
    "label": "Shopping SQLi",
    "icon": "🛒",
    "desc": "1.4K+ e-commerce dorks — product, cart, order injection",
    "templates": _DORK_DATA.get("shopping", []),
}

PRESET_CC = {
    "key": "cc",
    "label": "CC / Payment SQLi",
    "icon": "💳",
    "desc": "640+ payment dorks — billing, gateway, transaction dumps",
    "templates": _DORK_DATA.get("cc", []),
}

PRESETS = {"combo": PRESET_COMBO, "shopping": PRESET_SHOPPING, "cc": PRESET_CC}

# ──────────────────────────────────────────────
#  CUSTOM BUILDER TEMPLATES (unchanged)
# ──────────────────────────────────────────────
DORK_CATEGORIES = {
    "sensitive": {
        "label": "Sensitive Files", "icon": "📄",
        "templates": [
            'filetype:sql "{kw}"', 'filetype:env "{kw}"',
            'filetype:log "{kw}"', 'filetype:cfg "{kw}"',
            'filetype:bak "{kw}"', 'filetype:old "{kw}"',
            'filetype:txt "{kw}" "password"', 'filetype:csv "{kw}" "email"',
            'filetype:xls "{kw}" "password"', 'filetype:conf "{kw}"',
            'filetype:ini "{kw}"', 'extension:yml "{kw}" "password"',
        ],
    },
    "login": {
        "label": "Login Pages", "icon": "🔐",
        "templates": [
            'inurl:admin/login "{kw}"', 'inurl:admin/login.php "{kw}"',
            'inurl:admin/login.asp "{kw}"', 'inurl:user/login "{kw}"',
            'inurl:signin "{kw}"', 'inurl:wp-login.php "{kw}"',
            'intitle:"admin panel" "{kw}"', 'intitle:"login" inurl:admin "{kw}"',
            'intitle:"dashboard" inurl:login "{kw}"', 'inurl:cpanel "{kw}"',
            'inurl:webmail "{kw}"', 'intitle:"sign in" "{kw}"',
        ],
    },
    "dirs": {
        "label": "Exposed Directories", "icon": "📂",
        "templates": [
            'intitle:"index of" "{kw}"', 'intitle:"index of /" "{kw}"',
            'intitle:"index of" "parent directory" "{kw}"',
            'intitle:"Index of" ".git" "{kw}"',
            'intitle:"index of" "backup" "{kw}"', 'intitle:"index of" ".env" "{kw}"',
            'intitle:"index of" "wp-content" "{kw}"',
            'intitle:"index of" "uploads" "{kw}"',
            'intitle:"index of" "config" "{kw}"',
            'intitle:"index of" "database" "{kw}"',
            'intitle:"index of" "private" "{kw}"',
            'intitle:"index of" "secret" "{kw}"',
        ],
    },
    "db": {
        "label": "Database Leaks", "icon": "🗄",
        "templates": [
            'filetype:sql "insert into" "{kw}"', 'filetype:sql "password" "{kw}"',
            'filetype:sql "CREATE TABLE" "{kw}"', 'intext:"DB_PASSWORD" "{kw}"',
            'intext:"DB_HOST" "{kw}"', 'intext:"mysql_connect" "{kw}"',
            'filetype:env "DB_PASSWORD" "{kw}"', 'filetype:env "DATABASE_URL" "{kw}"',
            'intext:"connectionString" filetype:config "{kw}"',
            'filetype:properties "jdbc" "{kw}"',
            'intext:"pg_connect" "{kw}"', 'filetype:sql "phpMyAdmin" "{kw}"',
        ],
    },
    "cloud": {
        "label": "Cloud Storage", "icon": "☁️",
        "templates": [
            'site:s3.amazonaws.com "{kw}"', 'site:blob.core.windows.net "{kw}"',
            'site:storage.googleapis.com "{kw}"', 'site:firebaseio.com "{kw}"',
            'site:digitaloceanspaces.com "{kw}"', 'inurl:s3.amazonaws.com "{kw}"',
            'inurl:storage.cloud.google.com "{kw}"', 'site:drive.google.com "{kw}"',
            'site:docs.google.com "{kw}"', 'site:amazonaws.com filetype:pdf "{kw}"',
            'site:firebasestorage.googleapis.com "{kw}"',
            'inurl:dropbox.com/s/ "{kw}"',
        ],
    },
    "api": {
        "label": "API Keys & Secrets", "icon": "🔑",
        "templates": [
            'extension:json "api_key" "{kw}"', 'extension:json "apikey" "{kw}"',
            'extension:json "secret" "{kw}"', 'filetype:env "API_KEY" "{kw}"',
            'filetype:env "SECRET_KEY" "{kw}"', 'filetype:env "AWS_ACCESS" "{kw}"',
            'intext:"PRIVATE KEY" filetype:key "{kw}"',
            'filetype:pem "PRIVATE" "{kw}"', 'filetype:ppk "{kw}"',
            'intext:"api_secret" "{kw}"', 'filetype:json "client_secret" "{kw}"',
            'filetype:yaml "apiKey" "{kw}"',
        ],
    },
    "all": {"label": "All Types", "icon": "🌐", "templates": []},
}

SITE_TYPES = {
    "any":  {"label": "Any Site",   "icon": "🌐", "prefix": ""},
    "gov":  {"label": ".gov Sites", "icon": "🏛", "prefix": "site:*.gov "},
    "edu":  {"label": ".edu Sites", "icon": "🎓", "prefix": "site:*.edu "},
    "org":  {"label": ".org Sites", "icon": "🏢", "prefix": "site:*.org "},
    "com":  {"label": ".com Sites", "icon": "💼", "prefix": "site:*.com "},
    "mil":  {"label": ".mil Sites", "icon": "🎖", "prefix": "site:*.mil "},
}

PAGE_PARAMS = {
    "inurl":    {"label": "URL Parameters", "icon": "🔗", "extra": [
        'inurl:php?id= "{kw}"', 'inurl:asp?id= "{kw}"', 'inurl:page= "{kw}"',
        'inurl:cat= "{kw}"', 'inurl:item= "{kw}"', 'inurl:view= "{kw}"',
        'inurl:product= "{kw}"', 'inurl:file= "{kw}"', 'inurl:download= "{kw}"',
        'inurl:action= "{kw}"',
        'inurl:aspx?id= "{kw}"', 'inurl:jsp?id= "{kw}"', 'inurl:cfm?id= "{kw}"',
        'inurl:php?cat= "{kw}"', 'inurl:php?pid= "{kw}"', 'inurl:php?page= "{kw}"',
        'inurl:php?article= "{kw}"', 'inurl:php?news= "{kw}"', 'inurl:php?section= "{kw}"',
        'inurl:php?q= "{kw}"', 'inurl:php?search= "{kw}"', 'inurl:php?type= "{kw}"',
    ]},
    "filetype": {"label": "File Types", "icon": "📎", "extra": [
        'filetype:pdf "{kw}"', 'filetype:doc "{kw}"', 'filetype:docx "{kw}"',
        'filetype:ppt "{kw}"', 'filetype:xlsx "{kw}"', 'filetype:xml "{kw}"',
        'filetype:json "{kw}"', 'filetype:txt "{kw}"',
    ]},
    "intitle":  {"label": "Page Titles", "icon": "📰", "extra": [
        'intitle:"{kw}"', 'intitle:"{kw}" "admin"', 'intitle:"{kw}" "login"',
        'intitle:"{kw}" "dashboard"', 'intitle:"{kw}" "config"',
        'intitle:"{kw}" "error"', 'allintitle:"{kw}" password',
    ]},
    "intext":   {"label": "Page Content", "icon": "📝", "extra": [
        'intext:"{kw}"', 'intext:"{kw}" "password"', 'intext:"{kw}" "username"',
        'intext:"{kw}" "secret"', 'allintext:"{kw}" "confidential"',
        'allintext:"{kw}" "internal"',
    ]},
    "none":     {"label": "No Extra Params", "icon": "➖", "extra": []},
}

# ──────────────────────────────────────────────
#  DORK BUILDING (unchanged)
# ──────────────────────────────────────────────
def build_preset_dorks(keywords, preset_key, max_count):
    preset = PRESETS.get(preset_key)
    if not preset:
        return []
    templates = preset["templates"]
    seen = set()
    all_dorks = []
    for kw in keywords:
        for t in templates:
            dork = t.format(kw=kw)
            if dork not in seen:
                seen.add(dork)
                all_dorks.append(dork)
    if len(all_dorks) > max_count:
        random.shuffle(all_dorks)
        all_dorks = all_dorks[:max_count]
    return all_dorks

def build_custom_dorks(keywords, dork_type, site_type, page_param, max_count):
    templates = []
    if dork_type == "all":
        for key, cat in DORK_CATEGORIES.items():
            if key != "all":
                templates.extend(cat["templates"])
    else:
        templates.extend(DORK_CATEGORIES.get(dork_type, {}).get("templates", []))
    pp = PAGE_PARAMS.get(page_param, {})
    templates.extend(pp.get("extra", []))
    if not templates:
        templates = ['intitle:"index of" "{kw}"', 'filetype:sql "password" "{kw}"', 'inurl:php?id= "{kw}"']
    site_prefix = SITE_TYPES.get(site_type, {}).get("prefix", "")
    seen = set()
    all_dorks = []
    for kw in keywords:
        for t in templates:
            dork = site_prefix + t.format(kw=kw)
            if dork not in seen:
                seen.add(dork)
                all_dorks.append(dork)
    if len(all_dorks) > max_count:
        random.shuffle(all_dorks)
        all_dorks = all_dorks[:max_count]
    return all_dorks

# ──────────────────────────────────────────────
#  GLOBAL QUEUE (unchanged)
# ──────────────────────────────────────────────
class GlobalQueue:
    def __init__(self, max_concurrent):
        self._sem = asyncio.Semaphore(max_concurrent)
        self._waiters = []
        self._lock = asyncio.Lock()
        self.active = 0
        self.max = max_concurrent

    async def _add_waiter(self):
        event = asyncio.Event()
        async with self._lock:
            self._waiters.append(event)
            pos = len(self._waiters)
        return event, pos

    async def _remove_waiter(self, event):
        async with self._lock:
            if event in self._waiters:
                self._waiters.remove(event)

    def get_queue_length(self):
        return len(self._waiters)

    def get_position(self, event):
        try:
            return self._waiters.index(event) + 1
        except ValueError:
            return 0

    class _SlotContext:
        def __init__(self, queue):
            self.queue = queue

        async def __aenter__(self):
            await self.queue._sem.acquire()
            async with self.queue._lock:
                self.queue.active += 1
            return self

        async def __aexit__(self, *args):
            async with self.queue._lock:
                self.queue.active -= 1
                if self.queue._waiters:
                    self.queue._waiters[0].set()
            self.queue._sem.release()

    def slot(self):
        return self._SlotContext(self)

global_queue = GlobalQueue(GLOBAL_MAX_CONCURRENT)

# ──────────────────────────────────────────────
#  PER-USER SEMAPHORES
# ──────────────────────────────────────────────
user_semaphores = {}

def get_semaphore(uid):
    if uid not in user_semaphores:
        user_semaphores[uid] = asyncio.Semaphore(PARSER_THREADS)
    return user_semaphores[uid]

# ──────────────────────────────────────────────
#  GOOGLE PARSER (user sem -> global queue)
#  Retries indefinitely on rate-limit / errors
# ──────────────────────────────────────────────
parse_error_count = 0
parse_error_lock = asyncio.Lock()

async def bump_parse_errors():
    global parse_error_count
    async with parse_error_lock:
        parse_error_count += 1

async def fetch_oxylabs(session, query, sem=None):
    user_sem = sem or asyncio.Semaphore(PARSER_THREADS)
    attempt = 0
    while True:
        try:
            async with user_sem:
                async with global_queue.slot():
                    await asyncio.sleep(0.7)
                    payload = {
                        "source": "google_search", "query": query,
                        "user_agent_type": "desktop_chrome", "parse": True,
                        "start_page": 1, "pages": 6, "limit": 50,
                    }
                    logger.info("PARSER [thread] query: %.100s", query)
                    auth, auth_user = get_oxy_auth()
                    async with session.post(
                        OXY_API, auth=auth,
                        json=payload, timeout=aiohttp.ClientTimeout(total=90),
                    ) as r:
                        body_text = await r.text()
                        if r.status == 401:
                            await bump_parse_errors()
                            disable_oxy_account(auth_user)
                            logger.warning("PARSER 401 unauthorized (account %s disabled): %.80s — retrying", auth_user, query)
                            attempt += 1
                            await asyncio.sleep(0.5)
                            continue
                        if r.status == 429:
                            await bump_parse_errors()
                            delay = 2
                            logger.warning("PARSER rate limited (429) for: %.80s — retry in %ds (attempt %d)", query, delay, attempt + 1)
                            attempt += 1
                            await asyncio.sleep(delay)
                            continue
                        if r.status != 200:
                            await bump_parse_errors()
                            delay = 2
                            logger.warning("PARSER HTTP %d: %.80s — retry in %ds (attempt %d)", r.status, query, delay, attempt + 1)
                            attempt += 1
                            await asyncio.sleep(delay)
                            continue
                        try:
                            data = json.loads(body_text)
                        except json.JSONDecodeError as je:
                            await bump_parse_errors()
                            logger.error("PARSER JSON err: %s — retrying", je)
                            attempt += 1
                            await asyncio.sleep(2)
                            continue
                        urls = []
                        for page in data.get("results", []):
                            content = page.get("content", {})  
                            if not isinstance(content, dict):
                                continue
                            res = content.get("results", {})
                            if not isinstance(res, dict):
                                continue
                            organic = res.get("organic", [])
                            if not isinstance(organic, list):
                                continue
                            for item in organic:
                                if not isinstance(item, dict):
                                    continue
                                u = item.get("url")
                                if u:
                                    urls.append(u)
                        logger.info("PARSER got %d URLs: %.80s", len(urls), query)
                        return urls
        except asyncio.TimeoutError:
            await bump_parse_errors()
            delay = 2
            logger.warning("PARSER timeout: %.80s — retry in %ds (attempt %d)", query, delay, attempt + 1)
            attempt += 1
            await asyncio.sleep(delay)
            continue
        except aiohttp.ClientError as e:
            await bump_parse_errors()
            delay = 2
            logger.warning("PARSER net err: %.80s — %s — retry in %ds (attempt %d)", query, e, delay, attempt + 1)
            attempt += 1
            await asyncio.sleep(delay)
            continue
        except Exception as e:
            await bump_parse_errors()
            logger.error("PARSER err: %.80s — %s\n%s — retrying", query, e, traceback.format_exc())
            attempt += 1
            await asyncio.sleep(2)
            continue

# ──────────────────────────────────────────────
#  HELPERS (unchanged)
# ──────────────────────────────────────────────
def is_banned(uid):
    return db.get(str(uid), {}).get("banned", False)

# ──────────────────────────────────────────────
#  STATIC TEXTS (unchanged)
# ──────────────────────────────────────────────
WELCOME = (
    "⚡ *𝕍 𝔼 ℕ 𝕆 𝕄   𝔻 𝕌 𝕄 ℙ 𝔼 ℝ* ⚡\n"
    f"{DIV}\n\n"
    "Welcome to the machine\\. Choose your weapon\\.\n\n"
    "🔥 *Pipeline:*\n"
    "  🧬 Keyword Maker  \\→  scrape \\& UHQ keywords\n"
    "  💣 Dork Generator  \\→  build killer dorks\n"
    "  🌐 Deep Parser     \\→  harvest real URLs\n\n"
    "🪪 *License required for all features*\n\n"
    f"{DIV}"
)

HELP = (
    "📖 *How to Use This Bot*\n"
    f"{DIV}\n\n"
    "🧬 *Keyword Maker*  \\(License Required\\)\n"
    "  ⤷ Google Scrape \\+ Web Crawl\n"
    "  ⤷ All keywords pass through UHQ Formula\n"
    "  ⤷ \\[Keyword\\] \\+ \\[Platform\\] \\+ \\[Year\\]\n"
    "  ⤷ Single Site or Multi\\-Keyword bulk\n\n"
    "💣 *Dork Generator*  \\(License Required\\)\n"
    "  ⤷ 3 presets \\(Combo, Shopping, CC SQLi\\)\n"
    "  ⤷ Custom Builder with full control\n\n"
    "🌐 *Deep Parser*  \\(License Required\\)\n"
    "  ⤷ Scrapes Google for real URLs\n"
    "  ⤷ All unique URLs, no filtering\n\n"
    f"{DIV}\n"
    "🪪 *License System:*\n"
    "  ⤷ Purchase a key from the owner\n"
    "  ⤷ Keys are time\\-limited \\(hours/days\\)\n"
    "  ⤷ Use /redeem `KEY` to activate\n\n"
    f"{DIV}\n"
    "⌨️ *Commands:*\n"
    "  `/start`   — Main menu\n"
    "  `/menu`    — Back to menu\n"
    "  `/help`    — This guide\n"
    "  `/license` — Check license status\n"
    "  `/redeem`  — Activate license\n"
)

# ──────────────────────────────────────────────
#  COMMAND HANDLERS (unchanged)
# ──────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_banned(update.effective_user.id): return
    uid = update.effective_user.id
    get_user(uid)
    if not is_verified(uid):
        question, answer, options = generate_captcha()
        captcha_pending[uid] = answer
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(str(o), callback_data=f"captcha_{o}") for o in options]
        ])
        await update.message.reply_text(
            f"🔒 *Verification Required*\n{DIV}\n\n"
            f"   Solve this to continue:\n\n"
            f"   🧮 *What is `{esc(question)}` \\?*\n",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=kb)
        return
    await update.message.reply_text(WELCOME, reply_markup=main_menu_kb(), parse_mode=ParseMode.MARKDOWN_V2)

async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_banned(update.effective_user.id): return
    if not is_verified(update.effective_user.id):
        await update.message.reply_text("🔒 Please verify first\\. Tap /start", parse_mode=ParseMode.MARKDOWN_V2)
        return
    await update.message.reply_text(WELCOME, reply_markup=main_menu_kb(), parse_mode=ParseMode.MARKDOWN_V2)

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_banned(update.effective_user.id): return
    if not is_verified(update.effective_user.id):
        await update.message.reply_text("🔒 Please verify first\\. Tap /start", parse_mode=ParseMode.MARKDOWN_V2)
        return
    await update.message.reply_text(HELP, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=back_kb())

async def cmd_license(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_banned(update.effective_user.id): return
    uid = update.effective_user.id
    remaining = get_license_remaining(uid)
    if remaining:
        status_icon = "🟢"
        status_text = "Active"
        expiry_text = f"   Time left: `{esc(remaining)}`\n"
    else:
        status_icon = "🔴"
        status_text = "Inactive"
        expiry_text = "   _No active license_\n"
    ud = get_user(uid)
    text = (
        f"🪪 *License Status*\n{DIV}\n\n"
        f"   {status_icon} Status: *{status_text}*\n"
        f"{expiry_text}"
        f"   📊 Total uses: `{ud.get('uses', 0)}`\n\n"
        f"Use /redeem `KEY` to activate a license\\."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=back_kb())

async def cmd_redeem(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_banned(update.effective_user.id): return
    if not context.args:
        await update.message.reply_text(
            "📝 *Usage:* `/redeem YOUR\\-KEY`\n\nExample: `/redeem VENOM\\-A1B2C3D4`",
            parse_mode=ParseMode.MARKDOWN_V2)
        return
    uid = str(update.effective_user.id)
    key = context.args[0].upper()
    if key in active_keys:
        key_info = active_keys.pop(key)
        duration = key_info["duration"]
        duration_label = key_info["label"]
        ud = get_user(uid)

        current_expiry = ud.get("license_expiry")
        if current_expiry:
            exp_dt = datetime.fromisoformat(current_expiry)
            if exp_dt > datetime.now():
                new_expiry = exp_dt + duration
            else:
                new_expiry = datetime.now() + duration
        else:
            new_expiry = datetime.now() + duration

        ud["license_expiry"] = new_expiry.isoformat()
        db[uid] = ud
        save_db(db)
        remaining = get_license_remaining(int(uid))
        expiry_str = esc(new_expiry.strftime('%Y-%m-%d %H:%M'))
        remaining_str = esc(remaining or 'N/A')
        await update.message.reply_text(
            f"✅ *License Activated\\!*\n{DIV}\n\n"
            f"   Duration: `{esc(duration_label)}`\n"
            f"   Expires: `{expiry_str}`\n"
            f"   Total remaining: `{remaining_str}`",
            parse_mode=ParseMode.MARKDOWN_V2)
    else:
        await update.message.reply_text("❌ *Invalid or expired key\\.*", parse_mode=ParseMode.MARKDOWN_V2)

async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in OWNER_IDS: return
    if not context.args:
        await update.message.reply_text("Usage: /ban USER\\_ID", parse_mode=ParseMode.MARKDOWN_V2); return
    tid = str(context.args[0])
    ud = db.get(tid, {"banned": False, "uses": 0, "license_expiry": None})
    ud["banned"] = True
    ud["license_expiry"] = None
    db[tid] = ud
    save_db(db)
    await update.message.reply_text(f"🚫 User `{tid}` banned & license revoked\\.", parse_mode=ParseMode.MARKDOWN_V2)

async def cmd_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in OWNER_IDS: return
    if not context.args:
        valid_durations = ", ".join(LICENSE_DURATIONS.keys())
        await update.message.reply_text(
            f"Usage: /key DURATION\n\n"
            f"Valid durations: {valid_durations}\n\n"
            f"Examples:\n"
            f"  /key 1h   (1 hour)\n"
            f"  /key 7d   (7 days)\n"
            f"  /key 30d  (30 days)")
        return
    dur_key = context.args[0].lower()
    if dur_key not in LICENSE_DURATIONS:
        valid_durations = ", ".join(LICENSE_DURATIONS.keys())
        await update.message.reply_text(f"Invalid duration. Valid: {valid_durations}")
        return
    label, duration = LICENSE_DURATIONS[dur_key]
    key = f"VENOM-{uuid.uuid4().hex[:8].upper()}"
    active_keys[key] = {"duration": duration, "label": label}
    await update.message.reply_text(
        f"🔑 *New License Key*\n{DIV}\n\n"
        f"   Key: `{key}`\n"
        f"   Duration: `{esc(label)}`\n\n"
        f"Share this key with the buyer\\.\n"
        f"They activate with: `/redeem {key}`",
        parse_mode=ParseMode.MARKDOWN_V2)

async def cmd_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in OWNER_IDS: return
    if not context.args:
        await update.message.reply_text("Usage: /revoke USER\\_ID", parse_mode=ParseMode.MARKDOWN_V2)
        return
    tid = str(context.args[0])
    if tid in db:
        db[tid]["license_expiry"] = None
        save_db(db)
        await update.message.reply_text(f"🔓 License revoked for user `{tid}`\\.", parse_mode=ParseMode.MARKDOWN_V2)
    else:
        await update.message.reply_text(f"User `{tid}` not found\\.", parse_mode=ParseMode.MARKDOWN_V2)

async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in OWNER_IDS:
        return
    if not context.args:
        await update.message.reply_text(
            "📢 *Broadcast*\n"
            f"{DIV}\n\n"
            "Usage: `/broadcast Your message here`\n\n"
            "The message will be sent to all bot users\\.",
            parse_mode=ParseMode.MARKDOWN_V2)
        return
    msg_text = " ".join(context.args)
    broadcast_text = (
        f"📢 *Broadcast from Admin*\n"
        f"{DIV}\n\n"
        f"{esc(msg_text)}"
    )
    user_ids = list(db.keys())
    total = len(user_ids)
    sent = 0
    failed = 0
    blocked = 0
    status = await update.message.reply_text(
        f"📢 Broadcasting to `{total}` users\\.\\.\\.",
        parse_mode=ParseMode.MARKDOWN_V2)
    for uid_str in user_ids:
        try:
            chat_id = int(uid_str)
            await context.bot.send_message(
                chat_id=chat_id,
                text=broadcast_text,
                parse_mode=ParseMode.MARKDOWN_V2)
            sent += 1
        except Exception as e:
            err_msg = str(e).lower()
            if "blocked" in err_msg or "deactivated" in err_msg or "not found" in err_msg:
                blocked += 1
            else:
                failed += 1
            logger.warning("Broadcast failed for %s: %s", uid_str, e)
        if (sent + failed + blocked) % 25 == 0:
            try:
                await status.edit_text(
                    f"📢 Broadcasting\\.\\.\\. `{sent + failed + blocked}/{total}`\n"
                    f"   ✅ Sent: `{sent}`\n"
                    f"   🚫 Blocked: `{blocked}`\n"
                    f"   ❌ Failed: `{failed}`",
                    parse_mode=ParseMode.MARKDOWN_V2)
            except Exception:
                pass
            await asyncio.sleep(0.05)
    try:
        await status.edit_text(
            f"📢 *Broadcast Complete*\n{DIV}\n\n"
            f"   📨 Total: `{total}`\n"
            f"   ✅ Sent: `{sent}`\n"
            f"   🚫 Blocked/Deactivated: `{blocked}`\n"
            f"   ❌ Failed: `{failed}`",
            parse_mode=ParseMode.MARKDOWN_V2)
    except Exception:
        pass

# ──────────────────────────────────────────────
#  BUTTON HANDLER (with parser button fixed)
# ──────────────────────────────────────────────
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if is_banned(uid): return
    await q.answer()
    data = q.data

    if data.startswith("captcha_"):
        chosen = int(data.split("_", 1)[1])
        expected = captcha_pending.get(uid)
        if expected is None:
            await q.edit_message_text(
                f"⚠️ *Captcha expired*\n{DIV}\n\nTap /start to try again\\.",
                parse_mode=ParseMode.MARKDOWN_V2)
            return
        if chosen == expected:
            captcha_pending.pop(uid, None)
            ud = get_user(uid)
            ud["verified"] = True
            db[str(uid)] = ud
            save_db(db)
            await q.edit_message_text(
                f"✅ *Verified\\!*\n{DIV}\n\nWelcome aboard\\. Loading menu\\.\\.\\.",
                parse_mode=ParseMode.MARKDOWN_V2)
            await q.message.reply_text(WELCOME, reply_markup=main_menu_kb(), parse_mode=ParseMode.MARKDOWN_V2)
        else:
            question, answer, options = generate_captcha()
            captcha_pending[uid] = answer
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(str(o), callback_data=f"captcha_{o}") for o in options]
            ])
            await q.edit_message_text(
                f"❌ *Wrong answer\\!*\n{DIV}\n\n"
                f"   Try again:\n\n"
                f"   🧮 *What is `{esc(question)}` \\?*\n",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=kb)
        return

    if not is_verified(uid):
        await q.edit_message_text(
            f"🔒 *Verification Required*\n{DIV}\n\nTap /start to verify\\.",
            parse_mode=ParseMode.MARKDOWN_V2)
        return

    if data == 'back_menu':
        user_states.pop(uid, None)
        await q.edit_message_text(WELCOME, reply_markup=main_menu_kb(), parse_mode=ParseMode.MARKDOWN_V2)
        return
    if data == '_noop':
        return
    if data.startswith('stop_'):
        target_uid = int(data.split('_', 1)[1])
        if uid == target_uid or uid in OWNER_IDS:
            cancel_flags[target_uid] = True
            await q.answer("🛑 Stopping... will finish current batch.", show_alert=True)
        else:
            await q.answer("⚠️ You can only stop your own tasks.", show_alert=True)
        return
    if data == 'show_license':
        remaining = get_license_remaining(uid)
        if remaining:
            status_icon = "🟢"
            status_text = "Active"
            expiry_text = f"   Time left: `{esc(remaining)}`\n"
        else:
            status_icon = "🔴"
            status_text = "Inactive"
            expiry_text = "   _No active license_\n"
        ud = get_user(uid)
        text = (
            f"🪪 *License Status*\n{DIV}\n\n"
            f"   {status_icon} Status: *{status_text}*\n"
            f"{expiry_text}"
            f"   📊 Total uses: `{ud.get('uses', 0)}`\n\n"
            f"Use /redeem `KEY` to activate a license\\."
        )
        await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=back_kb())
        return
    if data == 'show_help':
        await q.edit_message_text(HELP, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=back_kb())
        return

    # ══════════════════════════════════════════
    #  KEYWORD MAKER
    # ══════════════════════════════════════════
    if data == 'mode_kw':
        if not user_has_license(uid):
            await q.edit_message_text(
                f"🔴 *License Required*\n{DIV}\n\n"
                f"Keyword Maker requires an active license\\.\n\n"
                f"Contact the owner to purchase a license key,\n"
                f"then activate with /redeem `KEY`\\.",
                parse_mode=ParseMode.MARKDOWN_V2, reply_markup=back_kb())
            return
        user_states[uid] = {"mode": "KEYWORD", "step": "choose_kw_type"}
        remaining = get_license_remaining(uid)
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🎯  Single Site", callback_data='kw_single')
        ], [
            InlineKeyboardButton("📦  Multi-Keyword (Bulk)", callback_data='kw_multi')
        ], [
            InlineKeyboardButton("⬅️  Back to Menu", callback_data='back_menu')
        ]])
        text = (
            f"🧬 *Keyword Maker*\n{DIV}\n\n"
            f"🌐 Google Scrape \\+ Web Crawl \\+ UHQ Formula\n"
            f"🟢 License: `{esc(remaining or '')}`\n\n"
            f"Choose a mode:\n\n"
            f"🎯 *Single Site*\n"
            f"   _Scrape → crawl → UHQ enhance_\n\n"
            f"📦 *Multi\\-Keyword \\(Bulk\\)*\n"
            f"   _Multiple brands, merged \\& enhanced_"
        )
        await q.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN_V2)
        return

    if data == 'kw_single':
        user_states[uid] = {"mode": "KEYWORD", "step": "count", "kw_type": "single"}
        rows = count_kb("kwcount")
        rows.append([InlineKeyboardButton("⬅️  Back", callback_data='mode_kw')])
        text = (
            f"🎯 *Single Site — Choose Count*\n{DIV}\n\n"
            f"📊 *How many keywords* to generate?\n\n"
            f"Pick a preset or type a custom number\\."
        )
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.MARKDOWN_V2)
        return

    if data == 'kw_multi':
        user_states[uid] = {"mode": "KEYWORD", "step": "count", "kw_type": "multi"}
        rows = count_kb("kwcount")
        rows.append([InlineKeyboardButton("⬅️  Back", callback_data='mode_kw')])
        text = (
            f"📦 *Multi\\-Keyword — Choose Count*\n{DIV}\n\n"
            f"📊 *How many keywords per brand?*\n\n"
            f"Pick a preset or type a custom number\\.\n"
            f"_Total output \\= count × number of brands_"
        )
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.MARKDOWN_V2)
        return

    if data.startswith('kwcount_'):
        val = data.replace('kwcount_', '')
        st = user_states.get(uid, {})
        kw_type = st.get("kw_type", "single")
        if val == 'custom':
            st.update({"step": "custom_count"})
            user_states[uid] = st
            back_target = f"kw_{kw_type}"
            bk = InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️  Back", callback_data=back_target)
            ]])
            await q.edit_message_text(
                f"🧬 *Custom Count*\n{DIV}\n\n"
                f"Type a number below \\(e\\.g\\. `1500`\\):\n",
                parse_mode=ParseMode.MARKDOWN_V2, reply_markup=bk)
            return
        max_count = int(val)
        if kw_type == "multi":
            st.update({"step": "multi_input", "max_count": max_count})
            user_states[uid] = st
            bk = InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️  Change Count", callback_data='kw_multi')
            ]])
            await q.edit_message_text(
                f"📦 *Multi\\-Keyword — Enter Brands*\n{DIV}\n\n"
                f"   Keywords per brand: `{max_count}`\n\n"
                f"✏️ Send me *multiple brands/keywords*\n"
                f"\\(one per line, or upload a \\.txt file\\)\n\n"
                f"💡 _Example:_\n"
                f"`netflix`\n`spotify`\n`amazon`\n`disney`\n`hulu`\n",
                parse_mode=ParseMode.MARKDOWN_V2, reply_markup=bk)
            return
        else:
            st.update({"step": "site_input", "max_count": max_count})
            user_states[uid] = st
            bk = InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️  Change Count", callback_data='kw_single')
            ]])
            await q.edit_message_text(
                f"🎯 *Single Site — Enter Site*\n{DIV}\n\n"
                f"   Keywords to generate: `{max_count}`\n\n"
                f"✏️ Now send me a *site name or URL*\n\n"
                f"💡 _Examples:_\n"
                f"`netflix.com`\n`spotify`\n`amazon.com`\n",
                parse_mode=ParseMode.MARKDOWN_V2, reply_markup=bk)
            return

    # ══════════════════════════════════════════
    #  DEEP PARSER BUTTON (FIXED)
    # ══════════════════════════════════════════
    if data == 'mode_parse':
        user_states[uid] = {"mode": "PARSER"}
        has_lic = user_has_license(uid)
        remaining = get_license_remaining(uid)
        if has_lic:
            lic_line = f"🟢 License: *Active* \\(`{esc(remaining or '')}`\\)"
        else:
            lic_line = "🔴 License: *Inactive* — /redeem a key first"
        text = (
            f"🌐 *Deep Parser*\n{DIV}\n\n"
            f"Send me your *dorks* and I'll harvest\n"
            f"Google results using `{PARSER_THREADS}` threads\\.\n\n"
            f"📝 *How to send:*\n"
            f"  ⤷ Type dorks below \\(one per line\\)\n"
            f"  ⤷ Or upload a `.txt` file\n\n"
            f"💡 _Example:_\n"
            f"`inurl:php?id=`\n"
            f"`filetype:sql password`\n\n"
            f"{lic_line}\n"
            f"⚡ Threads: `{PARSER_THREADS}` concurrent\\."
        )
        await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=back_kb())
        return

    # ══════════════════════════════════════════
    #  DORK GENERATOR MENU
    # ══════════════════════════════════════════
    if data == 'mode_gen':
        if not user_has_license(uid):
            await q.edit_message_text(
                f"🔴 *License Required*\n{DIV}\n\n"
                f"Dork Generator requires an active license\\.\n\n"
                f"Contact the owner to purchase a license key,\n"
                f"then activate with /redeem `KEY`\\.",
                parse_mode=ParseMode.MARKDOWN_V2, reply_markup=back_kb())
            return
        user_states[uid] = {"mode": "GENERATOR", "step": "choose_type"}
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🎯  Site Targeted Combo", callback_data='preset_combo')
        ], [
            InlineKeyboardButton("🛒  Shopping SQLi", callback_data='preset_shopping')
        ], [
            InlineKeyboardButton("💳  CC / Payment SQLi", callback_data='preset_cc')
        ], [
            InlineKeyboardButton(f"{DIV}", callback_data='_noop')
        ], [
            InlineKeyboardButton("⚙️  Custom Builder", callback_data='custom_start')
        ], [
            InlineKeyboardButton("⬅️  Back to Menu", callback_data='back_menu')
        ]])
        text = (
            f"💣 *Dork Generator*\n{DIV}\n\n"
            f"Choose a *quick preset* or build custom:\n\n"
            f"🎯 *Site Targeted Combo*\n"
            f"   _SQLi dorks for login/user DB dumping_\n\n"
            f"🛒 *Shopping SQLi*\n"
            f"   _SQLi dorks for e\\-commerce/order dumping_\n\n"
            f"💳 *CC / Payment SQLi*\n"
            f"   _SQLi dorks for payment/billing systems_\n\n"
            f"{DIV}\n"
            f"⚙️ *Custom Builder*\n"
            f"   _Full control over dork type, site, params_"
        )
        await q.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN_V2)
        return

    # ── Presets — pick count ──
    if data.startswith('preset_'):
        preset_key = data.replace('preset_', '')
        preset = PRESETS.get(preset_key)
        if not preset: return
        user_states[uid] = {
            "mode": "GENERATOR", "step": "preset_count",
            "gen_type": "preset", "preset": preset_key,
        }
        rows = count_kb(f"pcount_{preset_key}")
        rows.append([InlineKeyboardButton("⬅️  Back", callback_data='mode_gen')])
        text = (
            f"{preset['icon']} *{esc(preset['label'])}*\n{DIV}\n\n"
            f"_{esc(preset['desc'])}_\n\n"
            f"⚙️ *Auto\\-configured:*\n"
            f"   Templates: `{len(preset['templates'])}` patterns\n\n"
            f"📊 *How many dorks* to generate?\n"
        )
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.MARKDOWN_V2)
        return

    # ── Preset count -> custom or value ──
    if data.startswith('pcount_'):
        parts = data.split('_')
        preset_key = parts[1]
        val = parts[2]
        if val == 'custom':
            st = user_states.get(uid, {})
            st.update({"step": "custom_count", "count_next": "preset_keywords"})
            user_states[uid] = st
            bk = InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️  Back", callback_data=f"preset_{preset_key}")
            ]])
            await q.edit_message_text(
                f"⚙️ *Custom Count*\n{DIV}\n\nType a number below \\(e\\.g\\. `2000`\\):\n",
                parse_mode=ParseMode.MARKDOWN_V2, reply_markup=bk)
            return
        max_count = int(val)
        preset = PRESETS.get(preset_key, {})
        st = user_states.get(uid, {})
        st.update({"step": "keywords", "max_count": max_count})
        user_states[uid] = st
        bk = InlineKeyboardMarkup([[
            InlineKeyboardButton("⬅️  Change Count", callback_data=f"preset_{preset_key}")
        ], [
            InlineKeyboardButton("⬅️  Back to Generator", callback_data='mode_gen')
        ]])
        text = (
            f"{preset.get('icon','')} *{esc(preset.get('label',''))}*\n{DIV}\n\n"
            f"   Templates: `{len(preset.get('templates',[]))}` patterns\n"
            f"   Max dorks: `{max_count}`\n\n"
            f"✏️ Now send me your *keywords*\n"
            f"\\(one per line, or upload a \\.txt file\\)"
        )
        await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=bk)
        return

    # ══════════════════════════════════════════
    #  CUSTOM BUILDER
    # ══════════════════════════════════════════
    if data == 'custom_start':
        user_states[uid] = {"mode": "GENERATOR", "step": "cust_dtype", "gen_type": "custom"}
        rows = []
        for key, cat in DORK_CATEGORIES.items():
            rows.append([InlineKeyboardButton(f"{cat['icon']}  {cat['label']}", callback_data=f"cdtype_{key}")])
        rows.append([InlineKeyboardButton("⬅️  Back", callback_data='mode_gen')])
        text = f"⚙️ *Custom Builder — Step 1/4*\n{DIV}\n\nChoose the *type of dorks*:\n"
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.MARKDOWN_V2)
        return

    if data.startswith("cdtype_"):
        dtype = data.replace("cdtype_", "")
        st = user_states.get(uid, {}); st.update({"step": "cust_site", "dork_type": dtype}); user_states[uid] = st
        cat = DORK_CATEGORIES.get(dtype, {})
        rows = []
        for key, site in SITE_TYPES.items():
            rows.append([InlineKeyboardButton(f"{site['icon']}  {site['label']}", callback_data=f"csite_{key}")])
        rows.append([InlineKeyboardButton("⬅️  Back", callback_data='custom_start')])
        text = (
            f"⚙️ *Custom Builder — Step 2/4*\n{DIV}\n\n"
            f"   Dork type: {cat.get('icon','')} *{esc(cat.get('label',''))}*\n\nChoose *site scope*:\n"
        )
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.MARKDOWN_V2)
        return

    if data.startswith("csite_"):
        stype = data.replace("csite_", "")
        st = user_states.get(uid, {}); st.update({"step": "cust_param", "site_type": stype}); user_states[uid] = st
        dtype = st.get("dork_type", "all"); cat = DORK_CATEGORIES.get(dtype, {}); site = SITE_TYPES.get(stype, {})
        rows = []
        for key, pp in PAGE_PARAMS.items():
            rows.append([InlineKeyboardButton(f"{pp['icon']}  {pp['label']}", callback_data=f"cparam_{key}")])
        rows.append([InlineKeyboardButton("⬅️  Back", callback_data=f"cdtype_{dtype}")])
        text = (
            f"⚙️ *Custom Builder — Step 3/4*\n{DIV}\n\n"
            f"   Dork type: {cat.get('icon','')} *{esc(cat.get('label',''))}*\n"
            f"   Site scope: {site.get('icon','')} *{esc(site.get('label',''))}*\n\nChoose *parameters*:\n"
        )
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.MARKDOWN_V2)
        return

    if data.startswith("cparam_"):
        pparam = data.replace("cparam_", "")
        st = user_states.get(uid, {}); st.update({"step": "cust_count", "page_param": pparam}); user_states[uid] = st
        dtype = st.get("dork_type", "all"); stype = st.get("site_type", "any")
        cat = DORK_CATEGORIES.get(dtype, {}); site = SITE_TYPES.get(stype, {}); pp = PAGE_PARAMS.get(pparam, {})
        rows = count_kb("ccount")
        rows.append([InlineKeyboardButton("⬅️  Back", callback_data=f"csite_{stype}")])
        text = (
            f"⚙️ *Custom Builder — Step 4/4*\n{DIV}\n\n"
            f"   Dork type: {cat.get('icon','')} *{esc(cat.get('label',''))}*\n"
            f"   Site scope: {site.get('icon','')} *{esc(site.get('label',''))}*\n"
            f"   Parameters: {pp.get('icon','')} *{esc(pp.get('label',''))}*\n\n"
            f"📊 *How many dorks* to generate?\n"
        )
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.MARKDOWN_V2)
        return

    if data.startswith("ccount_"):
        val = data.replace("ccount_", "")
        st = user_states.get(uid, {})
        if val == 'custom':
            st.update({"step": "custom_count", "count_next": "custom_keywords"}); user_states[uid] = st
            pparam = st.get("page_param", "none")
            bk = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️  Back", callback_data=f"cparam_{pparam}")]])
            await q.edit_message_text(
                f"⚙️ *Custom Count*\n{DIV}\n\nType a number below \\(e\\.g\\. `2000`\\):\n",
                parse_mode=ParseMode.MARKDOWN_V2, reply_markup=bk)
            return
        max_count = int(val)
        st.update({"step": "keywords", "max_count": max_count}); user_states[uid] = st
        dtype = st.get("dork_type", "all"); stype = st.get("site_type", "any"); pparam = st.get("page_param", "none")
        cat = DORK_CATEGORIES.get(dtype, {}); site = SITE_TYPES.get(stype, {}); pp = PAGE_PARAMS.get(pparam, {})
        bk = InlineKeyboardMarkup([[
            InlineKeyboardButton("⬅️  Change Count", callback_data=f"cparam_{pparam}")
        ], [
            InlineKeyboardButton("⬅️  Start Over", callback_data='mode_gen')
        ]])
        text = (
            f"⚙️ *Custom Builder — Send Keywords*\n{DIV}\n\n"
            f"   Dork type: {cat.get('icon','')} *{esc(cat.get('label',''))}*\n"
            f"   Site scope: {site.get('icon','')} *{esc(site.get('label',''))}*\n"
            f"   Parameters: {pp.get('icon','')} *{esc(pp.get('label',''))}*\n"
            f"   Max dorks: `{max_count}`\n\n"
            f"✏️ Send *keywords* \\(text or \\.txt file\\)"
        )
        await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=bk)
        return

# ──────────────────────────────────────────────
#  CORE PROCESSING (unchanged except parser filter removed)
# ──────────────────────────────────────────────
async def process_input(update: Update, context: ContextTypes.DEFAULT_TYPE, lines: list):
    uid = update.effective_user.id
    uid_s = str(uid)
    st = user_states.get(uid, {})
    mode = st.get("mode")
    step = st.get("step")
    logger.info("process: user=%s mode=%s step=%s items=%d", uid_s, mode, step, len(lines))

    if not mode:
        await update.message.reply_text(
            "⚠️ *No mode selected\\!*\n\nTap /start first\\.",
            parse_mode=ParseMode.MARKDOWN_V2)
        return

    # ── CUSTOM COUNT INPUT ──
    if step == "custom_count":
        raw = lines[0].strip()
        try:
            num = int(raw)
            if num < 1 or num > 50000:
                await update.message.reply_text("⚠️ Number must be between 1 and 50000\\.", parse_mode=ParseMode.MARKDOWN_V2)
                return
        except ValueError:
            await update.message.reply_text("⚠️ Please send a *valid number*\\.", parse_mode=ParseMode.MARKDOWN_V2)
            return

        count_next = st.get("count_next", "")
        st["max_count"] = num

        if mode == "KEYWORD":
            kw_type = st.get("kw_type", "single")
            if kw_type == "multi":
                st["step"] = "multi_input"
                user_states[uid] = st
                await update.message.reply_text(
                    f"📦 *Multi\\-Keyword — Enter Brands*\n{DIV}\n\n"
                    f"   Keywords per brand: `{num}`\n\n"
                    f"✏️ Send *multiple brands/keywords*\n"
                    f"\\(one per line, or upload a \\.txt file\\)\n",
                    parse_mode=ParseMode.MARKDOWN_V2)
                return
            else:
                st["step"] = "site_input"
                user_states[uid] = st
                await update.message.reply_text(
                    f"🔤 *Keyword Maker — Enter Site*\n{DIV}\n\n"
                    f"   Keywords to generate: `{num}`\n\n"
                    f"✏️ Send me a *site name or URL*\n\n"
                    f"💡 _Examples:_ `netflix.com`, `spotify`, `amazon`\n",
                    parse_mode=ParseMode.MARKDOWN_V2)
                return

        if count_next == "preset_keywords":
            st["step"] = "keywords"
            user_states[uid] = st
            preset_key = st.get("preset", "combo")
            preset = PRESETS.get(preset_key, {})
            await update.message.reply_text(
                f"{preset.get('icon','')} *{esc(preset.get('label',''))}*\n{DIV}\n\n"
                f"   Max dorks: `{num}`\n\n"
                f"✏️ Send *keywords* \\(text or \\.txt file\\)\n",
                parse_mode=ParseMode.MARKDOWN_V2)
            return

        if count_next == "custom_keywords":
            st["step"] = "keywords"
            user_states[uid] = st
            await update.message.reply_text(
                f"⚙️ *Custom Builder*\n{DIV}\n\n"
                f"   Max dorks: `{num}`\n\n"
                f"✏️ Send *keywords* \\(text or \\.txt file\\)\n",
                parse_mode=ParseMode.MARKDOWN_V2)
            return
        return

    # ── KEYWORD MAKER — single site input ──
    if mode == "KEYWORD" and step == "site_input":
        site_raw = lines[0].strip()
        brand = extract_brand(site_raw)
        max_count = st.get("max_count", 500)
        logger.info("KW: brand='%s' max=%d", brand, max_count)

        cancel_flags[uid] = False
        status = await update.message.reply_text(
            f"🧬 *Keyword Maker — Initializing*\n{DIV}\n\n"
            f"   🏷️ Site: `{esc(brand)}`\n"
            f"   🎯 Target: `{max_count}` keywords\n\n{pbar(0, 1)}\n\n"
            f"⏳ Google scrape → crawl → UHQ enhance\\.\\.\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=stop_kb(uid))

        kw_sem = get_semaphore(uid)
        async with aiohttp.ClientSession() as session:
            keywords = await generate_keywords(session, brand, max_count, status, kw_sem, uid)

        stopped = is_cancelled(uid)
        cancel_flags.pop(uid, None)

        ud = get_user(uid_s)
        ud["uses"] = ud.get("uses", 0) + 1
        db[uid_s] = ud; save_db(db)

        out = io.BytesIO("\n".join(keywords).encode())
        out.name = f"uhq_keywords_{brand}_{len(keywords)}.txt"

        stop_label = " \\(Stopped\\)" if stopped else ""
        await status.edit_text(
            f"🏆 *UHQ Keywords — {'Stopped' if stopped else 'Complete'}\\!*\n{DIV}\n\n"
            f"   🏷️ Site: `{esc(brand)}`\n"
            f"   ✅ Generated: `{len(keywords)}`\n"
            f"   🎯 Requested: `{max_count}`{stop_label}\n\n{pbar(1, 1)}\n\n"
            f"📦 File ready ⬇️",
            parse_mode=ParseMode.MARKDOWN_V2)

        await update.message.reply_document(document=out,
            caption=f"🧬 {len(keywords)} UHQ keywords for {brand} - Enhanced with platforms & years")
        return

    # ── KEYWORD MAKER — multi-keyword bulk input ──
    if mode == "KEYWORD" and step == "multi_input":
        brands = []
        for line in lines:
            b = extract_brand(line.strip())
            if b and len(b) > 1:
                brands.append(b)
        brands = list(dict.fromkeys(brands))

        if not brands:
            await update.message.reply_text(
                "⚠️ *No valid brands found\\!*\n\nSend brand names, one per line\\.",
                parse_mode=ParseMode.MARKDOWN_V2)
            return

        if len(brands) > 50:
            await update.message.reply_text(
                "⚠️ *Too many brands\\!* Maximum is 50 at once\\.",
                parse_mode=ParseMode.MARKDOWN_V2)
            return

        max_per_brand = st.get("max_count", 500)
        cancel_flags[uid] = False

        status = await update.message.reply_text(
            f"📦 *Multi\\-Keyword — Initializing*\n{DIV}\n\n"
            f"   🏷️ Brands: `{len(brands)}`\n"
            f"   🎯 Per brand: `{max_per_brand}` keywords\n\n"
            f"{pbar(0, len(brands))}\n\n"
            f"⏳ Scrape → crawl → UHQ enhance for each\\.\\.\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=stop_kb(uid))

        all_keywords = set()
        kw_sem = get_semaphore(uid)

        async with aiohttp.ClientSession() as session:
            for i, brand in enumerate(brands):
                if is_cancelled(uid):
                    break
                try:
                    await status.edit_text(
                        f"📦 *Multi\\-Keyword — Processing*\n{DIV}\n\n"
                        f"   🏷️ Brand: `{i + 1}/{len(brands)}` — `{esc(brand)}`\n"
                        f"   📝 Total keywords: `{len(all_keywords)}`\n\n"
                        f"{pbar(i, len(brands))}",
                        parse_mode=ParseMode.MARKDOWN_V2,
                        reply_markup=stop_kb(uid))
                except Exception:
                    pass

                brand_kw = await generate_keywords(session, brand, max_per_brand, status, kw_sem, uid)
                all_keywords.update(brand_kw)
                logger.info("MULTI-KW: brand='%s' generated=%d total=%d", brand, len(brand_kw), len(all_keywords))

        stopped = is_cancelled(uid)
        cancel_flags.pop(uid, None)

        kw_list = list(all_keywords)
        random.shuffle(kw_list)

        ud = get_user(uid_s)
        ud["uses"] = ud.get("uses", 0) + 1
        db[uid_s] = ud; save_db(db)

        out = io.BytesIO("\n".join(kw_list).encode())
        out.name = f"uhq_bulk_{len(brands)}brands_{len(kw_list)}.txt"

        await status.edit_text(
            f"🏆 *Multi\\-Keyword — {'Stopped' if stopped else 'Complete'}\\!*\n{DIV}\n\n"
            f"   🏷️ Brands: `{len(brands)}`\n"
            f"   ✅ Total UHQ keywords: `{len(kw_list)}`\n\n"
            f"{pbar(1, 1)}\n\n📦 File ready ⬇️",
            parse_mode=ParseMode.MARKDOWN_V2)

        await update.message.reply_document(document=out,
            caption=f"🧬 {len(kw_list)} UHQ keywords from {len(brands)} brands - Enhanced")
        return

    # ── GENERATOR ──
    if mode == "GENERATOR":
        if step != "keywords":
            await update.message.reply_text(
                "⚠️ *Please complete the setup first\\!*\n\nUse the buttons above\\.",
                parse_mode=ParseMode.MARKDOWN_V2)
            return

        gen_type = st.get("gen_type", "custom")
        max_count = st.get("max_count", 500)

        if gen_type == "preset":
            preset_key = st.get("preset", "combo")
            preset = PRESETS.get(preset_key, {})
            label = preset.get("label", "Preset"); icon = preset.get("icon", "⚙️")
            status = await update.message.reply_text(
                f"{icon} *Generating {esc(label)}\\.\\.\\.*\n{DIV}\n\n"
                f"   Keywords: `{len(lines)}`\n   Max dorks: `{max_count}`\n\n{pbar(0, 1)}",
                parse_mode=ParseMode.MARKDOWN_V2)
            dorks = build_preset_dorks(lines, preset_key, max_count)
        else:
            dtype = st.get("dork_type", "all"); stype = st.get("site_type", "any"); pparam = st.get("page_param", "none")
            cat = DORK_CATEGORIES.get(dtype, {}); site = SITE_TYPES.get(stype, {}); pp = PAGE_PARAMS.get(pparam, {})
            icon = "⚙️"; label = "Custom Dorks"
            status = await update.message.reply_text(
                f"⚙️ *Generating\\.\\.\\.*\n{DIV}\n\n"
                f"   Type: {cat.get('icon','')} {esc(cat.get('label',''))}\n"
                f"   Scope: {site.get('icon','')} {esc(site.get('label',''))}\n"
                f"   Keywords: `{len(lines)}` \\| Max: `{max_count}`\n\n{pbar(0, 1)}",
                parse_mode=ParseMode.MARKDOWN_V2)
            dorks = build_custom_dorks(lines, dtype, stype, pparam, max_count)

        out = io.BytesIO("\n".join(dorks).encode())
        out.name = f"dorks_{gen_type}_{len(dorks)}.txt"
        ud = get_user(uid_s); ud["uses"] = ud.get("uses", 0) + 1; db[uid_s] = ud; save_db(db)

        await status.edit_text(
            f"🏆 *{esc(label)} — Complete\\!*\n{DIV}\n\n"
            f"   📝 Keywords: `{len(lines)}`\n   💣 Dorks: `{len(dorks)}`\n   🎯 Limit: `{max_count}`\n\n"
            f"{pbar(1, 1)}\n\n📦 File ready ⬇️",
            parse_mode=ParseMode.MARKDOWN_V2)
        await update.message.reply_document(document=out, caption=f"💣 {len(dorks)} dorks from {len(lines)} keywords")
        return

    # ── PARSER (license required) ──
    if mode == "PARSER":
        if not user_has_license(uid):
            remaining = get_license_remaining(uid)
            await update.message.reply_text(
                f"🔴 *License Required*\n{DIV}\n\n"
                f"Deep Parser requires an active license\\.\n\n"
                f"Contact the owner to purchase a license key,\n"
                f"then activate it with /redeem `KEY`\\.",
                parse_mode=ParseMode.MARKDOWN_V2)
            return

        remaining = get_license_remaining(uid)
        icon = "🌐"
        label = "Deep Parser"
        item_w = "dorks"

        queue_len = global_queue.get_queue_length()
        active = global_queue.active
        queue_note = ""
        if active >= global_queue.max:
            queue_pos = queue_len + 1
            queue_note = (
                f"\n\n🚦 *Queue Status:*\n"
                f"   Active: `{active}/{global_queue.max}` slots\n"
                f"   Your position: *\\#{queue_pos}*\n"
                f"   _Your task will start automatically\\._"
            )

        cancel_flags[uid] = False
        status = await update.message.reply_text(
            f"{icon} *{esc(label)} — {'Queued' if queue_note else 'Running'}*\n{DIV}\n\n"
            f"   Items: `{len(lines)}` {item_w}\n"
            f"   🟢 License: `{esc(remaining or '')}`\n"
            f"   ⚡ Threads: `{PARSER_THREADS}` concurrent"
            f"{queue_note}\n\n"
            f"{pbar(0, len(lines))}\n\n⏳ Please wait\\.\\.\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=stop_kb(uid))

        results = []; errors = 0; done_count = 0; lock = asyncio.Lock()
        global parse_error_count
        parse_error_count = 0
        sem = get_semaphore(uid)

        try:
            async with aiohttp.ClientSession() as session:
                started = False
                async def _pw(dork):
                    nonlocal done_count, errors, started
                    try:
                        urls = await fetch_oxylabs(session, dork, sem)
                        if isinstance(urls, list):
                            async with lock: results.extend(urls)
                        else:
                            async with lock: errors += 1
                    except Exception as e:
                        logger.error("PW err: %s", e)
                        async with lock: errors += 1
                    async with lock:
                        if not started:
                            started = True
                        done_count += 1
                        d = done_count
                    if d % 2 == 0 or d == len(lines):
                        qi = ""
                        a = global_queue.active
                        if a >= global_queue.max and d < len(lines):
                            qi = f"\n   🚦 Queue: `{a}/{global_queue.max}` slots active\n"
                        try:
                            await status.edit_text(
                                f"{icon} *{esc(label)} — Running*\n{DIV}\n\n"
                                f"   Done: `{d}/{len(lines)}` {item_w}\n   Found: `{len(results)}` URLs\n   ⚠️ Retries: `{parse_error_count}`\n"
                                f"   ⚡ Threads: `{PARSER_THREADS}`{qi}\n\n{pbar(d, len(lines))}\n\n⏳ Please wait\\.\\.\\.",
                                parse_mode=ParseMode.MARKDOWN_V2,
                                reply_markup=stop_kb(uid))
                        except Exception: pass
                parse_batch = PARSER_THREADS * 3
                for bi in range(0, len(lines), parse_batch):
                    if is_cancelled(uid):
                        break
                    batch = lines[bi:bi + parse_batch]
                    await asyncio.gather(*[_pw(d) for d in batch], return_exceptions=True)
        except Exception as e:
            logger.error("Session err: %s\n%s", e, traceback.format_exc())
            await status.edit_text(f"❌ *Error*\n{DIV}\n\n`{esc(str(e))}`", parse_mode=ParseMode.MARKDOWN_V2)
            cancel_flags.pop(uid, None)
            return

        stopped = is_cancelled(uid)
        cancel_flags.pop(uid, None)

        ud = get_user(uid_s)
        ud["uses"] = ud.get("uses", 0) + 1
        db[uid_s] = ud; save_db(db)

        raw_count = len(results)
        deduped = list(dict.fromkeys(results))
        # Domain blacklist filtering removed – we keep all URLs
        final = deduped   # no filtering
        filtered_count = 0  # no filter applied
        logger.info("PARSER done: user=%s raw=%d unique=%d final=%d stopped=%s",
                     uid_s, raw_count, len(deduped), len(final), stopped)
        err_note = f"\n   ⚠️ Errors: `{errors}`\n" if errors else ""
        # filt_note omitted
        stop_note = " \\(Stopped\\)" if stopped else ""

        if not final:
            await status.edit_text(
                f"{icon} *{esc(label)} — {'Stopped' if stopped else 'Complete'}*\n{DIV}\n\n"
                f"   Scanned: `{done_count}/{len(lines)}` {item_w}\n   Results: `0`{err_note}\n\n"
                f"{pbar(1, 1)}", parse_mode=ParseMode.MARKDOWN_V2)
        else:
            f_out = io.BytesIO("\n".join(final).encode())
            f_out.name = f"parsed_urls_{datetime.now().strftime('%H%M%S')}.txt"
            await status.edit_text(
                f"{icon} *{esc(label)} — {'Stopped' if stopped else 'Complete'}*\n{DIV}\n\n"
                f"   Scanned: `{done_count}/{len(lines)}` {item_w}\n"
                f"   Raw URLs: `{raw_count}`\n"
                f"   Unique URLs: `{len(final)}`{err_note}\n\n"
                f"{pbar(1, 1)}\n\n📦 File ready ⬇️", parse_mode=ParseMode.MARKDOWN_V2)
            await update.message.reply_document(document=f_out, caption=f"🌐 {len(final)} unique URLs harvested")
        return

    await update.message.reply_text(
        "⚠️ *Unknown mode\\!*\n\nTap /start to begin\\.",
        parse_mode=ParseMode.MARKDOWN_V2)

# ──────────────────────────────────────────────
#  INPUT HANDLERS
# ──────────────────────────────────────────────
async def file_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_banned(update.effective_user.id): return
    uid = update.effective_user.id
    st = user_states.get(uid, {})
    if not st.get("mode"):
        await update.message.reply_text("⚠️ *No mode selected\\!* Tap /start first\\.", parse_mode=ParseMode.MARKDOWN_V2)
        return
    try:
        tg_file = await context.bot.get_file(update.message.document.file_id)
        raw = await tg_file.download_as_bytearray()
        lines = [l.strip() for l in raw.decode("utf-8").splitlines() if l.strip()]
        if not lines:
            await update.message.reply_text("⚠️ *Empty file\\!*", parse_mode=ParseMode.MARKDOWN_V2)
            return
        await process_input(update, context, lines)
    except Exception as e:
        logger.error("file err: %s\n%s", e, traceback.format_exc())
        await update.message.reply_text(f"❌ *File Error:* `{esc(str(e))}`", parse_mode=ParseMode.MARKDOWN_V2)

async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_banned(update.effective_user.id): return
    if not update.message or not update.message.text: return
    uid = update.effective_user.id
    if not is_verified(uid):
        await update.message.reply_text("🔒 Please verify first\\. Tap /start", parse_mode=ParseMode.MARKDOWN_V2)
        return
    st = user_states.get(uid, {})
    if not st.get("mode"): return
    text = update.message.text.strip()
    if text.startswith("/"): return
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines: return
    await process_input(update, context, lines)

# ──────────────────────────────────────────────
#  MAIN
# ──────────────────────────────────────────────
if __name__ == "__main__":
    logger.info("Starting bot...")
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("license", cmd_license))
    app.add_handler(CommandHandler("redeem", cmd_redeem))
    app.add_handler(CommandHandler("key", cmd_key))
    app.add_handler(CommandHandler("ban", cmd_ban))
    app.add_handler(CommandHandler("revoke", cmd_revoke))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.Document.FileExtension("txt"), file_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    logger.info("Bot ready — polling...")
    app.run_polling(drop_pending_updates=True)
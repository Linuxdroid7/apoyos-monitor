#!/usr/bin/env python3
"""
Apoyos al Día — official-source monitor.

Checks official pages every few minutes, finds NEW links (comunicados, DOF notes),
flags the ones with payment/beca keywords, and sends a Telegram alert.
It never publishes anything: a human verifies, then updates the calendar JSON.

Usage:
  export TELEGRAM_BOT_TOKEN=123:abc      # from @BotFather
  export TELEGRAM_CHAT_ID=123456789      # your chat or group id
  python3 monitor.py --once              # one pass (use with cron)
  python3 monitor.py --loop 180          # check every 180 s
  python3 monitor.py --once --dry-run    # print alerts, don't send

First run only SEEDS the state file (no alerts), so you don't get 200 old links.
"""
import argparse, hashlib, json, os, re, sys, time, unicodedata
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ---------- CONFIG: edit sources here ----------
# include: regex a link's href must match to count as an "item" on that page.
# Check each page once in a browser and adjust if a source returns 0 items.
SOURCES = [
    {"name": "Bienestar · comunicados",
     "url": "https://www.gob.mx/bienestar/archivo/prensa",
     "include": r"/bienestar/prensa/"},
    {"name": "Becas Benito Juárez · comunicados",
     "url": "https://www.gob.mx/becasbenitojuarez/archivo/prensa",
     "include": r"/becasbenitojuarez/prensa/"},
    {"name": "Presidencia · versiones estenográficas (Mañanera)",
     "url": "https://www.gob.mx/presidencia/es/archivo/articulos",
     "include": r"/presidencia/(es/)?articulos/"},
    {"name": "Diario Oficial · edición del día",
     "url": "https://dof.gob.mx/",          # no "www": that record doesn't resolve
     "include": r"nota_detalle\.php"},
]

# Hosts rewritten in alert links (www.dof.gob.mx doesn't resolve reliably).
LINK_HOST_FIX = {"://www.dof.gob.mx": "://dof.gob.mx"}

HIGH = ["calendario", "pago", "deposito", "dispersion", "pension", "monto",
        "aumento", "adelanto", "letra", "apellido"]
MEDIUM = ["beca", "rita cetina", "benito juarez", "mujeres bienestar",
          "discapacidad", "convocatoria", "registro", "resultados",
          "reglas de operacion", "jovenes construyendo", "guardia nacional"]

GENERIC_LINK_TEXT = {"continuar leyendo", "leer mas", "ver mas", "mas informacion", "ver nota"}

STATE_FILE = os.environ.get("MONITOR_STATE", "seen.json")
FAIL_ALERT_AFTER = 3          # consecutive failures before a "source down" alert
TIMEOUT = 20
HEADERS = {"User-Agent": "Mozilla/5.0 (ApoyosAlDia monitor; contacto: [tu correo])",
           "Accept-Language": "es-MX,es;q=0.9"}
# -----------------------------------------------

# ---------- DNS fallback (DNS-over-HTTPS) ----------
# Some routers/ISPs can't resolve certain .gob.mx hosts (e.g. dof.gob.mx).
# If normal DNS fails, ask Cloudflare / Google over HTTPS instead.
# No Windows settings to change. TLS still checks the real hostname.
import socket
_orig_getaddrinfo = socket.getaddrinfo
_doh_cache = {}
DOH_ENDPOINTS = ["https://1.1.1.1/dns-query", "https://8.8.8.8/resolve"]


def _doh_lookup(host):
    if host in _doh_cache:
        return _doh_cache[host]
    for ep in DOH_ENDPOINTS:
        try:
            r = requests.get(ep, params={"name": host, "type": "A"},
                             headers={"accept": "application/dns-json"}, timeout=10)
            ips = [a["data"] for a in r.json().get("Answer", []) if a.get("type") == 1]
            if ips:
                _doh_cache[host] = ips
                return ips
        except Exception:
            continue
    return []


def _getaddrinfo(host, port, *args, **kwargs):
    try:
        return _orig_getaddrinfo(host, port, *args, **kwargs)
    except socket.gaierror:
        ips = _doh_lookup(host) if isinstance(host, str) else []
        if not ips:
            raise
        print(f"(DNS fallback: {host} -> {ips[0]})", file=sys.stderr)
        return _orig_getaddrinfo(ips[0], port, *args, **kwargs)


socket.getaddrinfo = _getaddrinfo
# ----------------------------------------------------


def norm(text: str) -> str:
    """lowercase + strip accents so 'Depósito' matches 'deposito'."""
    t = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in t if not unicodedata.combining(c))


def priority(title: str):
    t = norm(title)
    hits_high = [k for k in HIGH if k in t]
    hits_med = [k for k in MEDIUM if k in t]
    if hits_high:
        return "ALTA", hits_high + hits_med
    if hits_med:
        return "MEDIA", hits_med
    return None, []


def extract_items(html: str, base_url: str, include: str):
    """Return [(title, absolute_url)] for links matching `include`, de-duplicated."""
    # gob.mx builds its list with JavaScript strings: unescape \" \/ \n first
    html = html.replace('\\"', '"').replace("\\/", "/").replace("\\n", "\n")
    html = re.sub(r"</?script[^>]*>", " ", html, flags=re.I)  # parse markup built in JS too
    soup = BeautifulSoup(html, "html.parser")
    pat = re.compile(include)
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        # gob.mx archive pages put the list inside escaped HTML, so hrefs
        # arrive as \"/bienestar/prensa/...?idiom=es\" — clean that up.
        href = a["href"].replace('\\"', "").replace("\\", "").strip().strip("\"'")
        if not pat.search(href):
            continue
        url = urljoin(base_url, href).split("?idiom=")[0]
        for bad, good in LINK_HOST_FIX.items():
            url = url.replace(bad, good)
        title = " ".join(a.get_text(" ", strip=True).split())
        if len(title) < 25 or norm(title) in GENERIC_LINK_TEXT:
            # "Continuar leyendo"-style link: take the headline of its card
            card = a.find_parent(["article", "li"]) or a.parent
            h = card.find(["h2", "h3", "h4"]) if card else None
            title = " ".join(h.get_text(" ", strip=True).split()) if h else ""
        if not title or len(title) > 300:
            # last resort: the URL slug is the headline on gob.mx
            title = url.rstrip("/").rsplit("/", 1)[-1].split("?")[0].replace("-", " ").capitalize()
        if url in seen:
            continue
        seen.add(url)
        out.append((title, url))
    return out


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"seen": {}, "fails": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def send_telegram(text: str, dry_run: bool):
    if dry_run:
        print("---- ALERT ----\n" + text + "\n")
        return
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Missing TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID; alert printed instead:\n" + text)
        return
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": text, "disable_web_page_preview": True},
                      timeout=TIMEOUT)
    if r.status_code != 200:
        print(f"Telegram error {r.status_code}: {r.text[:200]}", file=sys.stderr)


def check_source(src, state, dry_run):
    name = src["name"]
    key = hashlib.sha1(src["url"].encode()).hexdigest()[:12]
    try:
        r = requests.get(src["url"], headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        items = extract_items(r.text, src["url"], src["include"])
    except Exception as e:
        n = state["fails"].get(key, 0) + 1
        state["fails"][key] = n
        print(f"[{name}] error ({n}): {e}", file=sys.stderr)
        if n == FAIL_ALERT_AFTER:
            send_telegram(f"[FUENTE CAÍDA] {name}\n{src['url']}\n{n} fallos seguidos: {e}", dry_run)
        return
    if state["fails"].get(key, 0) >= FAIL_ALERT_AFTER:
        send_telegram(f"[FUENTE OK] {name} responde otra vez.", dry_run)
    state["fails"][key] = 0

    if not items:
        print(f"[{name}] 0 items: check the 'include' pattern for this source", file=sys.stderr)
        return

    seen = set(state["seen"].get(key, []))
    first_run = key not in state["seen"]
    new = [(t, u) for t, u in items if u not in seen]

    if not first_run:
        for title, url in new:
            level, hits = priority(title + " " + url.rsplit("/", 1)[-1].replace("-", " "))
            if level is None:
                continue  # new but irrelevant: stored, not alerted
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            send_telegram(f"[{level}] {name}\n{title}\n{url}\nPalabras: {', '.join(hits)}\nDetectado: {now}\n"
                          f"→ Verifica en la fuente y actualiza el JSON del calendario.", dry_run)
    # keep the most recent 500 urls per source
    state["seen"][key] = list(dict.fromkeys([u for _, u in items] + list(seen)))[:500]
    print(f"[{name}] {len(items)} items, {0 if first_run else len(new)} new{' (seeded)' if first_run else ''}")


def run_once(dry_run):
    state = load_state()
    for src in SOURCES:
        check_source(src, state, dry_run)
    save_state(state)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", type=int, metavar="SECONDS")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.loop:
        while True:
            run_once(a.dry_run)
            time.sleep(max(60, a.loop))  # never hammer gov sites faster than 1/min
    else:
        run_once(a.dry_run)


if __name__ == "__main__":
    main()

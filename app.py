"""
TT Dashboard – Flask Web-App
============================
Scrapt XTTV automatisch alle 4 Stunden und stellt das Dashboard
als Website bereit. Läuft auf Railway (kostenlos).
"""

import requests
from bs4 import BeautifulSoup
import json
import os
import re
import threading
import time
from datetime import datetime
from flask import Flask, render_template, jsonify, request, Response
import hmac

# curl_cffi kann den TLS-/HTTP2-Fingerprint eines echten Chrome nachahmen.
# Viele Bot-Schutz-Systeme blockieren 'requests' schon anhand dieses Fingerprints.
try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

app = Flask(__name__)
# Importierte Seiten (Liga + Spiele) können groß sein -> Formularlimits anheben
app.config["MAX_FORM_MEMORY_SIZE"] = 20_000_000
app.config["MAX_CONTENT_LENGTH"]   = 30_000_000

# ─── Konfiguration ─────────────────────────────────────────────────────────────

LIGA_ID_DEFAULT = 8825          # Bekannte Liga-ID als Startpunkt
BASE_URL    = "https://oettv.xttv.at/ed/index.php"
VEREIN_KÜRZEL   = "SWER"
TEAM_KÜRZEL = "SWER2"
ENCODING    = "iso-8859-1"
UPDATE_INTERVALL_STUNDEN = 4
LIGA_ID_SUCHBEREICH = 30        # Wie viele IDs rund um die bekannte ID durchsuchen
AUTO_LIGA_SUCHE = False

# Cloudflare Turnstile blockiert automatische Abrufe. Daher standardmäßig KEIN
# Auto-Scraping, sondern Import: Du bestehst die Prüfung im Browser und schickst
# die Seiten per Lesezeichen an /import. Auto-Scraping nur mit AUTO_SCRAPE=1.
AUTO_SCRAPE  = os.environ.get("AUTO_SCRAPE", "0") == "1"
# Geheimes Passwort für /import (auf Render als Umgebungsvariable setzen!)
IMPORT_TOKEN = os.environ.get("IMPORT_TOKEN", "")

VERLAUF_PFAD = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "tt_verlauf.json")
SNAPSHOT_PFAD = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "tt_snapshot.json")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "de-AT,de;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

MIN_ABSTAND_SEKUNDEN = 1.0      # Pause zwischen Requests (wirkt weniger bot-artig)

# ─── Globaler Daten-Cache ───────────────────────────────────────────────────────

_cache = {
    "tabelle":    [],
    "rangliste":  [],
    "vergangene": [],
    "kuenftige":  [],
    "verlauf":    [],
    "zuletzt":    None,
    "fehler":     None,
    "liga_id":    LIGA_ID_DEFAULT,
    "liga_name":  "",
}
_cache_lock = threading.Lock()

# ─── Scraping-Hilfsfunktionen ──────────────────────────────────────────────────

class BotSchutzFehler(Exception):
    """Die Seite hat statt der Daten eine Bot-Prüfung/Sperrseite geliefert."""


_session = requests.Session()
_session.headers.update(HEADERS)
_letzter_request = 0.0
_fetch_lock = threading.Lock()

BOT_MARKER = (
    "just a moment", "cf-chl", "challenge-platform", "cf-turnstile",
    "captcha", "verify you are human", "are you a robot", "ddos-guard",
    "access denied", "enable javascript and cookies", "attention required",
)


def _ist_bot_schutz(status: int, text: str) -> bool:
    if status in (403, 429, 503):
        return True
    probe = text[:6000].lower()
    return any(m in probe for m in BOT_MARKER)


def _http_get(url: str, params: dict = None):
    """
    Versucht zuerst normal (requests + Session, behält Cookies), und bei einer
    Bot-Sperre nochmal mit Chrome-TLS-Fingerprint (curl_cffi).
    Gibt (status, text) zurück.
    """
    r = _session.get(url, params=params, timeout=20, headers={"Referer": url})
    text = r.content.decode(ENCODING, errors="replace")
    if not _ist_bot_schutz(r.status_code, text):
        return r.status_code, text

    if cffi_requests is not None:
        print(f"  Bot-Schutz erkannt (HTTP {r.status_code}) – versuche Chrome-Impersonation")
        r2 = cffi_requests.get(url, params=params, impersonate="chrome",
                               timeout=20, headers={"Accept-Language": "de-AT,de;q=0.9"})
        text2 = r2.content.decode(ENCODING, errors="replace")
        return r2.status_code, text2

    return r.status_code, text


def fetch(url: str, params: dict = None) -> BeautifulSoup:
    global _letzter_request
    with _fetch_lock:
        wartezeit = MIN_ABSTAND_SEKUNDEN - (time.time() - _letzter_request)
        if wartezeit > 0:
            time.sleep(wartezeit)
        status, text = _http_get(url, params)
        _letzter_request = time.time()

    if _ist_bot_schutz(status, text):
        auszug = re.sub(r"\s+", " ", BeautifulSoup(text, "html.parser").get_text(" ", strip=True))[:200]
        raise BotSchutzFehler(f"Bot-Schutz blockiert den Zugriff (HTTP {status}): {auszug}")
    return BeautifulSoup(text, "html.parser")

def safe_text(el) -> str:
    if el is None:
        return ""
    return el.get_text(separator=" ", strip=True)

# ─── Scraper ────────────────────────────────────────────────────────────────────

def finde_aktuelle_liga_id(bekannte_id: int) -> tuple:
    """
    Prüft ob TEAM_KÜRZEL (exakt, z.B. "SWER2") noch in der bekannten Liga ist.
    Nur wenn AUTO_LIGA_SUCHE = True: sucht bei Nichtfinden in benachbarten IDs.
    Gibt (liga_id, liga_name) zurück.
    """
    if not AUTO_LIGA_SUCHE:
        return bekannte_id, ""

    def pruefe_liga(lid: int):
        """
        Rückgabe:
          - Liga-Name (str)  -> Team ist in dieser Liga
          - ""               -> Seite geladen, Team ist NICHT drin
          - None             -> Netzfehler, keine Aussage möglich
        """
        try:
            soup = fetch(BASE_URL, {"lid": lid})
        except Exception:
            return None
        for row in soup.find_all("tr"):
            zellen = row.find_all("td")
            if len(zellen) < 4:
                continue
            if zellen[1].get("data-msrangsort"):
                kürzel = safe_text(zellen[3]).strip()
                # EXAKTER Vergleich, kein Teilstring (sonst matcht SWER1/SWER3 auch)
                if kürzel.upper() == TEAM_KÜRZEL.upper():
                    titel = soup.find("title")
                    return (safe_text(titel).strip() if titel else "") or str(lid)
        return ""

    # Zuerst bekannte ID prüfen
    ergebnis = pruefe_liga(bekannte_id)

    # Netzfehler: NICHT in Nachbarligen suchen, sondern ID behalten
    if ergebnis is None:
        print(f"Liga {bekannte_id} nicht erreichbar – behalte bekannte ID")
        return bekannte_id, ""
    if ergebnis:
        return bekannte_id, ergebnis

    print(f"{TEAM_KÜRZEL} nicht in Liga {bekannte_id} – suche in benachbarten IDs...")
    for offset in range(1, LIGA_ID_SUCHBEREICH + 1):
        for kandidat in (bekannte_id + offset, bekannte_id - offset):
            name = pruefe_liga(kandidat)
            if name:  # None (Fehler) und "" (nicht drin) werden übersprungen
                print(f"{TEAM_KÜRZEL} gefunden in Liga {kandidat}: {name}")
                return kandidat, name

    print(f"{TEAM_KÜRZEL} in keiner benachbarten Liga gefunden – behalte bekannte ID")
    return bekannte_id, ""


def lade_ligatabelle(liga_id: int = LIGA_ID_DEFAULT, soup=None) -> list:
    """
    Mannschaftstabelle scrapen.
    XTTV-Struktur (15 Zellen pro Teamzeile, keine Links in der Zeile):
      td[0] img (Aufsteiger/Absteiger Icon)
      td[1] Rang ("1.")  ← hat data-msrangsort Attribut
      td[2] Mannschaftsname
      td[3] Kürzel (z.B. "SWER2")
      td[4] Sp  td[5] S  td[6] U  td[7] N
      td[8] Sp-V+  td[9] ":"  td[10] Sp-V-
      td[11] Sz-V+  td[12] ":"  td[13] Sz-V-
      td[14] P
    """
    if soup is None:
        soup = fetch(BASE_URL, {"lid": liga_id})
    tabelle = []

    for row in soup.find_all("tr"):
        zellen = row.find_all("td")
        if len(zellen) < 15:
            continue

        # Teamzeile erkennen: td[1] hat data-msrangsort Attribut
        rang_cell = zellen[1]
        if not rang_cell.get("data-msrangsort"):
            continue

        rang_text = safe_text(rang_cell).strip().rstrip(".")
        if not rang_text.isdigit():
            continue
        rang = int(rang_text)

        name   = safe_text(zellen[2]).strip()
        kürzel = safe_text(zellen[3]).strip()
        if not kürzel:
            continue

        def to_int(zelle):
            t = safe_text(zelle).strip()
            return int(t) if t.isdigit() else 0

        tabelle.append({
            "rang":     rang,
            "name":     name,
            "kürzel":   kürzel,
            "sp":       to_int(zellen[4]),
            "s":        to_int(zellen[5]),
            "u":        to_int(zellen[6]),
            "n":        to_int(zellen[7]),
            "p":        to_int(zellen[14]),
            # Exakter Vergleich mit dem Mannschaftskürzel (SWER2)
            "ist_swer": kürzel.upper() == TEAM_KÜRZEL.upper(),
        })

    return sorted(tabelle, key=lambda x: x["rang"])

def lade_einzelrangliste(liga_id: int = LIGA_ID_DEFAULT, soup=None) -> list:
    """
    Einzelrangliste scrapen – gewertete UND nicht-gewertete Spieler.

    XTTV-Struktur:
    - Gewertete Spieler: 1. TD = "N." (Rang), dann Spieler-Link, PassNr, Verein-Link,
                         Einsätze, Siege, ":", Niederlagen, RC-Link, ±, Abweichung, AK
    - Nicht-gewertete:   1. TD ist LEER oder enthält kein Rang-Muster,
                         aber Zeile hat trotzdem einen spid= Link
    """
    if soup is None:
        soup = fetch(BASE_URL, {"lid": liga_id})
    spieler = []
    rang_fake = 9000  # Für nicht-gewertete: hoher Fake-Rang zum Sortieren

    for row in soup.find_all("tr"):
        # Muss Spieler-Link haben
        spieler_link = row.find("a", href=lambda h: h and "spid=" in h and "uebersicht=" in h)
        if not spieler_link:
            continue

        name = safe_text(spieler_link)
        if not name or len(name) < 3:
            continue

        zellen = row.find_all("td")
        texts  = [safe_text(z) for z in zellen]
        if not texts:
            continue

        # Rang bestimmen
        rang_text  = texts[0].strip().rstrip(".")
        nicht_gewertet = False
        if rang_text.isdigit():
            rang = int(rang_text)
        else:
            # Nicht-gewertet: erste Zelle leer oder kein Rang
            nicht_gewertet = True
            rang = rang_fake
            rang_fake += 1

        # Verein
        verein_link = row.find("a", href=lambda h: h and "tid=" in (h or "") and "do=spiele" not in (h or ""))
        verein = safe_text(verein_link) if verein_link else ""

        # Einsätze: 5. Zelle (Index 4), muss reine Zahl sein
        einsätze = 0
        if len(texts) > 4 and texts[4].isdigit():
            einsätze = int(texts[4])

        # Siege und Niederlagen: Zelle mit ":" dazwischen
        s, n = 0, 0
        for i, t in enumerate(texts):
            if t.strip() == ":" and 0 < i < len(texts) - 1:
                try:
                    s = int(texts[i - 1])
                    n = int(texts[i + 1])
                    break
                except ValueError:
                    pass

        # RC-Rating + Player-ID: Link zu ratingscentral
        rc = ""
        rc_player_id = ""
        rc_link = row.find("a", href=lambda h: h and "ratingscentral" in (h or ""))
        if rc_link:
            rc_text = rc_link.get_text(strip=True)
            if rc_text.isdigit() and len(rc_text) in (3, 4):
                rc = rc_text
            pid_m = re.search(r"PlayerID=(\d+)", rc_link.get("href", ""))
            if pid_m:
                rc_player_id = pid_m.group(1)
        # Fallback: erste 3-4-stellige Zahl > 500 in den Zellen
        if not rc:
            for t in texts:
                t2 = t.strip()
                if t2.isdigit() and 3 <= len(t2) <= 4 and int(t2) > 500:
                    rc = t2
                    break

        spieler.append({
            "rang":           rang,
            "name":           name,
            "verein":         verein,
            "einsätze":       einsätze,
            "siege":          s,
            "niederl":        n,
            "rc":             rc,
            "rc_player_id":   rc_player_id,
            # Die Rangliste zeigt nur das Vereinskürzel (SWER), nicht SWER2
            "ist_swer":       verein.upper() == VEREIN_KÜRZEL.upper(),
            "ist_ich":        False,
            "win_pct":        round(s / (s + n) * 100, 1) if (s + n) > 0 else 0.0,
            "nicht_gewertet": nicht_gewertet,
        })

    return spieler

def _parse_spiele_seite(soup, alle: list):
    for item in soup.select("li, tr"):
        text = safe_text(item)
        m = re.search(r"(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})", text)
        if not m:
            continue
        try:
            dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%d.%m.%Y %H:%M")
        except ValueError:
            continue
        mm = re.search(r"([A-Z]{3,5}\d?)\s*-\s*([A-Z]{3,5}\d?)", text)
        if not mm:
            continue
        heim, gast = mm.group(1), mm.group(2)
        rest = text[mm.end():]
        erg = re.search(r"\b(\d{1,2}):(\d{1,2})\b", rest)
        ergebnis = f"{erg.group(1)}:{erg.group(2)}" if erg else ""
        # Exakter Vergleich: nur SWER2, nicht SWER1/SWER3
        swer = TEAM_KÜRZEL.upper() in (heim.upper(), gast.upper())
        alle.append({
            "datum": dt.strftime("%a %d.%m.%Y"),
            "zeit":  m.group(2),
            "heim":  heim,
            "gast":  gast,
            "ergebnis": ergebnis,
            "swer":  swer,
            "ts":    dt.timestamp(),
            "_dt":   dt,
        })

def lade_spiele(liga_id: int = LIGA_ID_DEFAULT) -> tuple:
    alle  = []
    jetzt = datetime.now()
    params_base = {"do": "spiele", "lid": liga_id, "zeit": "alle"}
    soup = fetch(BASE_URL, params_base)
    _parse_spiele_seite(soup, alle)
    # Pagination erkennen: "Seite 1 von X"
    seiten_text = soup.get_text()
    pm = re.search(r"Seite\s+\d+\s+von\s+(\d+)", seiten_text)
    if pm:
        gesamt = int(pm.group(1))
        for seite in range(2, gesamt + 1):
            soup2 = fetch(BASE_URL, {**params_base, "seite": seite})
            _parse_spiele_seite(soup2, alle)
    return _spiele_trennen(alle)


def _spiele_trennen(alle: list) -> tuple:
    """Dedupliziert, sortiert und teilt in vergangene / künftige Spiele."""
    jetzt = datetime.now()
    # Deduplizieren
    seen, unique = set(), []
    for s in alle:
        key = (s["datum"], s["heim"], s["gast"])
        if key not in seen:
            seen.add(key)
            unique.append(s)
    unique.sort(key=lambda x: x["ts"])
    vergangene = [s for s in unique if s["_dt"] < jetzt]
    kuenftige  = [s for s in unique if s["_dt"] >= jetzt]
    for s in unique:
        del s["_dt"]
    return vergangene, kuenftige


def lade_spiele_aus_html(htmls: list) -> tuple:
    """Wie lade_spiele, aber aus bereits vorhandenem HTML (Import statt Download)."""
    alle = []
    for h in htmls:
        _parse_spiele_seite(BeautifulSoup(h, "html.parser"), alle)
    return _spiele_trennen(alle)

# ─── Verlauf ────────────────────────────────────────────────────────────────────

def lade_verlauf() -> list:
    if not os.path.exists(VERLAUF_PFAD):
        return []
    try:
        with open(VERLAUF_PFAD, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []

def lade_rc_history(rc_player_id: str, name: str) -> list:
    """Historische RC-Werte von RatingsCentral.com scrapen."""
    if not rc_player_id:
        return []
    try:
        r = requests.get(
            "https://www.ratingscentral.com/PlayerHistory.php",
            params={"PlayerID": rc_player_id},
            headers=HEADERS, timeout=15
        )
        soup = BeautifulSoup(r.text, "html.parser")
        eintraege = []
        for row in soup.find_all("tr"):
            zellen = row.find_all("td")
            if len(zellen) < 5:
                continue
            datum_text = safe_text(zellen[0]).strip()
            if not re.match(r"\d{4}-\d{2}-\d{2}$", datum_text):
                continue
            rating_text = safe_text(zellen[4]).strip()
            rm = re.match(r"(\d+)", rating_text)
            if not rm:
                continue
            try:
                datum_dt = datetime.strptime(datum_text, "%Y-%m-%d")
            except ValueError:
                continue
            eintraege.append({
                "name":    name,
                "datum":   datum_dt.strftime("%d.%m.%Y"),
                "zeit":    "00:00",
                "rc":      int(rm.group(1)),
                "siege":   0,
                "niederl": 0,
                "ts":      datum_dt.timestamp(),
            })
        return sorted(eintraege, key=lambda x: x["ts"])
    except Exception as e:
        print(f"RC-History Fehler ({name}): {e}")
        return []


def backfill_verlauf(verlauf: list, spieler: list) -> list:
    """Für SWER-Spieler ohne Verlauf historische Daten von RatingsCentral holen."""
    geaendert = False
    for sp in spieler:
        if not sp.get("ist_swer") or not sp.get("rc_player_id"):
            continue
        eigene = [e for e in verlauf if e.get("name") == sp["name"]]
        if len(eigene) >= 3:
            continue  # genug Daten vorhanden
        print(f"  Backfill RC-History für {sp['name']} (ID={sp['rc_player_id']})...")
        historisch = lade_rc_history(sp["rc_player_id"], sp["name"])
        if not historisch:
            continue
        existierende_ts = {e["ts"] for e in verlauf if e.get("name") == sp["name"]}
        neu = [h for h in historisch if h["ts"] not in existierende_ts]
        verlauf.extend(neu)
        geaendert = True
        print(f"  → {len(neu)} Einträge hinzugefügt")
    if geaendert:
        verlauf.sort(key=lambda x: x["ts"])
        try:
            with open(VERLAUF_PFAD, "w", encoding="utf-8") as f:
                json.dump(verlauf, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"Verlauf-Speicherfehler nach Backfill: {e}")
    return verlauf


def speichere_verlauf_spieler(verlauf: list, name: str, rc: str, siege: int, niederl: int) -> list:
    """RC-Verlauf pro Spieler speichern."""
    if not rc or not rc.isdigit():
        return verlauf
    jetzt  = datetime.now()
    rc_int = int(rc)
    # Letzten Eintrag dieses Spielers suchen
    eigene = [e for e in verlauf if e.get("name") == name]
    if eigene:
        letzter = eigene[-1]
        letztes_dt = datetime.strptime(
            letzter["datum"] + " " + letzter["zeit"], "%d.%m.%Y %H:%M"
        )
        diff_h = (jetzt - letztes_dt).total_seconds() / 3600
        if letzter["rc"] == rc_int and diff_h < 6:
            return verlauf
    verlauf.append({
        "name":    name,
        "datum":   jetzt.strftime("%d.%m.%Y"),
        "zeit":    jetzt.strftime("%H:%M"),
        "rc":      rc_int,
        "siege":   siege,
        "niederl": niederl,
        "ts":      jetzt.timestamp(),
    })
    try:
        with open(VERLAUF_PFAD, "w", encoding="utf-8") as f:
            json.dump(verlauf, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Verlauf-Speicherfehler: {e}")
    return verlauf


def speichere_verlauf(verlauf, rc, siege, niederl):
    """Legacy-Wrapper."""
    return verlauf

# ─── Cache-Updater ──────────────────────────────────────────────────────────────

def speichere_snapshot():
    """Letzten Datenstand als JSON sichern (überlebt Neustarts, solange das Dateisystem bleibt)."""
    with _cache_lock:
        daten = {k: _cache[k] for k in ("tabelle", "rangliste", "vergangene",
                                        "kuenftige", "liga_id", "liga_name", "zuletzt")}
    try:
        with open(SNAPSHOT_PFAD, "w", encoding="utf-8") as f:
            json.dump(daten, f, ensure_ascii=False)
    except Exception as e:
        print(f"Snapshot-Speicherfehler: {e}")


def lade_snapshot():
    if not os.path.exists(SNAPSHOT_PFAD):
        return
    try:
        with open(SNAPSHOT_PFAD, "r", encoding="utf-8") as f:
            daten = json.load(f)
        with _cache_lock:
            _cache.update(daten)
            _cache["verlauf"] = lade_verlauf()
            _cache["fehler"]  = None
        print(f"Snapshot geladen (Stand {daten.get('zuletzt')})")
    except Exception as e:
        print(f"Snapshot konnte nicht geladen werden: {e}")


def uebernehme_daten(tabelle, rangliste, vergangene, kuenftige, liga_id, liga_name=""):
    """Gemeinsamer Teil für Auto-Scrape UND Import: Verlauf pflegen, Cache setzen, sichern."""
    verlauf = lade_verlauf()
    # RC-History Backfill: fehlende Spieler von RatingsCentral nachladen
    verlauf = backfill_verlauf(verlauf, rangliste)
    for sp in [s for s in rangliste if s["ist_swer"] and s["rc"]]:
        verlauf = speichere_verlauf_spieler(verlauf, sp["name"], sp["rc"], sp["siege"], sp["niederl"])

    with _cache_lock:
        _cache["tabelle"]    = tabelle
        _cache["rangliste"]  = rangliste
        _cache["vergangene"] = vergangene
        _cache["kuenftige"]  = kuenftige
        _cache["verlauf"]    = verlauf
        _cache["liga_id"]    = liga_id
        _cache["liga_name"]  = liga_name
        _cache["zuletzt"]    = datetime.now().strftime("%d.%m.%Y %H:%M")
        _cache["fehler"]     = None
    speichere_snapshot()


def importiere_html(liga_html: str, spiele_htmls: list) -> str:
    """Wertet im Browser geholte Seiten aus. Wirft ValueError mit lesbarer Meldung."""
    if not liga_html.strip():
        raise ValueError("Es wurde keine Liga-Seite übermittelt.")
    if _ist_bot_schutz(200, liga_html) or any(_ist_bot_schutz(200, h) for h in spiele_htmls):
        raise ValueError("Die übermittelte Seite ist noch die Sicherheitsprüfung, nicht die Liga-Seite. "
                         "Erst die Prüfung auf oettv.xttv.at bestehen, dann nochmal klicken.")

    soup      = BeautifulSoup(liga_html, "html.parser")
    tabelle   = lade_ligatabelle(soup=soup)
    rangliste = lade_einzelrangliste(soup=soup)
    if not tabelle:
        raise ValueError("In der Liga-Seite wurde keine Ligatabelle gefunden "
                         "(falsche Seite oder geänderte Struktur).")

    with _cache_lock:
        liga_id    = _cache["liga_id"]
        liga_name  = _cache["liga_name"]
        vergangene = _cache["vergangene"]
        kuenftige  = _cache["kuenftige"]
    if spiele_htmls:
        vergangene, kuenftige = lade_spiele_aus_html(spiele_htmls)

    uebernehme_daten(tabelle, rangliste, vergangene, kuenftige, liga_id, liga_name)
    return (f"{len(tabelle)} Teams, {len(rangliste)} Spieler, "
            f"{len(vergangene)} gespielte und {len(kuenftige)} kommende Spiele übernommen.")


def aktualisiere_daten():
    """Auto-Scrape (nur mit AUTO_SCRAPE=1 – wird von Turnstile meist blockiert)."""
    print(f"[{datetime.now().strftime('%H:%M:%S')}] Lade Daten von XTTV...")
    try:
        with _cache_lock:
            bekannte_id = _cache["liga_id"]
        liga_id, liga_name = finde_aktuelle_liga_id(bekannte_id)

        # Liga-Seite nur EINMAL laden (Tabelle + Rangliste stehen auf derselben Seite)
        liga_soup = fetch(BASE_URL, {"lid": liga_id})
        tabelle   = lade_ligatabelle(liga_id, liga_soup)
        rangliste = lade_einzelrangliste(liga_id, liga_soup)
        if not tabelle:
            raise BotSchutzFehler("Keine Ligatabelle auf der Seite gefunden – "
                                  "Bot-Schutz oder geänderte Seitenstruktur")
        vergangene, kuenftige = lade_spiele(liga_id)
        uebernehme_daten(tabelle, rangliste, vergangene, kuenftige, liga_id, liga_name)
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Update OK")
    except Exception as e:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Fehler: {e}")
        with _cache_lock:
            _cache["fehler"] = str(e)


def hintergrund_updater():
    """Läuft als Thread und aktualisiert alle N Stunden."""
    while True:
        aktualisiere_daten()
        time.sleep(UPDATE_INTERVALL_STUNDEN * 3600)


# ─── Flask-Route ────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    with _cache_lock:
        data = dict(_cache)

    rangliste  = data["rangliste"]
    verlauf    = data["verlauf"]
    swer_spieler = [s for s in rangliste if s["ist_swer"]]
    # Nächstes SWER-Spiel
    swer_kuenftige = [s for s in data["kuenftige"] if s.get("swer")]
    naechstes_swer = swer_kuenftige[0] if swer_kuenftige else None
    # SWER-Kürzel aus Tabelle ermitteln
    swer_tabelle = [t for t in data["tabelle"] if t["ist_swer"]]
    swer_kuerzel = swer_tabelle[0]["kürzel"] if swer_tabelle else TEAM_KÜRZEL
    # Alle Mannschaftskürzel aus der Tabelle für Auswahl
    alle_kuerzel = json.dumps([{"k": t["kürzel"], "n": t["name"]} for t in data["tabelle"]])

    # Umlaute im Template-Kontext sicher machen (einsätze → einsaetze)
    for s in rangliste:
        s["einsaetze"] = s.get("einsätze", 0)
    for s in swer_spieler:
        s["einsaetze"] = s.get("einsätze", 0)

    # Verlauf-Kennzahlen
    letzter_rc    = verlauf[-1]["rc"] if verlauf else "–"
    vorheriger_rc = verlauf[-2]["rc"] if len(verlauf) >= 2 else (letzter_rc if letzter_rc != "–" else 0)
    rc_diff = (letzter_rc - vorheriger_rc) if isinstance(letzter_rc, int) else 0
    rc_diff_str   = (f"+{rc_diff}" if rc_diff > 0 else str(rc_diff)) if rc_diff != 0 else "±0"
    rc_diff_color = "#4ade80" if rc_diff > 0 else "#f87171" if rc_diff < 0 else "#6b7280"
    erster_eintrag = verlauf[0]["datum"] if verlauf else "–"

    # Chart-Daten
    chart_namen   = json.dumps([s["name"].split()[0] for s in swer_spieler])
    chart_siege   = json.dumps([s["siege"]   for s in swer_spieler])
    chart_niederl = json.dumps([s["niederl"] for s in swer_spieler])
    verlauf_labels  = json.dumps([e["datum"]   for e in verlauf])
    verlauf_rc_js   = json.dumps([e["rc"]      for e in verlauf])
    verlauf_siege   = json.dumps([e["siege"]   for e in verlauf])
    verlauf_niederl = json.dumps([e["niederl"] for e in verlauf])
    verlauf_alle_js = json.dumps(verlauf)
    alle_spiele_js  = json.dumps(data["vergangene"] + data["kuenftige"])
    rangliste_js    = json.dumps(rangliste)

    return render_template(
        "index.html",
        tabelle       = data["tabelle"],
        rangliste     = rangliste,
        swer_spieler  = swer_spieler,
        vergangene    = data["vergangene"],
        kuenftige     = data["kuenftige"],
        verlauf       = verlauf,
        zuletzt       = data["zuletzt"] or "noch nicht geladen",
        fehler        = data["fehler"],
        letzter_rc    = letzter_rc,
        rc_diff_str   = rc_diff_str,
        rc_diff_color = rc_diff_color,
        erster_eintrag = erster_eintrag,
        chart_namen   = chart_namen,
        chart_siege   = chart_siege,
        chart_niederl = chart_niederl,
        verlauf_labels  = verlauf_labels,
        verlauf_rc      = verlauf_rc_js,
        verlauf_alle    = verlauf_alle_js,
        alle_spiele     = alle_spiele_js,
        alle_kuerzel    = alle_kuerzel,
        alle_kuerzel_list = data['tabelle'],
        naechstes_swer  = naechstes_swer,
        swer_kuerzel    = swer_kuerzel,
        verlauf_siege   = verlauf_siege,
        verlauf_niederl = verlauf_niederl,
        rangliste_js    = rangliste_js,
        scraping_aktiv  = AUTO_SCRAPE,
    )



@app.route("/debug")
def debug():
    """Zeigt rohe Scraper-Ergebnisse zum Debuggen."""
    with _cache_lock:
        tabelle    = _cache["tabelle"]
        rangliste  = _cache["rangliste"]
        vergangene = _cache["vergangene"]
        kuenftige  = _cache["kuenftige"]
    lines = ["<pre style='font-family:monospace; font-size:12px;'>"]
    lines.append(f"=== LIGATABELLE ({len(tabelle)} Eintraege) ===\n")
    for t in tabelle:
        lines.append(f"  {t['rang']}. {t['kürzel']:8} {t['name'][:30]:30} Sp={t['sp']} S={t['s']} U={t['u']} N={t['n']} P={t['p']}\n")
    lines.append(f"\n=== RANGLISTE ({len(rangliste)} Spieler) ===\n")
    for s in rangliste[:40]:
        ng = " [n.g.]" if s['nicht_gewertet'] else ""
        lines.append(f"  {str(s['rang']):5} {s['name'][:25]:25} {s['verein']:6} {s['siege']}:{s['niederl']} RC={s['rc']}{ng}\n")
    lines.append(f"\n=== VERGANGENE SPIELE ({len(vergangene)}) – letzte 10 ===\n")
    for sp in vergangene[-10:]:
        lines.append(f"  {sp['datum']} {sp['zeit']}  heim='{sp['heim']}'  gast='{sp['gast']}'  {sp['ergebnis']}\n")
    lines.append(f"\n=== KUENFTIGE SPIELE ({len(kuenftige)}) ===\n")
    for sp in kuenftige[:10]:
        lines.append(f"  {sp['datum']} {sp['zeit']}  heim='{sp['heim']}'  gast='{sp['gast']}'\n")
    lines.append("</pre>")
    return "".join(lines)

BOOKMARKLET_TEMPLATE = (
    r"javascript:(async()=>{try{"
    r"if(location.hostname!=='oettv.xttv.at'){alert('Bitte zuerst oettv.xttv.at oeffnen und die Pruefung bestehen, dann erneut klicken.');return}"
    r"const B='https://oettv.xttv.at/ed/index.php',L=__LID__;"
    r"const get=async u=>{const r=await fetch(u,{credentials:'include'});return new TextDecoder('iso-8859-1').decode(await r.arrayBuffer())};"
    r"const liga=await get(B+'?lid='+L);"
    r"if(liga.indexOf('turnstile')>-1){alert('Pruefung noch nicht bestanden. Seite neu laden, Pruefung abwarten, nochmal klicken.');return}"
    r"const sp=[await get(B+'?do=spiele&lid='+L+'&zeit=alle')];"
    r"const m=sp[0].match(/Seite\s+\d+\s+von\s+(\d+)/);"
    r"if(m){for(let i=2;i<=+m[1];i++){sp.push(await get(B+'?do=spiele&lid='+L+'&zeit=alle&seite='+i))}}"
    r"const f=document.createElement('form');f.method='POST';f.action=__DASH__;"
    r"const add=(n,v)=>{const i=document.createElement('input');i.type='hidden';i.name=n;i.value=v;f.appendChild(i)};"
    r"add('token',__TOKEN__);add('liga',liga);sp.forEach(h=>add('spiele',h));"
    r"document.body.appendChild(f);f.submit();"
    r"}catch(e){alert('Fehler: '+e.message)}})();void 0"
)


def _import_seite(meldung=None, fehler=None, status=200):
    with _cache_lock:
        stand = _cache["zuletzt"]
    html = render_template(
        "import.html",
        meldung=meldung, fehler=fehler, stand=stand, liga_id=LIGA_ID_DEFAULT,
        token_gesetzt=bool(IMPORT_TOKEN),
        bookmarklet_tpl=BOOKMARKLET_TEMPLATE.replace("__LID__", str(LIGA_ID_DEFAULT)),
    )
    return html, status


@app.route("/import", methods=["GET", "POST"])
def import_route():
    if request.method == "GET":
        return _import_seite()

    if not IMPORT_TOKEN:
        return _import_seite(fehler="Auf dem Server ist keine Umgebungsvariable IMPORT_TOKEN gesetzt. "
                                    "Ohne sie ist der Import aus Sicherheitsgründen abgeschaltet.", status=403)
    token = request.form.get("token", "")
    if not hmac.compare_digest(token.encode("utf-8"), IMPORT_TOKEN.encode("utf-8")):
        return _import_seite(fehler="Falsches Passwort (IMPORT_TOKEN).", status=403)

    liga_html    = request.form.get("liga", "")
    spiele_htmls = [h for h in request.form.getlist("spiele") if h.strip()]
    try:
        meldung = importiere_html(liga_html, spiele_htmls)
    except ValueError as e:
        return _import_seite(fehler=str(e), status=400)
    except Exception as e:
        return _import_seite(fehler=f"Unerwarteter Fehler beim Auswerten: {e}", status=500)
    return _import_seite(meldung=meldung)


@app.route("/snapshot.json")
def snapshot_download():
    """Aktuellen Datenstand herunterladen (z. B. um ihn ins Repo zu legen)."""
    with _cache_lock:
        daten = {k: _cache[k] for k in ("tabelle", "rangliste", "vergangene",
                                        "kuenftige", "liga_id", "liga_name", "zuletzt")}
    return Response(json.dumps(daten, ensure_ascii=False), mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=tt_snapshot.json"})


@app.route("/debug/fetch")
def debug_fetch():
    """Zeigt, was der Server von XTTV wirklich zurückbekommt (Status + Anfang der Seite)."""
    import html
    try:
        status, text = _http_get(BASE_URL, {"lid": LIGA_ID_DEFAULT})
    except Exception as e:
        return f"<pre>Request-Fehler: {html.escape(str(e))}</pre>", 500
    info = (f"HTTP {status}\nBot-Schutz erkannt: {_ist_bot_schutz(status, text)}\n"
            f"curl_cffi verfügbar: {cffi_requests is not None}\nLänge: {len(text)} Zeichen\n\n")
    return "<pre style='white-space:pre-wrap'>" + html.escape(info + text[:3000]) + "</pre>"


@app.route("/api/status")
def status():
    with _cache_lock:
        return jsonify({
            "zuletzt":  _cache["zuletzt"],
            "spieler":  len(_cache["rangliste"]),
            "fehler":   _cache["fehler"],
        })




# ─── Start ──────────────────────────────────────────────────────────────────────

_thread_gestartet = False
_thread_lock = threading.Lock()

def starte_hintergrund_thread():
    """Thread einmalig starten – thread-safe."""
    global _thread_gestartet
    if not AUTO_SCRAPE:
        return
    with _thread_lock:
        if not _thread_gestartet:
            _thread_gestartet = True
            t = threading.Thread(target=hintergrund_updater, daemon=True)
            t.start()


lade_snapshot()   # Letzten Stand beim Start wiederherstellen (auch unter gunicorn)


@app.before_request
def sicherstelle_thread():
    """Beim ersten Request den Updater-Thread starten (funktioniert mit gunicorn)."""
    starte_hintergrund_thread()


if __name__ == "__main__":
    starte_hintergrund_thread()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, debug=False)

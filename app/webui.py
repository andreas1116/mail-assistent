"""
Weboberfläche für den Mail-Assistenten.

Läuft im selben Container wie das Hauptprogramm (eigener Thread) und nutzt nur die
Python-Standardbibliothek. Anmeldung mit Benutzername (WEB_BENUTZER, Standard „admin“)
und Passwort (WEB_PASSWORT); Sperre nach mehreren Fehlversuchen.
"""

from __future__ import annotations

import hashlib
import ipaddress
import hmac
import html
import json
import os
import secrets
import shutil
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import mail_assistent as ma

CSRF = secrets.token_urlsafe(32)
LOGO = Path(__file__).resolve().parent / "logo.png"
MAX_FORMULAR = 3_000_000

# --- Anmeldung -----------------------------------------------------------------
COOKIE = "ma_sitzung"
LEERLAUF = 2 * 3600  # Abmeldung nach 2 Stunden ohne Nutzung
DAUERHAFT = 30 * 86400  # „Angemeldet bleiben“
SPERR_FENSTER = 15 * 60
MAX_FEHLER_IP = 5  # Fehlversuche je Gerät innerhalb von 15 Minuten
MAX_FEHLER_GESAMT = 20  # Fehlversuche insgesamt innerhalb von 15 Minuten
SITZUNGEN: dict[str, dict] = {}
FEHLVERSUCHE: dict[str, list[float]] = {}
ANMELDE_SPERRE = threading.Lock()


def _gleich(a: str, b: str) -> bool:
    return hmac.compare_digest(hashlib.sha256(a.encode()).digest(), hashlib.sha256(b.encode()).digest())


def _fehler_aufraeumen(jetzt: float) -> None:
    for ip in list(FEHLVERSUCHE):
        FEHLVERSUCHE[ip] = [t for t in FEHLVERSUCHE[ip] if jetzt - t < SPERR_FENSTER]
        if not FEHLVERSUCHE[ip]:
            del FEHLVERSUCHE[ip]


def gesperrt_bis(ip: str) -> float:
    """Zeitpunkt, bis zu dem Anmeldungen von dieser Adresse gesperrt sind (0 = frei)."""
    jetzt = time.time()
    with ANMELDE_SPERRE:
        _fehler_aufraeumen(jetzt)
        eigene = FEHLVERSUCHE.get(ip, [])
        if len(eigene) >= MAX_FEHLER_IP:
            return eigene[-MAX_FEHLER_IP] + SPERR_FENSTER
        alle = sorted(t for liste in FEHLVERSUCHE.values() for t in liste)
        if len(alle) >= MAX_FEHLER_GESAMT:
            return alle[-MAX_FEHLER_GESAMT] + SPERR_FENSTER
    return 0.0

ANBIETER = ["anthropic", *ma.OPENAI_KOMPATIBEL]  # openai, gemini, mistral, groq, openrouter, ollama, andere
MODELL_VORSCHLAEGE = {
    "anthropic": ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
}
SERVER_VORSCHLAEGE = ["imap.strato.de", "imap.gmail.com", "imap.gmx.net", "imap.web.de", "imap.ionos.de"]


def e(wert) -> str:
    return html.escape("" if wert is None else str(wert), quote=True)


# ---------------------------------------------------------------------------
# Einstellungsdatei lesen und schreiben
# ---------------------------------------------------------------------------


def pw_feld(name: str, wert: str, platzhalter: str) -> str:
    """Passwortfeld mit gespeichertem Wert und „Auge“-Knopf zum Anzeigen."""
    return (
        f'<div class="pw"><input type="password" name="{name}" value="{e(wert)}" '
        f'autocomplete="new-password" placeholder="{e(platzhalter)}">'
        '<button type="button" class="auge" title="Anzeigen / verbergen" aria-label="Anzeigen / verbergen" '
        "onclick=\"var i=this.previousElementSibling;i.type=i.type==='password'?'text':'password';"
        "this.classList.toggle('offen')\">"
        '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2">'
        '<path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7S1 12 1 12z"/><circle cx="12" cy="12" r="3"/>'
        '<line class="strich" x1="3" y1="3" x2="21" y2="21"/></svg></button></div>'
    )


def toml_wert(w) -> str:
    if isinstance(w, bool):
        return "true" if w else "false"
    if isinstance(w, int):
        return str(w)
    if isinstance(w, list):
        return "[" + ", ".join(toml_wert(x) for x in w) + "]"
    return json.dumps(str(w), ensure_ascii=False)  # JSON-Strings sind gültige TOML-Strings


def toml_schreiben(roh: dict) -> str:
    teile = [
        "# Mail-Assistent – Einstellungen",
        "# Diese Datei wird von der Weboberfläche geschrieben. Sie kann auch von Hand bearbeitet werden.",
        "",
    ]
    for abschnitt in ("allgemein", "ki", "web"):
        if abschnitt in roh and isinstance(roh[abschnitt], dict):
            teile.append(f"[{abschnitt}]")
            teile += [f"{k} = {toml_wert(v)}" for k, v in roh[abschnitt].items()]
            teile.append("")
    for k in roh.get("ki_profil", []):
        teile.append("[[ki_profil]]")
        teile += [f"{s} = {toml_wert(v)}" for s, v in k.items()]
        teile.append("")
    for p in roh.get("postfach", []):
        teile.append("[[postfach]]")
        teile += [f"{k} = {toml_wert(v)}" for k, v in p.items()]
        teile.append("")
    return "\n".join(teile)


class Konfig:
    def __init__(self, pfad: Path):
        self.pfad = pfad
        self.sperre = threading.Lock()

    def lesen(self) -> dict:
        with open(self.pfad, "rb") as f:
            return tomllib.load(f)

    def text_speichern(self, text: str) -> None:
        tomllib.loads(text)  # prüfen, bevor etwas überschrieben wird
        with self.sperre:
            if self.pfad.exists():
                shutil.copy2(self.pfad, self.pfad.with_suffix(".toml.bak"))
            tmp = self.pfad.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(self.pfad)
        ma.LOG.info("Einstellungen über die Weboberfläche gespeichert.")
        if ma.STATUS.get("einstellungsfehler"):
            ma.pruefen_anstossen()  # nach behobenem Fehler nicht 5 Minuten warten
        else:
            ma.JETZT_PRUEFEN.set()  # Hauptschleife aufwecken: Sofort-Benachrichtigung neu abgleichen

    def speichern(self, roh: dict) -> None:
        self.text_speichern(toml_schreiben(roh))


# ---------------------------------------------------------------------------
# HTML-Gerüst
# ---------------------------------------------------------------------------

CSS = """
.pw{display:flex;gap:.3rem;align-items:stretch}.pw input{flex:1;min-width:0}
.pw .auge{padding:0 .55rem;margin:0;display:flex;align-items:center;cursor:pointer}
.pw .auge .strich{display:none}.pw .auge.offen .strich{display:inline}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f6f4ef;color:#2b2b2b}
header{background:#3d2e12;color:#fff;padding:.7rem 1rem;display:flex;flex-wrap:wrap;gap:.3rem 1rem;align-items:center}
header b{font-size:1.1rem;margin-right:1rem}header a{color:#f5d27a;text-decoration:none;padding:.2rem .4rem;border-radius:4px}
header a.akt{background:#5c4519;color:#fff}header a.abmelden{margin-left:auto;color:#ddd}
.login{max-width:380px;margin:2rem auto}
.entwurf{border-top:1px solid #eee;padding:.45rem 0}.entwurf summary{cursor:pointer;display:flex;flex-wrap:wrap;gap:.2rem .8rem;align-items:baseline}
.entwurf .datum{color:#666;font-size:.9rem;min-width:8.5rem}.entwurf .betreff{font-weight:600;flex:1}.entwurf .an{color:#666;font-size:.9rem}
.entwurf pre{white-space:pre-wrap;word-break:break-word;background:#faf8f3;border-radius:6px;padding:.7rem;font-size:.9rem;margin:.5rem 0 0}
.marke{background:#c48a14;color:#fff;border-radius:4px;padding:0 .35rem;font-size:.75rem;font-weight:600;margin-left:.3rem}.klein{font-size:.85rem;color:#666}main{max-width:980px;margin:0 auto;padding:1rem}
.karte{background:#fff;border-radius:8px;padding:1rem 1.2rem;margin:0 0 1rem;box-shadow:0 1px 3px rgba(0,0,0,.08)}
h1{font-size:1.4rem;margin:.2rem 0 1rem}h2{font-size:1.1rem;margin:0 0 .7rem}
table{border-collapse:collapse;width:100%}td,th{padding:.4rem .5rem;border-bottom:1px solid #eee;text-align:left;vertical-align:top}
label{display:block;font-weight:600;margin:.7rem 0 .2rem}label.zeile{display:flex;gap:.5rem;align-items:center;font-weight:400}
input[type=text],input[type=password],input[type=number],select,textarea{width:100%;padding:.5rem;border:1px solid #ccc;border-radius:6px;font:inherit}
textarea{font-family:ui-monospace,Consolas,monospace;font-size:.9rem}
.knopf,button{background:#c48a14;color:#fff;border:0;border-radius:6px;padding:.55rem 1rem;font:inherit;cursor:pointer;margin:.6rem .4rem 0 0;text-decoration:none;display:inline-block}
button.grau{background:#777}button.rot{background:#b3261e}.hinweis{color:#666;font-size:.9rem;margin:.2rem 0}
.ok{color:#1b7a2f}.fehler{color:#b3261e}.warn{color:#b26a00}.meldung{padding:.7rem 1rem;border-radius:6px;margin-bottom:1rem;white-space:pre-wrap}
.meldung.ok{background:#e6f4ea}.meldung.fehler{background:#fce8e6}
pre{background:#faf9f6;border:1px solid #eee;border-radius:6px;padding:.7rem;white-space:pre-wrap;word-break:break-word;font-size:.85rem;margin:.3rem 0}
.log div{font-family:ui-monospace,Consolas,monospace;font-size:.82rem;padding:.1rem 0;border-bottom:1px solid #f3f3f3;word-break:break-word}
.zentrale{display:grid;grid-template-columns:1fr 1.2fr;gap:0 1rem;align-items:start}@media(max-width:800px){.zentrale{grid-template-columns:1fr}}
pre.mailtext{font-family:inherit;font-size:1rem;white-space:pre-wrap;word-break:break-word;background:#faf8f3;border-radius:6px;padding:.7rem;font-size:.9rem;max-height:60vh;overflow:auto}
textarea.antwort{font-family:inherit;font-size:1rem;line-height:1.4}
.raster{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:0 1rem}
details summary{cursor:pointer;font-weight:600;padding:.3rem 0}
"""

MENUE = [
    ("/", "Übersicht"),
    ("/entwuerfe", "Entwürfe"),
    ("/protokoll", "Protokoll"),
    ("/wissen", "Wissen"),
    ("/postfaecher", "Postfächer"),
    ("/einstellungen", "KI & Allgemein"),
    ("/probe", "Probelauf"),
]


def seite(titel: str, inhalt: str, aktiv: str = "", meldung: str = "", ok: bool = True, mit_menue: bool = True) -> bytes:
    menue = "".join(
        f'<a href="{u}" class="{"akt" if u == aktiv else ""}">{n}</a>' for u, n in MENUE
    ) + '<a href="/abmelden" class="abmelden">Abmelden</a>' if mit_menue else ""
    m = f'<div class="meldung {"ok" if ok else "fehler"}">{e(meldung)}</div>' if meldung else ""
    return (
        f'<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{e(titel)} – Mail-Assistent</title><link rel="icon" href="/logo.png"><style>{CSS}</style></head><body>' 
        f'<header><b><img src="/logo.png" alt="" width="26" height="26" style="vertical-align:-6px;margin-right:.4rem;border-radius:5px">Mail-Assistent</b>{menue}</header>' f"<main><h1>{e(titel)}</h1>{m}{inhalt}</main></body></html>"
    ).encode("utf-8")


def formular(ziel: str, inhalt: str, knopf: str = "", klasse: str = "", bestaetigen: str = "") -> str:
    b = f' onclick="return confirm({e(json.dumps(bestaetigen))})"' if bestaetigen else ""
    k = f'<button type="submit" class="{klasse}"{b}>{e(knopf)}</button>' if knopf else ""
    return (
        f'<form method="post" action="{e(ziel)}"><input type="hidden" name="csrf" value="{CSRF}">'
        f"{inhalt}{k}</form>"
    )


def protokoll_zeilen(ordner: Path, anzahl: int) -> list[str]:
    pfad = ordner / "protokoll.txt"
    if not pfad.exists():
        return []
    with open(pfad, "rb") as f:
        f.seek(0, os.SEEK_END)
        groesse = f.tell()
        f.seek(max(0, groesse - 400_000))
        zeilen = f.read().decode("utf-8", "replace").splitlines()
    return zeilen[-anzahl:]


def log_html(zeilen: list[str]) -> str:
    teile = []
    for z in reversed(zeilen):
        klasse = ""
        if " ERROR " in z:
            klasse = "fehler"
        elif " WARNING " in z:
            klasse = "warn"
        elif "Entwurf erstellt" in z:
            klasse = "ok"
        teile.append(f'<div class="{klasse}">{e(z)}</div>')
    return '<div class="log">' + ("".join(teile) or "<div>Noch keine Einträge.</div>") + "</div>"


# ---------------------------------------------------------------------------
# Seiten
# ---------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "MailAssistent"
    konfig: Konfig
    benutzer: str
    passwort: str

    # --- Grundfunktionen ------------------------------------------------

    def log_message(self, *args):  # keine Zugriffsprotokolle
        pass

    def client_ip(self) -> str:
        """Adresse des Geräts; hinter einem Proxy im Heimnetz (z. B. NGINX) aus X-Forwarded-For."""
        ip = self.client_address[0]
        try:
            privat = ipaddress.ip_address(ip).is_private or ipaddress.ip_address(ip).is_loopback
        except ValueError:
            privat = False
        weitergeleitet = self.headers.get("X-Forwarded-For", "")
        if privat and weitergeleitet:
            ip = weitergeleitet.split(",")[-1].strip() or ip
        return ip

    def ueber_https(self) -> bool:
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def sitzung(self) -> str | None:
        """Gültige Sitzung aus dem Cookie, sonst None."""
        for teil in self.headers.get("Cookie", "").split(";"):
            name, _, wert = teil.strip().partition("=")
            if name != COOKIE or not wert:
                continue
            jetzt = time.time()
            with ANMELDE_SPERRE:
                s = SITZUNGEN.get(wert)
                if s and jetzt < s["ablauf"] and (s["dauerhaft"] or jetzt - s["zuletzt"] < LEERLAUF):
                    s["zuletzt"] = jetzt
                    return wert
                SITZUNGEN.pop(wert, None)
        return None

    def angemeldet(self) -> bool:
        if self.sitzung():
            return True
        pfad = urlparse(self.path).path
        if self.command == "GET" and pfad not in ("/", ""):
            self.weiter("/login?weiter=" + quote(self.path, safe=""))
        else:
            self.weiter("/login")
        return False

    def cookie_setzen(self, wert: str, max_alter: int | None) -> str:
        teile = [f"{COOKIE}={wert}", "Path=/", "HttpOnly", "SameSite=Strict"]
        if max_alter is not None:
            teile.append(f"Max-Age={max_alter}")
        if self.ueber_https():
            teile.append("Secure")
        return "; ".join(teile)

    def login_seite(self, meldung: str = "", weiter: str = "/", status: int = 200) -> None:
        inhalt = f"""<div class="karte login"><form method="post" action="/login">
<input type="hidden" name="weiter" value="{e(weiter)}">
<label>Benutzername</label><input type="text" name="benutzer" autocomplete="username" autocapitalize="none" required autofocus>
<label>Passwort</label>{pw_feld("passwort", "", "")}
<label class="zeile"><input type="checkbox" name="bleiben"> Angemeldet bleiben (30 Tage)</label>
<button type="submit">Anmelden</button></form>
<p class="klein">Zugangsdaten vergessen? Sie stehen in Unraid beim Container unter „Bearbeiten“
(Web-Benutzer und Web-Passwort).</p></div>"""
        self.senden(seite("Anmelden", inhalt, meldung=meldung, ok=False, mit_menue=False), status)

    def a_login(self) -> None:
        laenge = int(self.headers.get("Content-Length", "0"))
        if laenge > 10_000:
            self.senden(seite("Fehler", "Daten zu groß.", mit_menue=False), 413)
            return
        daten = parse_qs(self.rfile.read(laenge).decode("utf-8", "replace"), keep_blank_values=True)
        f = {k: v[-1] for k, v in daten.items()}
        weiter = f.get("weiter", "/")
        if not weiter.startswith("/") or weiter.startswith("//") or "\\" in weiter:
            weiter = "/"
        ip = self.client_ip()
        bis = gesperrt_bis(ip)
        if bis:
            minuten = max(1, int((bis - time.time()) / 60) + 1)
            ma.LOG.warning("Weboberfläche: Anmeldung von %s gesperrt (zu viele Fehlversuche).", ip)
            self.login_seite(f"Zu viele Fehlversuche – Anmeldung für ca. {minuten} Minuten gesperrt.", weiter, 429)
            return
        if _gleich(f.get("benutzer", "").strip(), self.benutzer) and _gleich(f.get("passwort", ""), self.passwort):
            token = secrets.token_urlsafe(32)
            dauerhaft = bool(f.get("bleiben"))
            jetzt = time.time()
            with ANMELDE_SPERRE:
                FEHLVERSUCHE.pop(ip, None)
                for t in [t for t, s in SITZUNGEN.items() if jetzt >= s["ablauf"]]:
                    del SITZUNGEN[t]
                SITZUNGEN[token] = {
                    "ablauf": jetzt + (DAUERHAFT if dauerhaft else 7 * 86400),
                    "zuletzt": jetzt,
                    "dauerhaft": dauerhaft,
                }
            ma.LOG.info("Weboberfläche: Anmeldung von %s.", ip)
            self.send_response(303)
            self.send_header("Set-Cookie", self.cookie_setzen(token, DAUERHAFT if dauerhaft else None))
            self.send_header("Location", weiter)
            self.end_headers()
            return
        with ANMELDE_SPERRE:
            FEHLVERSUCHE.setdefault(ip, []).append(time.time())
            anzahl = len(FEHLVERSUCHE[ip])
        ma.LOG.warning("Weboberfläche: falsche Anmeldedaten von %s (%s. Versuch).", ip, anzahl)
        time.sleep(1)  # bremst Passwort-Raten
        self.login_seite("Benutzername oder Passwort falsch.", weiter, 401)

    def abmelden(self) -> None:
        token = self.sitzung()
        if token:
            with ANMELDE_SPERRE:
                SITZUNGEN.pop(token, None)
        self.send_response(303)
        self.send_header("Set-Cookie", self.cookie_setzen("", 0))
        self.send_header("Location", "/login")
        self.end_headers()

    def senden(self, inhalt: bytes, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(inhalt)))
        self.end_headers()
        self.wfile.write(inhalt)

    def weiter(self, ziel: str) -> None:
        self.send_response(303)
        self.send_header("Location", ziel)
        self.end_headers()

    def formulardaten(self) -> dict[str, str] | None:
        laenge = int(self.headers.get("Content-Length", "0"))
        if laenge > MAX_FORMULAR:
            self.senden(seite("Fehler", "Daten zu groß."), 413)
            return None
        daten = parse_qs(self.rfile.read(laenge).decode("utf-8", "replace"), keep_blank_values=True)
        felder = {k: v[-1] for k, v in daten.items()}
        if not hmac.compare_digest(felder.get("csrf", ""), CSRF):
            self.senden(seite("Fehler", "Sicherheitsprüfung fehlgeschlagen. Bitte die Seite neu laden."), 403)
            return None
        return felder

    def do_GET(self):
        pfad = urlparse(self.path).path
        if pfad in ("/logo.png", "/favicon.ico"):  # Logo ohne Anmeldung (für das Unraid-Symbol)
            daten = LOGO.read_bytes() if LOGO.exists() else b""
            self.send_response(200 if daten else 404)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("Content-Length", str(len(daten)))
            self.end_headers()
            self.wfile.write(daten)
            return
        if pfad == "/login":
            if self.sitzung():
                self.weiter("/")
            else:
                ziel = parse_qs(urlparse(self.path).query).get("weiter", ["/"])[-1]
                self.login_seite(weiter=ziel)
            return
        if pfad == "/abmelden":
            self.abmelden()
            return
        if not self.angemeldet():
            return
        seiten = {
            "/": self.uebersicht,
            "/protokoll": self.protokoll,
            "/entwuerfe": self.entwuerfe_get,
            "/entwurf": self.entwurf_get,
            "/wissen": self.wissen,
            "/postfaecher": self.postfaecher,
            "/einstellungen": self.einstellungen,
            "/probe": self.probe,
            "/datei": self.datei,
        }
        if pfad in seiten:
            try:
                seiten[pfad]()
            except Exception as ex:
                ma.LOG.exception("Fehler in der Weboberfläche")
                self.senden(seite("Fehler", '<a href="/">Zur Übersicht</a>', meldung=str(ex), ok=False), 500)
        else:
            self.senden(seite("Nicht gefunden", '<a href="/">Zur Übersicht</a>'), 404)

    def do_POST(self):
        if urlparse(self.path).path == "/login":
            self.a_login()
            return
        if not self.angemeldet():
            return
        felder = self.formulardaten()
        if felder is None:
            return
        aktionen = {
            "/jetzt": self.a_jetzt,
            "/wissen": self.a_wissen,
            "/postfach/speichern": self.a_postfach_speichern,
            "/postfach/loeschen": self.a_postfach_loeschen,
            "/postfach/test": self.a_postfach_test,
            "/ki/aktiv": self.a_ki_aktiv,
            "/ki/speichern": self.a_ki_speichern,
            "/ki/loeschen": self.a_ki_loeschen,
            "/ki/test": self.a_ki_test,
            "/allgemein": self.a_allgemein,
            "/protokoll/loeschen": self.a_protokoll_loeschen,
            "/probe": self.a_probe,
            "/entwurf/aktion": self.a_entwurf,
            "/datei": self.a_datei,
        }
        aktion = aktionen.get(urlparse(self.path).path)
        if aktion is None:
            self.senden(seite("Nicht gefunden", ""), 404)
            return
        try:
            aktion(felder)
        except ValueError as ex:  # Eingabefehler: freundlich melden, Eingaben bleiben per „Zurück“ erhalten
            ma.LOG.warning("Weboberfläche: %s", ex)
            zurueck = '<p><button type="button" onclick="history.back()">← Zurück und korrigieren</button></p>'
            self.senden(seite("Bitte prüfen", zurueck, meldung=str(ex), ok=False), 400)
        except Exception as ex:  # unerwartete Fehler verständlich anzeigen statt abzubrechen
            ma.LOG.exception("Fehler in der Weboberfläche")
            self.senden(seite("Fehler", '<a href="/">Zur Übersicht</a>', meldung=str(ex), ok=False), 500)

    # --- Hilfen -----------------------------------------------------------

    def roh(self) -> tuple[dict | None, str]:
        try:
            return self.konfig.lesen(), ""
        except FileNotFoundError:
            return {"allgemein": {}, "ki": {}, "postfach": []}, ""
        except (OSError, tomllib.TOMLDecodeError) as ex:
            return None, f"Die Einstellungsdatei ist fehlerhaft: {ex}. Unter „Datei direkt bearbeiten“ korrigieren."

    def ordner(self) -> Path:
        return self.konfig.pfad.parent

    # --- Übersicht ------------------------------------------------------

    def entwuerfe(self, meldung: str = "", ok: bool = True):
        """Zeigt die Entwürfe, die tatsächlich auf dem Mail-Server liegen."""
        einst = ma.lade_einstellungen(self.konfig.pfad)
        ziele = {p.entwuerfe_postfach for p in einst.postfaecher if p.aktiv and p.entwuerfe_postfach}
        postfaecher = [p for p in einst.postfaecher if p.aktiv or p.name in ziele]
        from concurrent.futures import ThreadPoolExecutor

        def holen(p):
            try:
                return p, ma.entwuerfe_auflisten(p), None
            except Exception as ex:  # Fehler je Postfach anzeigen
                return p, None, str(ex)

        with ThreadPoolExecutor(max_workers=max(1, len(postfaecher))) as pool:
            ergebnisse = list(pool.map(holen, postfaecher))
        karten = []
        for p, erg, fehler in ergebnisse:
            kopf = f"<h2>{e(p.name)} – {e(p.adresse)}</h2>"
            if fehler:
                karten.append(f'<div class="karte">{kopf}<p class="fehler">Abruf fehlgeschlagen: {e(fehler)}</p></div>')
                continue
            zeilen = []
            for d in erg["entwuerfe"]:
                datum = d["datum"].strftime("%d.%m.%Y %H:%M") if d["datum"] else "–"
                ki = ' <span class="marke">KI</span>' if d["vom_assistenten"] else ""
                text = d["text"]
                if len(text) > 4000:
                    text = text[:4000] + "\n…"
                zeilen.append(
                    f"<details class=\"entwurf\"><summary><span class=\"datum\">{e(datum)}</span>"
                    f"<span class=\"betreff\">{e(d['betreff'] or '(ohne Betreff)')}{ki}</span>"
                    f"<span class=\"an\">an {e(d['an'] or '–')}</span></summary>"
                    f"<pre>{e(text) or '(leer)'}</pre>"
                    f"<a class=\"knopf\" href=\"/entwurf?p={einst.postfaecher.index(p)}&uid={d['uid']}\">Bearbeiten / Senden</a></details>"
                )
            mehr = (f'<p class="hinweis">Gezeigt werden die neuesten {len(erg["entwuerfe"])} von {erg["gesamt"]}.</p>'
                    if erg["gesamt"] > len(erg["entwuerfe"]) else "")
            liste = "".join(zeilen) or "<p>Keine Entwürfe vorhanden.</p>"
            karten.append(
                f'<div class="karte">{kopf}<p class="hinweis">Ordner „{e(erg["ordner"])}“ auf dem Server – '
                f'{erg["gesamt"]} {"Entwurf" if erg["gesamt"] == 1 else "Entwürfe"}</p>{liste}{mehr}</div>'
            )
        if not postfaecher:
            karten.append('<div class="karte">Kein aktives Postfach eingetragen.</div>')
        info = ('<p class="hinweis">Diese Liste kommt direkt vom Mail-Server (Stand: '
                f'{time.strftime("%H:%M:%S")}). Was hier steht, sehen auch Thunderbird, das Handy und das Webmail – '
                'dort erscheint es manchmal erst nach dem Aktualisieren. „KI“ = vom Mail-Assistenten erstellt. '
                'Entwurf aufklappen → „Bearbeiten / Senden“.</p><p><a class="knopf" href="/entwuerfe">Aktualisieren</a></p>')
        self.senden(seite("Entwürfe", info + "".join(karten), "/entwuerfe", meldung, ok))

    # --- Antwort-Zentrale -------------------------------------------------

    def entwuerfe_get(self):
        info = parse_qs(urlparse(self.path).query).get("info", [""])[-1][:300]
        self.entwuerfe(info, True)

    def entwurf_get(self):
        q = parse_qs(urlparse(self.path).query)
        self.entwurf_seite("Gespeichert." if q.get("gespeichert") else "")

    def postfach_aus_index(self, wert: str):
        einst = ma.lade_einstellungen(self.konfig.pfad)
        try:
            return einst, einst.postfaecher[int(wert)]
        except (ValueError, IndexError):
            raise ValueError("Postfach nicht gefunden.") from None

    def entwurf_seite(self, meldung: str = "", ok: bool = True, felder: dict | None = None):
        q = parse_qs(urlparse(self.path).query)
        f = felder or {k: v[-1] for k, v in q.items()}
        einst, p = self.postfach_aus_index(f.get("p", ""))
        uid = int(f.get("uid") or 0)
        d = ma.entwurf_laden(p, uid, ma.quellen_von(p, einst))
        an = f.get("an", d["an"]) if felder else d["an"]
        betreff = f.get("betreff", d["betreff"]) if felder else d["betreff"]
        text = f.get("text", d["text"]) if felder else d["text"]
        o = d["original"]
        if o is not None:
            anh = f'<p class="hinweis">Anhänge: {e(", ".join(d["original_anhaenge"]))}</p>' if d["original_anhaenge"] else ""
            links = (f'<div class="karte"><h2>Eingegangene E-Mail</h2><table>'
                     f'<tr><td>Von</td><td>{e(o.get("From", ""))}</td></tr>'
                     f'<tr><td>Datum</td><td>{e(o.get("Date", ""))}</td></tr>'
                     f'<tr><td>Betreff</td><td>{e(o.get("Subject", ""))}</td></tr></table>{anh}'
                     f'<pre class="mailtext">{e(d["original_text"])}</pre></div>')
        else:
            links = '<div class="karte"><h2>Eingegangene E-Mail</h2><p class="hinweis">Nicht im Posteingang gefunden (verschoben oder gelöscht?). Der Entwurf kann trotzdem bearbeitet und gesendet werden; „Neu entwerfen“ geht nicht.</p></div>'
        warn = ""
        if d["anhaenge"]:
            warn = '<p class="fehler">Dieser Entwurf hat Anhänge – bitte im Mailprogramm bearbeiten.</p>'
        elif d["html"]:
            warn = '<p class="warn">Hinweis: Dieser Entwurf hat eine Formatierung (HTML). Beim Speichern oder Senden wird er als reiner Text verschickt.</p>'
        knoepfe = "" if d["anhaenge"] else (
            '<button type="submit" name="aktion" value="senden" onclick="return confirm(\'E-Mail jetzt wirklich senden?\')">Senden</button>'
            '<button type="submit" name="aktion" value="speichern" class="grau">Als Entwurf speichern</button>'
            '<button type="submit" name="aktion" value="loeschen" class="rot" formnovalidate onclick="return confirm(\'Entwurf wirklich löschen?\')">Löschen</button>'
        )
        neu_knopf = "" if (o is None or d["anhaenge"]) else (
            '<label>Anweisung an die KI (optional)</label>'
            '<input type="text" name="hinweis" placeholder="z. B. kürzer, Preis 8 € nennen, Abholung Samstag anbieten" value="">'
            '<button type="submit" name="aktion" value="neu" class="grau" formnovalidate>Neu entwerfen lassen</button>'
        )
        rechts = f"""<div class="karte"><h2>Antwort{' <span class="marke">KI</span>' if d['vom_assistenten'] else ''}</h2>{warn}
<form method="post" action="/entwurf/aktion"><input type="hidden" name="csrf" value="{CSRF}">
<input type="hidden" name="p" value="{e(f.get('p', ''))}"><input type="hidden" name="uid" value="{uid}">
<label>An</label><input type="text" name="an" value="{e(an)}" required>
<label>Betreff</label><input type="text" name="betreff" value="{e(betreff)}">
<label>Text</label><textarea name="text" rows="20" class="antwort">{e(text)}</textarea>
<div>{knoepfe}</div>{neu_knopf}</form>
<p class="hinweis">Postfach „{e(p.name)}“ – gesendet wird über {e(p.smtp)}:{p.smtp_port}; die E-Mail landet danach im Ordner „Gesendet“, der Entwurf wird gelöscht.</p></div>"""
        inhalt = f'<p><a href="/entwuerfe">← Alle Entwürfe</a></p><div class="zentrale">{links}{rechts}</div>'
        self.senden(seite("Antwort bearbeiten", inhalt, "/entwuerfe", meldung, ok))

    def a_entwurf(self, f):
        einst, p = self.postfach_aus_index(f.get("p", ""))
        uid = int(f.get("uid") or 0)
        aktion = f.get("aktion", "")
        if aktion == "senden":
            meldung = ma.entwurf_senden(p, uid, f.get("an", ""), f.get("betreff", ""), f.get("text", ""), ma.quellen_von(p, einst))
            self.weiter("/entwuerfe?info=" + quote(meldung, safe=""))
        elif aktion == "speichern":
            neu_uid = ma.entwurf_speichern(p, uid, f.get("an", ""), f.get("betreff", ""), f.get("text", ""))
            if neu_uid:
                self.weiter(f"/entwurf?p={f.get('p')}&uid={neu_uid}&gespeichert=1")
            else:
                self.weiter("/entwuerfe?info=" + quote("Entwurf gespeichert.", safe=""))
        elif aktion == "loeschen":
            ma.entwurf_loeschen(p, uid)
            ma.LOG.info("[%s] Entwurf gelöscht (Antwort-Zentrale).", p.name)
            self.weiter("/entwuerfe?info=" + quote("Entwurf gelöscht.", safe=""))
        elif aktion == "neu":
            ki = ma.KI(einst.ki)
            try:
                text = ma.neu_entwerfen(p, uid, einst, ki, f.get("hinweis", ""))
            except ma.KIFehler as ex:
                raise ValueError(str(ex)) from ex
            f = dict(f, text=text)
            self.entwurf_seite("Neuer Vorschlag der KI – noch NICHT gespeichert. Prüfen, dann senden oder speichern.", True, f)
        else:
            raise ValueError("Unbekannte Aktion.")

    def uebersicht(self, meldung: str = "", ok: bool = True):
        s = ma.STATUS
        roh, fehler = self.roh()
        profile = ma.ki_profile(roh or {})
        ki = next((k for k in profile if k.get("aktiv")), profile[0] if profile else {})
        heute = time.strftime("%d.%m.%Y")
        zeilen = protokoll_zeilen(self.ordner(), 3000)
        entwuerfe_heute = sum(1 for z in zeilen if z.startswith(heute) and "Entwurf erstellt" in z)
        fehler_heute = sum(1 for z in zeilen if z.startswith(heute) and " ERROR " in z)

        zustand = '<span class="warn">prüft gerade …</span>' if s["laeuft"] else '<span class="ok">bereit</span>'
        if s["einstellungsfehler"]:
            zustand = f'<span class="fehler">Einstellungen fehlerhaft: {e(s["einstellungsfehler"])}</span>'
        karte1 = f"""<div class="karte"><h2>Status</h2><table>
<tr><td>Zustand</td><td>{zustand}</td></tr>
<tr><td>Läuft seit</td><td>{e(s['gestartet'] or '–')}</td></tr>
<tr><td>Letzte Prüfung</td><td>{e(s['letzter_lauf'] or '–')}</td></tr>
<tr><td>Nächste Prüfung</td><td>{e(s['naechster_lauf'] or '–')}</td></tr>
<tr><td>Aktive KI</td><td>{e(ki.get('name', '–'))} <span class="hinweis">({e(ki.get('anbieter', '–'))} / {e(ki.get('modell', '–'))})</span></td></tr>
<tr><td>Heute</td><td><b>{entwuerfe_heute}</b> {'Entwurf' if entwuerfe_heute == 1 else 'Entwürfe'} erstellt{f', <span class="fehler">{fehler_heute} Fehler</span>' if fehler_heute else ''}</td></tr>
</table>{formular('/jetzt', '', 'Jetzt prüfen')}</div>"""

        reihen = ""
        for p in (roh or {}).get("postfach", []):
            name = p.get("name", "")
            st = s["postfaecher"].get(name)
            if not p.get("aktiv", True):
                erg = '<span class="hinweis">ausgeschaltet</span>'
            elif st:
                erg = f'<span class="{"ok" if st["ok"] else "fehler"}">{e(st["meldung"])}</span><div class="hinweis">{e(st["zeit"])}</div>'
            else:
                erg = '<span class="hinweis">noch nicht geprüft</span>'
            reihen += f"<tr><td><b>{e(name)}</b><div class='hinweis'>{e(p.get('adresse', ''))}</div></td><td>{erg}</td></tr>"
        karte2 = f'<div class="karte"><h2>Postfächer</h2><table>{reihen or "<tr><td>Kein Postfach eingetragen.</td></tr>"}</table></div>'
        karte3 = f'<div class="karte"><h2>Letzte Ereignisse</h2>{log_html(zeilen[-15:])}<a class="knopf" href="/protokoll">Ganzes Protokoll</a></div>'
        self.senden(seite("Übersicht", karte1 + karte2 + karte3, "/", meldung or fehler, ok and not fehler))

    def a_jetzt(self, f):
        ma.pruefen_anstossen()
        self.uebersicht("Prüfung gestartet. Ergebnis erscheint in wenigen Sekunden – Seite neu laden.")

    # --- Protokoll ------------------------------------------------------

    def protokoll(self, meldung: str = ""):
        zeilen = protokoll_zeilen(self.ordner(), 400)
        loeschen = formular("/protokoll/loeschen", "", "Protokoll löschen", "rot", "Das gesamte Protokoll wirklich löschen?")
        inhalt = (
            f'<div class="karte"><p class="hinweis">Neueste Einträge oben. Grün = Entwurf erstellt, rot = Fehler.</p>'
            f"{log_html(zeilen)}{loeschen}</div>"
        )
        self.senden(seite("Protokoll", inhalt, "/protokoll", meldung))

    def a_protokoll_loeschen(self, f):
        ordner = self.ordner()
        haupt = ordner / "protokoll.txt"
        if haupt.exists():
            with open(haupt, "w", encoding="utf-8"):
                pass  # Datei leeren (das Programm schreibt danach einfach weiter)
        for alt in ordner.glob("protokoll.txt.*"):
            alt.unlink(missing_ok=True)
        ma.LOG.info("Protokoll über die Weboberfläche gelöscht.")
        self.protokoll("Protokoll gelöscht.")

    # --- Wissen -----------------------------------------------------------

    def wissen_pfad(self) -> Path:
        roh, _ = self.roh()
        name = ((roh or {}).get("allgemein", {}) or {}).get("wissen_datei", "wissen.txt")
        pfad = (self.ordner() / name).resolve()
        if self.ordner().resolve() not in pfad.parents:
            raise ValueError("Wissensdatei muss im Konfigurationsordner liegen.")
        return pfad

    def wissen(self, meldung: str = "", ok: bool = True):
        pfad = self.wissen_pfad()
        text = pfad.read_text(encoding="utf-8") if pfad.exists() else ""
        inhalt = formular(
            "/wissen",
            f'<p class="hinweis">Datei: {e(pfad.name)} – Änderungen gelten ab der nächsten E-Mail. '
            f"Vor dem Speichern wird eine Sicherungskopie angelegt (.bak).</p>"
            f'<textarea name="text" rows="32">{e(text)}</textarea>',
            "Speichern",
        )
        self.senden(seite("Wissensdatei", f'<div class="karte">{inhalt}</div>', "/wissen", meldung, ok))

    def a_wissen(self, f):
        pfad = self.wissen_pfad()
        text = f.get("text", "").replace("\r\n", "\n")
        if pfad.exists():
            shutil.copy2(pfad, pfad.with_suffix(pfad.suffix + ".bak"))
        pfad.write_text(text, encoding="utf-8")
        ma.LOG.info("Wissensdatei über die Weboberfläche gespeichert.")
        self.wissen("Gespeichert.")

    # --- Postfächer -------------------------------------------------------

    def postfach_formular(self, i: int | None, p: dict, alle: list[dict] | None = None) -> str:
        neu = i is None
        gewaehlt = p.get("entwuerfe_postfach", "")
        andere = [a.get("name", "") for a in (alle or []) if a.get("name") and a.get("name") != p.get("name")]
        ablage_optionen = '<option value="">dieses Postfach</option>' + "".join(
            f'<option value="{e(n)}" {"selected" if n == gewaehlt else ""}>{e(n)}</option>' for n in andere
        )
        pw_hinweis = "" if p.get("passwort") else "noch nicht eingetragen"
        server_liste = "".join(f'<option value="{s}">' for s in SERVER_VORSCHLAEGE)
        felder = f"""
<input type="hidden" name="index" value="{'' if neu else i}">
<label class="zeile"><input type="checkbox" name="aktiv" {'checked' if p.get('aktiv', True) else ''}> aktiv (wird regelmäßig geprüft)</label>
<div class="raster">
<div><label>Name (frei wählbar, z. B. info)</label><input type="text" name="name" value="{e(p.get('name', ''))}" required maxlength="60"></div>
<div><label>E-Mail-Adresse</label><input type="text" name="adresse" value="{e(p.get('adresse', ''))}" required></div>
<div><label>IMAP-Server</label><input type="text" name="server" list="server" value="{e(p.get('server', 'imap.strato.de'))}" required><datalist id="server">{server_liste}</datalist></div>
<div><label>Port</label><input type="number" name="port" value="{e(p.get('port', 993))}"></div>
<div><label>Passwort</label>{pw_feld("passwort", p.get("passwort", ""), pw_hinweis)}</div>
<div><label>Benutzername (nur falls anders als Adresse)</label><input type="text" name="benutzer" value="{e(p.get('benutzer', ''))}"></div>
</div>
<details><summary>Weitere Optionen</summary>
<label>Weitere Adressen dieses Postfachs (mit Komma getrennt)</label><input type="text" name="weitere_adressen" value="{e(', '.join(p.get('weitere_adressen', [])))}">
<label>Entwürfe-Ordner (leer = automatisch)</label><input type="text" name="entwuerfe_ordner" value="{e(p.get('entwuerfe_ordner', ''))}">
<label>Absendername (leer = wie unter „KI &amp; Allgemein“)</label><input type="text" name="absender_name" value="{e(p.get('absender_name', ''))}">
<div class="raster"><div><label>Postausgang (SMTP, leer = automatisch, z. B. smtp.strato.de)</label><input type="text" name="smtp_server" value="{e(p.get('smtp_server', ''))}"></div>
<div><label>SMTP-Port (465 = SSL, 587 = STARTTLS)</label><input type="number" name="smtp_port" value="{e(p.get('smtp_port', 465))}"></div>
<div><label>Entwürfe ablegen in Postfach</label><select name="entwuerfe_postfach">{ablage_optionen}</select>
<div class="hinweis">z. B. Gmail: Die Mails werden weiter hier gelesen, die Entwürfe erscheinen aber im Entwürfe-Ordner des gewählten Postfachs.</div></div>
<div><label>Gesendet-Ordner (leer = automatisch)</label><input type="text" name="gesendet_ordner" value="{e(p.get('gesendet_ordner', ''))}"></div></div>
<label class="zeile"><input type="checkbox" name="nur_an_diese_adressen" {'checked' if p.get('nur_an_diese_adressen') else ''}> nur E-Mails beantworten, die direkt an dieses Postfach gingen (für Gmail mit abgerufenen Fremd-Postfächern)</label>
</details>"""
        teile = formular("/postfach/speichern", felder, "Hinzufügen" if neu else "Speichern")
        if not neu:
            teile += '<div style="display:flex;flex-wrap:wrap">'
            teile += formular("/postfach/test", f'<input type="hidden" name="index" value="{i}">', "Verbindung testen", "grau")
            teile += formular(
                "/postfach/loeschen", f'<input type="hidden" name="index" value="{i}">', "Löschen", "rot",
                f"Postfach „{p.get('name', '')}“ wirklich löschen?",
            )
            teile += "</div>"
        return teile

    def postfaecher(self, meldung: str = "", ok: bool = True, test: str = ""):
        roh, fehler = self.roh()
        if roh is None:
            self.senden(seite("Postfächer", self.datei_link(), "/postfaecher", fehler, False))
            return
        karten = ""
        if test:
            karten += f'<div class="karte"><h2>Testergebnis</h2><pre>{e(test)}</pre></div>'
        alle = roh.get("postfach", [])
        ziele = {a.get("entwuerfe_postfach") for a in alle if a.get("aktiv", True) and a.get("entwuerfe_postfach")}
        for a in alle:
            if a.get("name") in ziele and a.get("aktiv", True) and not a.get("nur_an_diese_adressen"):
                karten += (f'<div class="meldung fehler">Achtung: „{e(a.get("name"))}“ dient als Ablage für Entwürfe und wird '
                           'gleichzeitig selbst geprüft. Abgerufene Kopien bekämen dort einen zweiten Entwurf. '
                           'Bitte bei diesem Postfach den Haken „aktiv“ entfernen (die Ablage funktioniert trotzdem) '
                           'oder unter „Weitere Optionen“ „nur E-Mails beantworten, die direkt an dieses Postfach gingen“ setzen.</div>')
        for i, p in enumerate(roh.get("postfach", [])):
            karten += f'<div class="karte"><h2>{e(p.get("name", ""))} – {e(p.get("adresse", ""))}</h2>{self.postfach_formular(i, p, roh.get("postfach", []))}</div>'
        karten += f'<div class="karte"><details><summary>➕ Neues Postfach hinzufügen</summary>{self.postfach_formular(None, {"port": 993}, roh.get("postfach", []))}</details></div>'
        self.senden(seite("Postfächer", karten, "/postfaecher", meldung, ok))

    def a_postfach_speichern(self, f):
        roh = self.konfig.lesen() if self.konfig.pfad.exists() else {"allgemein": {}, "ki": {}, "postfach": []}
        liste = roh.setdefault("postfach", [])
        idx = f.get("index", "")
        alt = liste[int(idx)] if idx.isdigit() and int(idx) < len(liste) else {}
        name = f.get("name", "").strip()
        if not name:
            raise ValueError("Bitte einen Namen für das Postfach eintragen.")
        if any(not c.isprintable() for c in name) or len(name) > 60:
            raise ValueError("Der Name darf höchstens 60 Zeichen lang sein und keine Steuerzeichen enthalten.")
        for j, p in enumerate(liste):
            if p.get("name") == name and str(j) != idx:
                raise ValueError(f"Es gibt schon ein Postfach mit dem Namen „{name}“.")
        neu = dict(alt)
        neu.update(
            {
                "name": name,
                "aktiv": "aktiv" in f,
                "adresse": f.get("adresse", "").strip(),
                "server": f.get("server", "").strip(),
                "port": int(f.get("port") or 993),
            }
        )
        if f.get("passwort"):
            neu["passwort"] = f["passwort"]
        if int(f.get("smtp_port") or 465) != 465:
            neu["smtp_port"] = int(f["smtp_port"])
        else:
            neu.pop("smtp_port", None)
        for feld in ("benutzer", "entwuerfe_ordner", "absender_name", "smtp_server", "gesendet_ordner", "entwuerfe_postfach"):
            wert = f.get(feld, "").strip()
            if wert:
                neu[feld] = wert
            else:
                neu.pop(feld, None)
        weitere = [a.strip() for a in f.get("weitere_adressen", "").split(",") if a.strip()]
        if weitere:
            neu["weitere_adressen"] = weitere
        else:
            neu.pop("weitere_adressen", None)
        if "nur_an_diese_adressen" in f:
            neu["nur_an_diese_adressen"] = True
        else:
            neu.pop("nur_an_diese_adressen", None)
        if alt:
            liste[int(idx)] = neu
        else:
            liste.append(neu)
        self.konfig.speichern(roh)
        self.postfaecher(f"Postfach „{name}“ gespeichert.")

    def a_postfach_loeschen(self, f):
        roh = self.konfig.lesen()
        liste = roh.get("postfach", [])
        i = int(f.get("index", "-1"))
        if not 0 <= i < len(liste):
            raise ValueError("Postfach nicht gefunden.")
        name = liste.pop(i).get("name", "")
        self.konfig.speichern(roh)
        self.postfaecher(f"Postfach „{name}“ gelöscht.")

    def a_postfach_test(self, f):
        einst = ma.lade_einstellungen(self.konfig.pfad)
        i = int(f.get("index", "-1"))
        if not 0 <= i < len(einst.postfaecher):
            raise ValueError("Postfach nicht gefunden.")
        p = einst.postfaecher[i]
        ok, text = ma.verbindung_testen(p)
        self.postfaecher(
            f"Verbindung zu „{p.name}“: {'erfolgreich' if ok else 'Problem – siehe Testergebnis'}", ok, text
        )

    # --- KI & Allgemein -------------------------------------------------

    def profil_formular(self, i: int | None, k: dict, alle: list[dict]) -> str:
        neu = i is None
        anbieter = k.get("anbieter", "anthropic")
        opt = "".join(f'<option {"selected" if a == anbieter else ""}>{a}</option>' for a in ANBIETER)
        vorschlaege = "".join(f'<option value="{m}">' for v in MODELL_VORSCHLAEGE.values() for m in v)
        aufwand = k.get("aufwand", "low")
        aopt = "".join(f'<option {"selected" if a == aufwand else ""}>{a}</option>' for a in ("low", "medium", "high"))
        if k.get("api_schluessel"):
            hinweis = ""
        else:
            hinweis = "leer = Schlüssel eines anderen Eintrags mit gleichem Anbieter verwenden"
        felder = f"""<input type="hidden" name="index" value="{'' if neu else i}">
<div class="raster">
<div><label>Bezeichnung</label><input type="text" name="name" value="{e(k.get('name', ''))}" required placeholder="z. B. Claude Haiku"></div>
<div><label>Anbieter</label><select name="anbieter">{opt}</select></div>
<div><label>Modell</label><input type="text" name="modell" list="modelle" value="{e(k.get('modell', ''))}" required><datalist id="modelle">{vorschlaege}</datalist></div>
<div><label>API-Schlüssel</label>{pw_feld("api_schluessel", k.get("api_schluessel", ""), hinweis)}</div>
<div><label>Aufwand (nur Anthropic)</label><select name="aufwand">{aopt}</select></div>
<div><label>Basis-URL (leer = Standard des Anbieters; bei „andere“ Pflicht)</label><input type="text" name="basis_url" list="basis_urls" value="{e(k.get('basis_url', ''))}" placeholder="z. B. https://api.groq.com/openai/v1"><datalist id="basis_urls">{"".join(f'<option value="{e(u)}">' for u in ma.OPENAI_KOMPATIBEL.values() if u)}</datalist></div>
</div>"""
        teile = formular("/ki/speichern", felder, "Hinzufügen" if neu else "Speichern")
        if not neu:
            teile += '<div style="display:flex;flex-wrap:wrap">'
            teile += formular("/ki/test", f'<input type="hidden" name="index" value="{i}">', "Testen", "grau")
            if len(alle) > 1:
                teile += formular(
                    "/ki/loeschen", f'<input type="hidden" name="index" value="{i}">', "Löschen", "rot",
                    f"KI-Eintrag „{k.get('name', '')}“ wirklich löschen?",
                )
            teile += "</div>"
        return teile

    def einstellungen(self, meldung: str = "", ok: bool = True):
        roh, fehler = self.roh()
        if roh is None:
            self.senden(seite("KI & Allgemein", self.datei_link(), "/einstellungen", fehler, False))
            return
        profile = ma.ki_profile(roh)
        aktiv = next((j for j, k in enumerate(profile) if k.get("aktiv")), 0)
        # Auswahl der aktiven KI
        reihen = "".join(
            f'<label class="zeile"><input type="radio" name="aktiv" value="{j}" {"checked" if j == aktiv else ""}> '
            f'<b>{e(k.get("name", ""))}</b> <span class="hinweis">{e(k.get("anbieter", ""))} / {e(k.get("modell", ""))}</span></label>'
            for j, k in enumerate(profile)
        )
        inhalt = ""
        if profile:
            inhalt += (
                '<div class="karte"><h2>Aktive KI</h2><p class="hinweis">Diese KI schreibt die Entwürfe. '
                "Wechsel gilt ab dem nächsten Durchlauf.</p>"
                + formular("/ki/aktiv", reihen, "Auswahl übernehmen")
                + "</div>"
            )
        for j, k in enumerate(profile):
            titel = f"{e(k.get('name', ''))}" + (' <span class="ok">✓ aktiv</span>' if j == aktiv else "")
            inhalt += f'<div class="karte"><details {"open" if j == aktiv else ""}><summary>{titel}</summary>{self.profil_formular(j, k, profile)}</details></div>'
        inhalt += f'<div class="karte"><details {"open" if not profile else ""}><summary>➕ Weiteres KI-Modell hinzufügen</summary>{self.profil_formular(None, {}, profile)}</details></div>'
        inhalt += '<p class="hinweis">Claude: claude-haiku-5-5 (sehr günstig), claude-sonnet-5-5 (bessere Texte), claude-opus-5-5 (am stärksten). Bei Gemini, OpenAI, Mistral, Groq und OpenRouter den Modellnamen laut Anbieter eintragen (bei OpenRouter mit Präfix, z. B. „anthropic/…“ oder „google/…“). Jeder andere Dienst mit OpenAI-kompatibler Schnittstelle: Anbieter „andere“ wählen und dessen Basis-URL eintragen.</p>'

        allg = roh.get("allgemein", {})
        felder = f"""<div class="raster">
<div><label>Prüfen alle … Minuten</label><input type="number" name="intervall_minuten" min="1" value="{e(allg.get('intervall_minuten', 10))}"></div>
<div><label>Absendername</label><input type="text" name="absender_name" value="{e(allg.get('absender_name', ''))}"></div>
<div><label>Max. Zeichen pro E-Mail</label><input type="number" name="max_zeichen_mail" min="1000" value="{e(allg.get('max_zeichen_mail', 15000))}"></div>
<div><label>Test-Absender (mit Komma getrennt)</label><input type="text" name="test_absender" value="{e(', '.join(allg.get('test_absender', [])))}" placeholder="z. B. ihre.privatadresse@gmail.com"><div class="hinweis">Mails von diesen Adressen bekommen immer einen Entwurf – zum Ausprobieren.</div></div>
</div>
<label class="zeile"><input type="checkbox" name="sofort_pruefen" {'checked' if allg.get('sofort_pruefen', True) else ''}> Neue E-Mails sofort bearbeiten (IMAP IDLE) – das Intervall gilt dann nur noch als Sicherheitsnetz</label>"""
        inhalt += f'<div class="karte"><h2>Allgemein</h2>{formular("/allgemein", felder, "Speichern")}</div>'
        inhalt += f'<div class="karte"><h2>Für Fortgeschrittene</h2>{self.datei_link()}</div>'
        self.senden(seite("KI & Allgemein", inhalt, "/einstellungen", meldung or fehler, ok and not fehler))

    def profile_speichern(self, roh: dict, profile: list[dict]) -> None:
        if profile and not any(k.get("aktiv") for k in profile):
            profile[0]["aktiv"] = True
        roh.pop("ki", None)
        roh["ki_profil"] = profile
        self.konfig.speichern(roh)

    def roh_fuer_aenderung(self) -> dict:
        return self.konfig.lesen() if self.konfig.pfad.exists() else {"postfach": []}

    def a_ki_aktiv(self, f):
        roh = self.roh_fuer_aenderung()
        profile = ma.ki_profile(roh)
        j = int(f.get("aktiv", "-1"))
        if not 0 <= j < len(profile):
            raise ValueError("KI-Eintrag nicht gefunden.")
        for n, k in enumerate(profile):
            k["aktiv"] = n == j
        self.profile_speichern(roh, profile)
        self.einstellungen(f"Aktive KI: {profile[j].get('name', '')}. Gilt ab dem nächsten Durchlauf.")

    def a_ki_speichern(self, f):
        roh = self.roh_fuer_aenderung()
        profile = ma.ki_profile(roh)
        idx = f.get("index", "")
        alt = profile[int(idx)] if idx.isdigit() and int(idx) < len(profile) else None
        if f.get("anbieter") not in ANBIETER:
            raise ValueError("Unbekannter Anbieter.")
        name = f.get("name", "").strip() or f.get("modell", "").strip()
        k = dict(alt or {})
        k.update({
            "name": name,
            "anbieter": f["anbieter"],
            "modell": f.get("modell", "").strip(),
            "aufwand": f.get("aufwand", "low"),
            "aktiv": bool(alt and alt.get("aktiv")) or not profile,
        })
        # Das Feld zeigt den gespeicherten Schlüssel; wer es leert, will ihn entfernen
        # (dann gilt der Schlüssel eines anderen Eintrags mit gleichem Anbieter).
        if f.get("api_schluessel", "").strip():
            k["api_schluessel"] = f["api_schluessel"].strip()
        else:
            k.pop("api_schluessel", None)
        if f.get("basis_url", "").strip():
            k["basis_url"] = f["basis_url"].strip()
        else:
            k.pop("basis_url", None)
        if alt is not None:
            profile[int(idx)] = k
        else:
            profile.append(k)
        self.profile_speichern(roh, profile)
        self.einstellungen(f"KI-Eintrag „{name}“ gespeichert.")

    def a_ki_loeschen(self, f):
        roh = self.roh_fuer_aenderung()
        profile = ma.ki_profile(roh)
        j = int(f.get("index", "-1"))
        if not 0 <= j < len(profile) or len(profile) < 2:
            raise ValueError("Dieser Eintrag kann nicht gelöscht werden.")
        name = profile.pop(j).get("name", "")
        self.profile_speichern(roh, profile)
        self.einstellungen(f"KI-Eintrag „{name}“ gelöscht.")

    def a_ki_test(self, f):
        roh = self.konfig.lesen()
        profile = ma.ki_profile(roh)
        j = int(f.get("index", "-1"))
        if not 0 <= j < len(profile):
            raise ValueError("KI-Eintrag nicht gefunden.")
        try:
            ok, text = ma.ki_testen(ma.KI(ma.schluessel_ergaenzen(profile[j], profile)))
        except Exception as ex:
            ok, text = False, str(ex)
        self.einstellungen(f"Test „{profile[j].get('name', '')}“: {text}", ok)

    def a_allgemein(self, f):
        roh = self.roh_fuer_aenderung()
        allg = roh.setdefault("allgemein", {})
        allg["intervall_minuten"] = max(1, int(f.get("intervall_minuten") or 10))
        allg["absender_name"] = f.get("absender_name", "").strip()
        allg["max_zeichen_mail"] = max(1000, int(f.get("max_zeichen_mail") or 15000))
        test = [a.strip() for a in f.get("test_absender", "").split(",") if a.strip()]
        if test:
            allg["test_absender"] = test
        else:
            allg.pop("test_absender", None)
        allg["sofort_pruefen"] = bool(f.get("sofort_pruefen"))
        allg.setdefault("wissen_datei", "wissen.txt")
        self.konfig.speichern(roh)
        self.einstellungen("Gespeichert.")

    # --- Datei direkt bearbeiten ----------------------------------------

    def datei_link(self) -> str:
        return '<a class="knopf grau" href="/datei">Einstellungsdatei direkt bearbeiten</a>'

    def datei(self, meldung: str = "", ok: bool = True, text: str | None = None):
        if text is None:
            text = self.konfig.pfad.read_text(encoding="utf-8") if self.konfig.pfad.exists() else ""
        inhalt = formular(
            "/datei",
            '<p class="hinweis">Achtung: Hier stehen auch Passwörter und der API-Schlüssel. '
            "Die Datei wird vor dem Speichern geprüft; bei Fehlern wird nichts überschrieben.</p>"
            f'<textarea name="text" rows="34">{e(text)}</textarea>',
            "Prüfen und speichern",
        )
        self.senden(seite("Einstellungsdatei", f'<div class="karte">{inhalt}</div>', "", meldung, ok))

    def a_datei(self, f):
        text = f.get("text", "").replace("\r\n", "\n")
        try:
            self.konfig.text_speichern(text)
        except tomllib.TOMLDecodeError as ex:
            self.datei(f"Nicht gespeichert – Fehler in der Datei: {ex}", False, text)
            return
        self.datei("Gespeichert.")

    # --- Probelauf --------------------------------------------------------

    def probe(self, meldung: str = "", ok: bool = True, ergebnisse: list | None = None):
        roh, fehler = self.roh()
        namen = [p.get("name", "") for p in (roh or {}).get("postfach", [])]
        opt = "".join(f"<option>{e(n)}</option>" for n in namen)
        felder = f"""<p class="hinweis">Beantwortet die letzten E-Mails eines Postfachs testweise. Es wird <b>nichts gespeichert</b>
und nichts verschickt. Die E-Mails werden dabei an die eingestellte KI geschickt.</p>
<div class="raster"><div><label>Postfach</label><select name="postfach">{opt}</select></div>
<div><label>Anzahl der letzten E-Mails</label><select name="anzahl"><option>1</option><option selected>3</option><option>5</option></select></div></div>"""
        inhalt = f'<div class="karte">{formular("/probe", felder, "Probelauf starten")}</div>'
        for erg in ergebnisse or []:
            teile = f"<h2>{e(erg['info'])}</h2>"
            if erg.get("text") is not None:
                teile += f"<details><summary>Text der E-Mail (so sieht ihn die KI)</summary><pre>{e(erg['text'][:3000] or '(LEER – kein Text erkannt!)')}</pre></details>"
            if "entwurf" in erg:
                d = erg["entwurf"]
                teile += f"<pre>Von: {e(d['von'])}\nAn: {e(d['an'])}\nBetreff: {e(d['betreff'])}\n\n{e(d['inhalt'])}</pre>"
            elif erg.get("antwort"):
                teile += f"<p class='hinweis'>Antwort der KI: {e(erg['antwort'][:500])}</p>"
            inhalt += f'<div class="karte">{teile}</div>'
        self.senden(seite("Probelauf", inhalt, "/probe", meldung or fehler, ok and not fehler))

    def a_probe(self, f):
        einst = ma.lade_einstellungen(self.konfig.pfad)
        postfach = next((p for p in einst.postfaecher if p.name == f.get("postfach")), None)
        if postfach is None:
            raise ValueError("Postfach nicht gefunden.")
        anzahl = min(5, max(1, int(f.get("anzahl") or 3)))
        try:
            ergebnisse = ma.probe_ergebnisse(postfach, einst, ma.KI(einst.ki), anzahl)
        except Exception as ex:
            self.probe(f"Probelauf fehlgeschlagen: {ex}", False)
            return
        self.probe(f"Probelauf für „{postfach.name}“ fertig – nichts wurde gespeichert.", True, ergebnisse)


def starten(config_pfad: Path, port: int, passwort: str, benutzer: str = "admin") -> ThreadingHTTPServer:
    konfig = Konfig(config_pfad)
    handler = type("H", (Handler,), {"konfig": konfig, "passwort": passwort, "benutzer": benutzer})
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="webui", daemon=True).start()
    return server

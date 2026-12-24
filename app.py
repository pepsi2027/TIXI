#!/usr/bin/env python3
"""Tixi als Website - alles in EINER Datei, nur Python (keine zusätzlichen Pakete).

Start (zum Ausprobieren):   python app.py      ->  http://localhost:8000
Auf Render:                 Start Command:  python app.py

Einstellungen (Environment Variables auf Render, alle nicht nötig zum Ausprobieren):
  ADMIN_PASSWORT  Das Admin-Passwort.  Ohne Einstellung gilt "Pepsi" (bitte ändern!)
  DATA_DIR        Ordner für die Daten. Mit einer Render-Disk z. B. /var/data
  PORT            Wird von Render automatisch gesetzt.

Daten: Konten, Preisliste, Ideen, Guthaben und Adventskalender liegen in DATA_DIR/tixi.json.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ADMIN_PASSWORT = os.environ.get("ADMIN_PASSWORT") or "Pepsi"
DATEN_ORDNER = os.environ.get("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "daten")
PORT = int(os.environ.get("PORT") or 8000)

TAGESGELD_CENT = 100  # jeden Tag 1 Euro
MAX_CENT = 1_000_000  # größter Betrag pro Buchung: 10.000 Euro
CODE_ZEICHEN = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # ohne 0/O/1/I
SESSION_TAGE = 60

ADVENT_PLAN = {
    1: "gratis_pack", 2: "idee", 3: "rabatt50", 4: "pack_wahl", 5: "idee", 6: "schrift",
    7: "rabatt50", 8: "gratis_pack", 9: "idee", 10: "pack_wahl", 11: "rabatt50", 12: "idee",
    13: "gratis_pack", 14: "pack_wahl", 15: "idee", 16: "rabatt50", 17: "gratis_pack",
    18: "pack_wahl", 19: "idee", 20: "rabatt50", 21: "gratis_pack", 22: "idee",
    23: "pack_wahl", 24: "gratis_pack",
}
TYPEN = {
    "rabatt50": ("50 % Rabatt-Gutschein", "🏷"),
    "pack_wahl": ("Gutschein: 1 Pack nach Wahl", "📦"),
    "gratis_pack": ("Gratis Pack (geschenkt)", "🎀"),
    "idee": ("Ideen-Gutschein", "💡"),
    "schrift": ("Upgrade: schönere Schrift", "✨"),
}
TEXTE = {
    "rabatt50": "Du hast einen 50 % Rabatt-Gutschein gewonnen!",
    "pack_wahl": "Du hast einen Gutschein für 1 Pack nach Wahl gewonnen!",
    "gratis_pack": "Du hast ein Gratis Pack geschenkt bekommen!",
    "idee": "Du hast einen Ideen-Gutschein gewonnen! Du darfst eine Idee für Tixi aufschreiben.",
    "schrift": "Upgrade freigeschaltet! Tixi und alle anderen Texte werden jetzt in "
               "schönerer Schrift geschrieben.",
}


# ------------------------------------------------------------------ Zeit (Deutschland)
HEUTE_UEBERSCHREIBEN = None  # nur für Tests
if os.environ.get("TIXI_HEUTE"):
    HEUTE_UEBERSCHREIBEN = date.fromisoformat(os.environ["TIXI_HEUTE"])


def _letzter_sonntag(jahr, monat):
    tag = date(jahr, monat, 31)
    return tag - timedelta(days=(tag.weekday() + 1) % 7)


def berlin_jetzt():
    """Deutsche Zeit (Sommer-/Winterzeit) ohne zusätzliche Pakete."""
    utc = datetime.now(timezone.utc)
    beginn = datetime.combine(_letzter_sonntag(utc.year, 3), datetime.min.time(),
                              timezone.utc) + timedelta(hours=1)
    ende = datetime.combine(_letzter_sonntag(utc.year, 10), datetime.min.time(),
                            timezone.utc) + timedelta(hours=1)
    sommer = beginn <= utc < ende
    return (utc + timedelta(hours=2 if sommer else 1)).replace(tzinfo=None)


def heute_datum():
    return HEUTE_UEBERSCHREIBEN or berlin_jetzt().date()


def advent_tag():
    """Im Dezember bis zum 24.: der heutige Tag (= so viele Türen sind offen), sonst 0."""
    heute = heute_datum()
    return heute.day if heute.month == 12 and heute.day <= 24 else 0


def saison_heute():
    m = heute_datum().month
    return ("fruehling" if m in (3, 4, 5) else "sommer" if m in (6, 7, 8)
            else "herbst" if m in (9, 10, 11) else "winter")


# ------------------------------------------------------------------ Helfer
class Fehler(Exception):
    def __init__(self, text, status=400):
        super().__init__(text)
        self.text = text
        self.status = status


def euro(cent):
    vorzeichen = "-" if cent < 0 else ""
    cent = abs(int(cent))
    return f"{vorzeichen}{cent // 100},{cent % 100:02d} €"


def parse_euro(text):
    """'2,50', '2.5 €' -> Cent (int). None, wenn kein Betrag über 0 drinsteht."""
    m = re.search(r"(\d+)(?:[.,](\d{1,2}))?", text or "")
    if not m:
        return None
    cent = int(m.group(1)) * 100 + int((m.group(2) or "0").ljust(2, "0"))
    return cent if cent > 0 else None


def normalisiere_code(text):
    return "".join(c for c in text.upper() if c.isalnum())


def zeige_code(code):
    return f"{code[:4]}-{code[4:]}"


def anzeige(e):
    """(Name, Symbol) eines Tür-Inhalts oder Gutscheins; 'eigen' = selbst gemachter Gutschein."""
    if e["typ"] == "eigen":
        return e.get("name") or "Eigener Gutschein", "🎟"
    return TYPEN[e["typ"]]


def text_feld(body, schluessel, kleinst, groesst, label):
    wert = body.get(schluessel)
    if not isinstance(wert, str):
        raise Fehler(f"{label} fehlt.")
    wert = " ".join(wert.split())
    if len(wert) < kleinst:
        raise Fehler(f"{label}: bitte mindestens {kleinst} Zeichen." if kleinst > 1
                     else f"{label} fehlt.")
    if len(wert) > groesst:
        raise Fehler(f"{label}: höchstens {groesst} Zeichen.")
    return wert


def betrag_feld(body, schluessel="betrag"):
    cent = parse_euro(str(body.get(schluessel, ""))[:30])
    if cent is None or cent > MAX_CENT:
        raise Fehler("Bitte einen Betrag über 0 eingeben (z. B. 2,50), höchstens 10.000 €.")
    return cent


def plan_ok(plan):
    return isinstance(plan, dict) and all(
        isinstance(plan.get(str(t)), dict)
        and (plan[str(t)].get("typ") in TYPEN
             or (plan[str(t)].get("typ") == "eigen" and plan[str(t)].get("name")))
        for t in range(1, 25))


# ------------------------------------------------------------------ Daten + Logik
class Tixi:
    def __init__(self, ordner):
        self.lock = threading.RLock()
        os.makedirs(ordner, exist_ok=True)
        self.pfad = os.path.join(ordner, "tixi.json")
        self.d = self.standard()
        self.limits = {}
        self.admin_bis = {}
        self._gespeichert = ""
        try:
            with open(self.pfad, encoding="utf-8") as f:
                self.uebernimm(json.load(f))
        except (OSError, ValueError, Fehler):
            pass
        self._gespeichert = json.dumps(self.d, ensure_ascii=False)

    @staticmethod
    def standard():
        return {"konten": {}, "produkte": [], "ideen": [], "kasse": {}, "advent": {},
                "sessions": {}, "plan": {str(t): {"typ": ty} for t, ty in ADVENT_PLAN.items()}}

    def uebernimm(self, daten, sessions_behalten=False):
        if not isinstance(daten, dict):
            raise Fehler("Das ist kein gültiges Tixi-Backup.")
        neu = self.standard()
        for k, vorlage in neu.items():
            if k in daten and type(daten[k]) is type(vorlage):
                neu[k] = daten[k]
        if not plan_ok(neu["plan"]):
            neu["plan"] = self.standard()["plan"]
        if sessions_behalten:
            neu["sessions"] = self.d["sessions"]
        self.d = neu

    def speichern_wenn_geaendert(self):
        jetzt = json.dumps(self.d, ensure_ascii=False)
        if jetzt == self._gespeichert:
            return
        tmp = self.pfad + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(jetzt)
        os.replace(tmp, self.pfad)
        self._gespeichert = jetzt

    # ---------- Sicherheit ----------
    def zu_viele(self, schluessel, maximal, sekunden):
        jetzt = time.time()
        liste = [t for t in self.limits.get(schluessel, []) if jetzt - t < sekunden]
        self.limits[schluessel] = liste
        return len(liste) >= maximal

    def merke(self, schluessel):
        self.limits.setdefault(schluessel, []).append(time.time())

    @staticmethod
    def hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def session(self, token):
        """Gibt (Sitzung, Hash) zurück oder (None, None)."""
        if not token:
            return None, None
        h = self.hash(token)
        s = self.d["sessions"].get(h)
        if not isinstance(s, dict) or s.get("code") not in self.d["konten"]:
            return None, None
        jetzt = time.time()
        if jetzt - s.get("zuletzt", 0) > SESSION_TAGE * 86400:
            self.d["sessions"].pop(h, None)
            return None, None
        if jetzt - s["zuletzt"] > 3600:  # nicht bei jeder Anfrage neu speichern
            s["zuletzt"] = jetzt
        return s, h

    def aufraeumen(self, code):
        jetzt = time.time()
        sess = self.d["sessions"]
        for h in [h for h, s in sess.items() if jetzt - s.get("zuletzt", 0) > SESSION_TAGE * 86400]:
            sess.pop(h, None)
        eigene = sorted((s.get("zuletzt", 0), h) for h, s in sess.items() if s.get("code") == code)
        for _, h in eigene[:-10]:  # höchstens 10 Geräte pro Konto
            sess.pop(h, None)

    # ---------- Guthaben ----------
    def _k_hole(self, code):
        e = self.d["kasse"].get(code)
        if not isinstance(e, dict):
            return None
        e.setdefault("cent", 0)
        e.setdefault("buchungen", [])
        return e

    def _k_neu(self, code):
        gestern = (heute_datum() - timedelta(days=1)).isoformat()
        e = self.d["kasse"][code] = {"cent": 0, "letzte": gestern, "buchungen": []}
        return e

    @staticmethod
    def _buche(e, cent, text, von=""):
        e["cent"] += cent
        e["buchungen"].append({"datum": heute_datum().isoformat(), "cent": cent,
                               "text": text, "von": von})
        e["buchungen"] = e["buchungen"][-200:]

    def tagesgeld(self, code):
        """Jeden Tag 1 Euro, auch für Tage ohne Besuch. Gibt die neuen Cent zurück."""
        heute = heute_datum()
        e = self._k_hole(code)
        if e is None:
            e = self.d["kasse"][code] = {"cent": 0, "letzte": heute.isoformat(), "buchungen": []}
            self._buche(e, TAGESGELD_CENT, "Tagesgeld (Start)")
            return TAGESGELD_CENT
        try:
            letzte = date.fromisoformat(e.get("letzte", ""))
        except ValueError:
            letzte = heute
        tage = min((heute - letzte).days, 3650)
        if tage <= 0:
            return 0
        self._buche(e, tage * TAGESGELD_CENT,
                    "Tagesgeld" if tage == 1 else f"Tagesgeld ({tage} Tage)")
        e["letzte"] = heute.isoformat()
        return tage * TAGESGELD_CENT

    def stand(self, code):
        e = self._k_hole(code)
        return e["cent"] if e else 0

    def buchen(self, code, cent, text, von=""):
        e = self._k_hole(code) or self._k_neu(code)
        self._buche(e, cent, text, von)
        return e["cent"]

    def ueberweisen(self, von_code, an_code, cent, von_name, an_name, notiz=""):
        absender = self._k_hole(von_code) or self._k_neu(von_code)
        empfaenger = self._k_hole(an_code) or self._k_neu(an_code)
        if cent <= 0 or von_code == an_code or absender["cent"] < cent:
            return False
        zusatz = f": {notiz}" if notiz else ""
        self._buche(absender, -cent, f"Geld an {an_name}{zusatz}", von_name)
        self._buche(empfaenger, cent, f"Geld von {von_name}{zusatz}", von_name)
        return True

    # ---------- Adventskalender ----------
    def adv(self, code):
        jahr = heute_datum().year
        a = self.d["advent"].get(code)
        if not isinstance(a, dict):
            a = self.d["advent"][code] = {}
        a.setdefault("geoeffnet", [])
        a.setdefault("gutscheine", [])
        a.setdefault("schrift", False)
        if a.get("jahr") != jahr:  # neues Jahr = neuer Kalender
            a["jahr"] = jahr
            a["geoeffnet"] = []
        return a

    def _oeffne(self, code, tag):
        inhalt = self.d["plan"][str(tag)]
        typ = inhalt["typ"]
        a = self.adv(code)
        a["geoeffnet"].append(tag)
        gutschein = None
        if typ == "schrift":
            a["schrift"] = True
        else:
            neue_id = max([g["id"] for g in a["gutscheine"]] + [0]) + 1
            gutschein = {"id": neue_id, "typ": typ, "name": inhalt.get("name", ""),
                         "tag": tag, "status": "offen", "info": ""}
            a["gutscheine"].append(gutschein)
        return typ, gutschein, anzeige(inhalt)[0]

    # ---------- Zustand für die Seite ----------
    def zustand(self, code, admin):
        a = self.adv(code)
        plan = self.d["plan"]
        tueren = []
        for t in range(1, 25):
            offen = t in a["geoeffnet"]
            name, icon = anzeige(plan[str(t)])
            zeigen = offen or admin
            tueren.append({"tag": t, "offen": offen,
                           "typ": plan[str(t)]["typ"] if zeigen else None,
                           "name": name if zeigen else None, "icon": icon if zeigen else None})
        gutscheine = []
        for g in a["gutscheine"]:
            name, icon = anzeige(g)
            nr = "TIXI-" + hashlib.sha256(f"{code}{g['id']}".encode()).hexdigest()[:6].upper()
            gutscheine.append({"id": g["id"], "typ": g["typ"], "titel": name, "icon": icon,
                               "tag": g["tag"], "status": g["status"], "info": g.get("info", ""),
                               "nr": nr})
        e = self._k_hole(code)
        z = {
            "name": self.d["konten"][code]["name"],
            "heute": heute_datum().isoformat(), "saison": saison_heute(),
            "advent_tag": advent_tag(), "admin": bool(admin),
            "cent": e["cent"] if e else 0,
            "buchungen": list(reversed(e["buchungen"][-100:])) if e else [],
            "produkte": self.d["produkte"],
            "konten": sorted((k["name"] for k in self.d["konten"].values()), key=str.lower),
            "schrift": bool(a["schrift"]), "tueren": tueren, "gutscheine": gutscheine,
            "typen": [[t, n, i] for t, (n, i) in TYPEN.items()],
        }
        if admin:
            z["ideen"] = [{"id": i["id"], "text": i["text"], "datum": i.get("datum", ""),
                           "von": i.get("von", "?")} for i in self.d["ideen"]]
        return z

    def antwort(self, ctx, **extra):
        return {"z": self.zustand(ctx["code"], ctx["admin"]), **extra}

    def konto_code(self, name):
        for code, k in self.d["konten"].items():
            if k["name"] == name:
                return code
        return None

    # ================== API ==================
    def api_konto_neu(self, ctx, body):
        schluessel = "neu:" + ctx["ip"]
        if self.zu_viele(schluessel, 10, 3600):
            raise Fehler("Von hier wurden gerade viele Konten erstellt. Bitte versuche es später.", 429)
        name = text_feld(body, "name", 2, 20, "Dein Tixi-Name")
        if not all(c.isalnum() or c in " -_.'" for c in name):
            raise Fehler("Dein Tixi-Name darf nur Buchstaben, Zahlen, Leerzeichen und - _ . enthalten.")
        if any(k["name"].lower() == name.lower() for k in self.d["konten"].values()):
            raise Fehler("Dieser Tixi-Name ist schon vergeben. Nimm einen anderen.")
        while True:
            code = "".join(secrets.choice(CODE_ZEICHEN) for _ in range(8))
            if code not in self.d["konten"]:  # jeden Code gibt es nur einmal
                break
        self.d["konten"][code] = {"name": name, "erstellt": heute_datum().isoformat()}
        self.merke(schluessel)
        return {"code": zeige_code(code), "name": name}

    def api_login(self, ctx, body):
        schluessel = "login:" + ctx["ip"]
        if self.zu_viele(schluessel, 10, 300):
            raise Fehler("Zu viele falsche Codes. Bitte warte ein paar Minuten.", 429)
        code = normalisiere_code(str(body.get("code", ""))[:30])
        if code not in self.d["konten"]:
            self.merke(schluessel)
            raise Fehler("Diesen Code gibt es nicht. Bitte prüfe ihn oder erstelle ein neues Konto.", 401)
        token = secrets.token_urlsafe(24)
        self.d["sessions"][self.hash(token)] = {"code": code, "zuletzt": time.time()}
        self.aufraeumen(code)
        plus = self.tagesgeld(code)
        return {"token": token, "z": self.zustand(code, False), "plus": plus}

    def api_logout(self, ctx, body):
        self.d["sessions"].pop(ctx["hash"], None)
        self.admin_bis.pop(ctx["hash"], None)
        return {}

    def api_zustand(self, ctx, body):
        plus = self.tagesgeld(ctx["code"])
        return self.antwort(ctx, plus=plus)

    def api_admin_an(self, ctx, body):
        schluessel = "admin:" + ctx["ip"]
        if self.zu_viele(schluessel, 5, 600):
            raise Fehler("Zu viele falsche Passwörter. Bitte warte ein paar Minuten.", 429)
        eingabe = str(body.get("passwort", ""))[:100]
        if not hmac.compare_digest(eingabe.encode(), ADMIN_PASSWORT.encode()):
            self.merke(schluessel)
            raise Fehler("Das Passwort ist falsch.", 403)
        self.admin_bis[ctx["hash"]] = time.time() + 1800
        ctx["admin"] = True
        return self.antwort(ctx)

    def api_admin_ende(self, ctx, body):
        self.admin_bis.pop(ctx["hash"], None)
        ctx["admin"] = False
        return self.antwort(ctx)

    # ---------- Preisliste (nur Admin) ----------
    def api_produkt(self, ctx, body):
        aktion = body.get("aktion")
        liste = self.d["produkte"]
        if aktion == "loeschen":
            self.d["produkte"] = [p for p in liste if p["id"] != body.get("id")]
            return self.antwort(ctx)
        name = text_feld(body, "name", 1, 60, "Name")
        preis = text_feld(body, "preis", 1, 20, "Preis")
        if aktion == "neu":
            if len(liste) >= 300:
                raise Fehler("Die Preisliste ist voll (300 Produkte).")
            liste.append({"id": secrets.token_hex(4), "name": name, "preis": preis})
        elif aktion == "aendern":
            prod = next((p for p in liste if p["id"] == body.get("id")), None)
            if prod is None:
                raise Fehler("Dieses Produkt gibt es nicht mehr.")
            prod["name"], prod["preis"] = name, preis
        else:
            raise Fehler("Unbekannte Aktion.")
        return self.antwort(ctx)

    # ---------- Ideen ----------
    def api_idee(self, ctx, body):
        """Eine Idee schreiben: geht nur mit einem offenen Ideen-Gutschein."""
        text = text_feld(body, "text", 1, 500, "Deine Idee")
        a = self.adv(ctx["code"])
        g = next((g for g in a["gutscheine"] if g["id"] == body.get("gutschein_id")
                  and g["typ"] == "idee" and g["status"] == "offen"), None)
        if g is None:
            raise Fehler("Dafür brauchst du einen offenen Ideen-Gutschein.")
        if len(self.d["ideen"]) >= 2000:
            raise Fehler("Es gibt gerade zu viele Ideen. Bitte versuche es später.")
        self.d["ideen"].append({"id": secrets.token_hex(4), "text": text,
                                "datum": heute_datum().isoformat(),
                                "von": self.d["konten"][ctx["code"]]["name"], "konto": ctx["code"]})
        g["status"], g["info"] = "eingeloest", "Idee gespeichert"
        return self.antwort(ctx)

    def api_idee_admin(self, ctx, body):
        idee = next((i for i in self.d["ideen"] if i["id"] == body.get("id")), None)
        if idee is None:
            raise Fehler("Diese Idee gibt es nicht mehr.")
        if body.get("aktion") == "karte":
            name = text_feld(body, "name", 1, 60, "Name")
            preis = text_feld(body, "preis", 1, 20, "Preis")
            self.d["produkte"].append({"id": secrets.token_hex(4), "name": name, "preis": preis})
        elif body.get("aktion") != "loeschen":
            raise Fehler("Unbekannte Aktion.")
        self.d["ideen"] = [i for i in self.d["ideen"] if i["id"] != idee["id"]]
        return self.antwort(ctx)

    # ---------- Geld ----------
    def api_senden(self, ctx, body):
        an = text_feld(body, "an", 1, 20, "Empfänger")
        an_code = self.konto_code(an)
        if an_code is None or an_code == ctx["code"]:
            raise Fehler("Bitte wähle, wer das Geld bekommen soll.")
        cent = betrag_feld(body)
        notiz = " ".join(str(body.get("notiz", "")).split())[:60]
        stand = self.stand(ctx["code"])
        if cent > stand:
            raise Fehler(f"Du hast nur {euro(stand)}. So viel kannst du nicht senden.")
        name = self.d["konten"][ctx["code"]]["name"]
        if not self.ueberweisen(ctx["code"], an_code, cent, name, an, notiz):
            raise Fehler("Das Geld konnte nicht gesendet werden.")
        return self.antwort(ctx, cent=cent, an=an)

    def api_buchen(self, ctx, body):
        name = text_feld(body, "konto", 1, 20, "Konto")
        code = self.konto_code(name)
        if code is None:
            raise Fehler("Dieses Konto gibt es nicht.")
        cent = betrag_feld(body)
        ab = body.get("art") == "ab"
        notiz = " ".join(str(body.get("notiz", "")).split())[:60] or (
            "Kauf bei Tixi" if ab else "Gutschrift von Tixi")
        von = self.d["konten"][ctx["code"]]["name"]
        neu = self.buchen(code, -cent if ab else cent, notiz, von)
        return self.antwort(ctx, cent=cent, konto=name, art="ab" if ab else "gut", neu=neu)

    # ---------- Adventskalender ----------
    def _pruefe_tag(self, body):
        heute = advent_tag()
        if not heute:
            raise Fehler("Den Adventskalender gibt es nur vom 1. bis 24. Dezember.")
        try:
            tag = int(body.get("tag"))
        except (TypeError, ValueError):
            raise Fehler("Diese Tür gibt es nicht.")
        if not 1 <= tag <= 24:
            raise Fehler("Diese Tür gibt es nicht.")
        if tag > heute:
            raise Fehler("Diese Tür darfst du noch nicht öffnen.")
        return tag

    def api_oeffne(self, ctx, body):
        tag = self._pruefe_tag(body)
        if tag in self.adv(ctx["code"])["geoeffnet"]:
            raise Fehler("Diese Tür ist schon offen.")
        typ, g, name = self._oeffne(ctx["code"], tag)
        text = TEXTE.get(typ) or f"Du hast einen Gutschein gewonnen:\n{name}"
        return self.antwort(ctx, ergebnis={"tag": tag, "typ": typ, "name": name, "text": text,
                                           "gutschein_id": g["id"] if g else None})

    def api_alle(self, ctx, body):
        heute = advent_tag()
        if not heute:
            raise Fehler("Den Adventskalender gibt es nur vom 1. bis 24. Dezember.")
        offen = [t for t in range(1, heute + 1) if t not in self.adv(ctx["code"])["geoeffnet"]]
        if not offen:
            raise Fehler("Alle Türen, die du öffnen darfst, sind schon offen.")
        zaehler, upgrade, ideen = {}, False, False
        for tag in offen:
            typ, g, name = self._oeffne(ctx["code"], tag)
            if typ == "schrift":
                upgrade = True
            else:
                zaehler[name] = zaehler.get(name, 0) + 1
                ideen = ideen or typ == "idee"
        return self.antwort(ctx, anzahl=len(offen), zaehler=zaehler, upgrade=upgrade, ideen=ideen)

    def api_einloesen(self, ctx, body):
        """Gutscheine einlösen (einzeln oder viele). Die Seite druckt sie danach."""
        ids = body.get("ids")
        infos = body.get("infos") if isinstance(body.get("infos"), dict) else {}
        if not isinstance(ids, list) or not ids:
            raise Fehler("Bitte wähle Gutscheine aus.")
        a = self.adv(ctx["code"])
        fertig, uebersprungen = [], 0
        for g in a["gutscheine"]:
            if g["id"] not in ids or g["status"] != "offen" or g["typ"] == "idee":
                continue
            if g["typ"] == "pack_wahl":
                wahl = " ".join(str(infos.get(str(g["id"]), "")).split())[:60]
                if not wahl:
                    uebersprungen += 1
                    continue
                g["info"] = "Pack: " + wahl
            g["status"] = "eingeloest"
            fertig.append(g["id"])
        z = self.zustand(ctx["code"], ctx["admin"])
        return {"z": z, "gedruckt": [g for g in z["gutscheine"] if g["id"] in fertig],
                "uebersprungen": uebersprungen}

    def api_tuer(self, ctx, body):
        """Admin: Inhalt einer Tür ändern oder zwei Türen tauschen (gilt für alle Konten)."""
        try:
            tag = int(body.get("tag"))
            mit = int(body.get("mit")) if body.get("aktion") == "tauschen" else None
        except (TypeError, ValueError):
            raise Fehler("Diese Tür gibt es nicht.")
        plan = self.d["plan"]
        if not 1 <= tag <= 24 or (mit is not None and not 1 <= mit <= 24):
            raise Fehler("Diese Tür gibt es nicht.")
        if body.get("aktion") == "tauschen":
            plan[str(tag)], plan[str(mit)] = plan[str(mit)], plan[str(tag)]
        elif body.get("aktion") == "setzen":
            typ = body.get("typ")
            if typ == "eigen":
                plan[str(tag)] = {"typ": "eigen", "name": text_feld(body, "name", 1, 60, "Name")}
            elif typ in TYPEN:
                plan[str(tag)] = {"typ": typ}
            else:
                raise Fehler("Unbekannter Inhalt.")
        else:
            raise Fehler("Unbekannte Aktion.")
        return self.antwort(ctx)

    # ---------- Sicherung ----------
    def api_backup(self, ctx, body):
        daten = {k: v for k, v in self.d.items() if k != "sessions"}
        return {"daten": daten, "datum": heute_datum().isoformat()}

    def api_restore(self, ctx, body):
        daten = body.get("daten")
        if not isinstance(daten, dict) or not isinstance(daten.get("konten"), dict):
            raise Fehler("Das ist kein gültiges Tixi-Backup.")
        self.uebernimm(daten, sessions_behalten=True)
        if ctx["code"] not in self.d["konten"]:
            raise Fehler("Dein Konto ist im Backup nicht enthalten. Es wurde nichts geändert.")
        return self.antwort(ctx)


ROUTEN = {  # Pfad -> (wer darf, Methode)
    "/api/konto/neu": ("offen", "api_konto_neu"),
    "/api/login": ("offen", "api_login"),
    "/api/logout": ("konto", "api_logout"),
    "/api/zustand": ("konto", "api_zustand"),
    "/api/admin": ("konto", "api_admin_an"),
    "/api/admin/ende": ("konto", "api_admin_ende"),
    "/api/idee": ("konto", "api_idee"),
    "/api/senden": ("konto", "api_senden"),
    "/api/advent/oeffne": ("konto", "api_oeffne"),
    "/api/advent/alle": ("konto", "api_alle"),
    "/api/gutschein/einloesen": ("konto", "api_einloesen"),
    "/api/admin/produkt": ("admin", "api_produkt"),
    "/api/admin/idee": ("admin", "api_idee_admin"),
    "/api/admin/buchen": ("admin", "api_buchen"),
    "/api/admin/tuer": ("admin", "api_tuer"),
    "/api/admin/backup": ("admin", "api_backup"),
    "/api/admin/restore": ("admin", "api_restore"),
}

TIXI = None
SICHERHEIT = {
    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                               "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Tixi"

    def log_message(self, fmt, *args):  # kurz und ohne Inhalte
        sys.stdout.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    def _senden(self, status, daten, typ, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Cache-Control", "no-store")
        for k, v in SICHERHEIT.items():
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(daten)

    def _json(self, status, obj):
        self._senden(status, json.dumps(obj, ensure_ascii=False).encode(),
                     "application/json; charset=utf-8")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        pfad = self.path.split("?")[0]
        if pfad in ("/", "/index.html"):
            self._senden(200, SEITE.encode(), "text/html; charset=utf-8")
        elif pfad == "/healthz":
            self._senden(200, b"ok", "text/plain")
        elif pfad == "/favicon.ico":
            self._senden(204, b"", "image/x-icon")
        else:
            self._json(404, {"fehler": "Diese Seite gibt es nicht."})

    def do_POST(self):
        pfad = self.path.split("?")[0]
        route = ROUTEN.get(pfad)
        if route is None:
            self.close_connection = True
            return self._json(404, {"fehler": "Diese Seite gibt es nicht."})
        try:
            laenge = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            laenge = -1
        grenze = 12_000_000 if pfad == "/api/admin/restore" else 100_000
        if not 0 <= laenge <= grenze:
            self.close_connection = True
            return self._json(413, {"fehler": "Die Anfrage ist zu groß."})
        try:
            body = json.loads(self.rfile.read(laenge) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"fehler": "Das hat nicht geklappt (ungültige Anfrage)."})
        ip = (self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
              or self.client_address[0])[:60]
        art, methode = route
        try:
            with TIXI.lock:
                ctx = {"ip": ip}
                if art != "offen":
                    auth = self.headers.get("Authorization", "")
                    sess, hsh = TIXI.session(auth[7:] if auth.startswith("Bearer ") else "")
                    if sess is None:
                        raise Fehler("Bitte melde dich an.", 401)
                    ctx.update(code=sess["code"], hash=hsh,
                               admin=TIXI.admin_bis.get(hsh, 0) > time.time())
                    if art == "admin" and not ctx["admin"]:
                        raise Fehler("Dafür brauchst du das Admin-Passwort.", 403)
                antwort = getattr(TIXI, methode)(ctx, body)
                TIXI.speichern_wenn_geaendert()
        except Fehler as e:
            return self._json(e.status, {"fehler": e.text})
        except Exception as e:  # nie Details nach außen geben
            sys.stderr.write("FEHLER in %s: %r\n" % (pfad, e))
            return self._json(500, {"fehler": "Da ist etwas schiefgegangen. Bitte versuche es nochmal."})
        self._json(200, antwort)


def main():
    global TIXI
    TIXI = Tixi(DATEN_ORDNER)
    if not os.environ.get("ADMIN_PASSWORT"):
        print("ACHTUNG: Es gilt das Standard-Admin-Passwort 'Pepsi'. Setze auf Render die "
              "Environment Variable ADMIN_PASSWORT auf ein eigenes Passwort!")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Tixi läuft auf Port {PORT}. Daten: {DATEN_ORDNER}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


SEITE = r"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tixi</title>
<style>
:root{--text:#1f2937;--muted:#6b7280;--akzent:#f97316;--akzent2:#ea580c;--linie:#fed7aa;--zeile:#fff7ed;--rot:#dc2626;--gruen:#16a34a;
--font:system-ui,-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;--ftitel:var(--font)}
body.schoen{--font:Georgia,'Palatino Linotype',Palatino,'Book Antiqua','Times New Roman',serif;
--ftitel:'Brush Script MT','Segoe Script','Snell Roundhand','Apple Chancery','Lucida Handwriting',cursive}
*{box-sizing:border-box}
body{margin:0;font-family:var(--font);color:var(--text);background:#bfdbfe;min-height:100vh}
#szene{position:fixed;inset:0;z-index:-1}#szene svg{width:100%;height:100%;display:block}
#app{max-width:480px;margin:0 auto;padding:14px;min-height:100vh;position:relative}
button,input,select{font:inherit}
button{cursor:pointer;border:0;border-radius:12px;padding:10px 16px;background:#fed7aa;color:var(--text)}
button:active{transform:scale(.97)}
button:disabled{opacity:.45;cursor:default}
button.primaer{background:var(--akzent);color:#fff;font-weight:600}
button.gruen{background:var(--gruen);color:#fff;font-weight:600}
button.rot{background:var(--rot);color:#fff}
button.klein{padding:4px 9px;background:transparent;color:var(--akzent2)}
button.klein.rot{background:transparent;color:var(--rot)}
button.gross{font-size:21px;font-weight:700;padding:15px 44px;background:var(--akzent);color:#fff}
button.gross.rot{background:var(--rot);font-size:17px;padding:11px 28px}
button.geld{background:#fff;color:var(--gruen);font-weight:700}
button.geld.minus{color:var(--rot)}
button.konto{background:#fff;font-size:14px;padding:6px 14px}
button.ecke{position:absolute;top:14px;width:42px;height:42px;padding:0;background:#fff;border:1px solid var(--linie)}
button.ecke.l{left:14px}button.ecke.r{right:14px}
input,select{width:100%;padding:10px;border:1px solid var(--linie);border-radius:10px;background:#fff;color:var(--text);margin:4px 0 8px}
input.mono{font-family:Courier New,monospace;letter-spacing:.08em;font-size:17px;text-transform:uppercase}
label{font-size:14px}
.mitte{display:flex;flex-direction:column;align-items:center;gap:16px;padding-top:16px;min-height:calc(100vh - 28px);text-align:center}
.von{font-weight:700;font-size:15px;margin-top:4px}.rolle{font-size:13px;margin-top:-12px}
.titel{position:relative;display:inline-block;font-family:var(--ftitel);font-size:clamp(76px,24vw,120px);font-weight:800;color:var(--akzent2);line-height:1.05;margin:44px 0 10px}
body.schoen .titel{font-weight:400;font-size:clamp(88px,28vw,140px)}
.muetze{position:absolute;width:.95em;font-size:inherit;top:-.45em;right:-.28em;pointer-events:none}
.mitte .abstand{flex:1}
.panel{background:#fff;border-radius:14px;padding:16px;margin-top:56px;box-shadow:0 2px 12px #0002}
.panel h2{margin:0 0 12px;text-align:center}
.panel h3{margin:0 0 8px}
ul.liste{list-style:none;padding:0;margin:0;display:grid;gap:8px}
ul.liste li{display:flex;justify-content:space-between;align-items:center;gap:8px;background:var(--zeile);border:1px solid var(--linie);border-radius:12px;padding:12px 14px;font-size:18px}
ul.liste li.leer{color:var(--muted);justify-content:center}
.rechts{display:flex;align-items:center;gap:2px}.rechts b{color:var(--akzent2);margin-right:4px}
.zeile{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}
.mitteln{justify-content:center}
.tabs{display:flex;gap:6px;flex-wrap:wrap;justify-content:center;margin:14px 0 4px}
.tabs button.an{background:var(--akzent);color:#fff}
.box2{border:1px solid var(--linie);border-radius:12px;padding:12px;margin-top:8px}
.box2 h4{margin:0 0 6px}
.fehler{color:var(--rot);margin:6px 0 0;min-height:1.2em}.ok{color:var(--gruen)}
.leer{color:var(--muted)}.klein-text{font-size:12px;color:var(--muted)}
.trenner{height:1px;background:var(--linie);margin:14px 0}
.gitter{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:10px 0}
.gitter button{height:62px;padding:2px;font-weight:700;font-size:17px;line-height:1.3;background:#fecaca}
.gitter button.offen{background:#bbf7d0}.gitter button.admin{background:#fde68a}
.gitter button.zu{background:#e5e7eb}
.ueber{position:fixed;inset:0;background:#0006;display:flex;align-items:center;justify-content:center;padding:14px;z-index:20}
.box{background:#fff;border-radius:14px;padding:18px;max-width:440px;width:100%;max-height:92vh;overflow:auto;position:relative}
.box h3{margin:0 0 10px;padding-right:30px}
.box .x{position:absolute;top:8px;right:8px;padding:4px 10px;background:transparent}
.gz{display:flex;align-items:center;gap:8px;background:var(--zeile);border:1px solid var(--linie);border-radius:12px;padding:8px 10px;margin:6px 0}
.gz.alt{opacity:.6}.gz input{width:auto;margin:0}.gz .gtext{flex:1}.gz small{display:block;color:var(--muted)}
.gz.alt .gtext{color:var(--muted)}
.buchungen{font-family:Courier New,monospace;font-size:13px;background:var(--zeile);border-radius:10px;padding:8px;max-height:200px;overflow:auto}
.buchungen div{padding:1px 0}.plus{color:var(--gruen)}.minus{color:var(--rot)}
.code{font-family:Courier New,monospace;font-size:28px;font-weight:700;letter-spacing:.12em;text-align:center;text-transform:none}
#toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);background:#1f2937;color:#fff;padding:11px 18px;border-radius:12px;z-index:30;display:none;max-width:90vw;text-align:center}
#toast.an{display:block}#toast.fehler{background:var(--rot);color:#fff}
#druck{display:none}
.blatt{display:flex;flex-wrap:wrap;gap:6mm}
.karte{width:9cm;height:5cm;border:2px dashed var(--akzent2);border-radius:10px;padding:8px 12px;text-align:center;display:flex;flex-direction:column;justify-content:center;break-inside:avoid;page-break-inside:avoid;background:#fff;color:#1f2937}
.karte .marke{font-family:var(--ftitel);color:var(--akzent2);font-size:32px;line-height:1;font-weight:700}
body.schoen .karte .marke{font-size:44px;font-weight:400}
.karte .kname{font-size:16px;font-weight:700;margin:6px 0 2px}.karte .kinfo{font-size:12px;color:var(--muted)}
.karte .klein{font-size:10px;color:var(--muted);margin-top:4px}
.preisblatt{max-width:600px;margin:30px auto;font-size:20px}
.preisblatt h1{color:var(--akzent2);font-family:var(--ftitel);font-size:54px;margin:0}
.preisblatt table{width:100%;border-collapse:collapse}.preisblatt td{padding:10px 6px;border-bottom:1px solid var(--linie)}
.preisblatt td.p{text-align:right;font-weight:700;color:var(--akzent2)}
@media print{body>*:not(#druck){display:none!important}#druck{display:block}body{background:#fff}@page{margin:10mm}}
</style>
</head>
<body>
<div id="szene"></div>
<main id="app"></main>
<div id="druck"></div>
<div id="toast"></div>
<script>
'use strict';
const $=(s,r=document)=>r.querySelector(s);
function h(tag,a,...kids){const e=document.createElement(tag);for(const k in a||{}){const v=a[k];if(v==null||v===false)continue;
 if(k==='class')e.className=v;else if(k.startsWith('on'))e.addEventListener(k.slice(2),v);else if(k==='value')e.value=v;
 else if(k==='checked')e.checked=true;else e.setAttribute(k,v===true?'':v)}
 for(const c of kids.flat(Infinity)){if(c==null||c===false)continue;e.append(c)}return e}
const frag=s=>{const t=document.createElement('template');t.innerHTML=s;return t.content.firstElementChild};
const euro=c=>(c<0?'-':'')+Math.floor(Math.abs(c)/100)+','+String(Math.abs(c)%100).padStart(2,'0')+' €';
const parseEuro=t=>{const m=/(\d+)(?:[.,](\d{1,2}))?/.exec(t||'');if(!m)return null;const c=+m[1]*100+ +(m[2]||'0').padEnd(2,'0');return c>0?c:null};
const datumDe=iso=>{const m=/^(\d{4})-(\d\d)-(\d\d)/.exec(iso||'');return m?m[3]+'.'+m[2]+'.'+m[1]:(iso||'')};
const VON='von Umut, Carl, Florens, Nam, Raphael';
const S={token:'',z:null,seite:'home',tool:'produkt',edit:null};
try{S.token=localStorage.getItem('tixi_token')||''}catch(e){}

function toast(t,fehler){const e=$('#toast');e.textContent=t;e.className='an'+(fehler?' fehler':'');clearTimeout(toast.t);toast.t=setTimeout(()=>{e.className=''},4000)}
async function api(pfad,daten){
 let r;try{r=await fetch(pfad,{method:'POST',headers:Object.assign({'Content-Type':'application/json'},S.token?{Authorization:'Bearer '+S.token}:{}),body:JSON.stringify(daten||{})})}
 catch(e){throw new Error('Keine Verbindung zum Server.')}
 const j=await r.json().catch(()=>({}));
 if(r.status===401&&S.token&&pfad!=='/api/login'){abmelden(true)}
 if(!r.ok)throw new Error(j.fehler||'Das hat nicht geklappt.');return j}
async function tu(fn,ziel){try{await fn()}catch(e){if(ziel)ziel.textContent=e.message;else toast(e.message,true)}}
function modal(titel,fest){const ueber=h('div',{class:'ueber'});const box=h('div',{class:'box'});
 const zu=()=>ueber.remove();box.zu=zu;
 if(!fest){box.append(h('button',{class:'x',onclick:zu},'✕'));ueber.addEventListener('click',e=>{if(e.target===ueber)zu()})}
 if(titel)box.append(h('h3',{},titel));box.inhalt=h('div');box.append(box.inhalt);ueber.append(box);document.body.append(ueber);return box}
function drucken(knoten){$('#druck').replaceChildren(knoten);window.print()}
window.addEventListener('afterprint',()=>$('#druck').replaceChildren());

/* ---------- Hintergrund je Jahreszeit ---------- */
function rng(s){return()=>{s|=0;s=s+0x6D2B79F5|0;let t=Math.imul(s^s>>>15,1|s);t=t+Math.imul(t^t>>>7,61|t)^t;return((t^t>>>14)>>>0)/4294967296}}
function szene(saison){
 const W=480,H=800,r=rng({fruehling:11,sommer:22,herbst:33,winter:44}[saison]),u=(a,b)=>a+r()*(b-a);
 const bg={fruehling:'#bae6fd',sommer:'#7dd3fc',herbst:'#fef3c7',winter:'#bfdbfe'}[saison];let s='';
 const sonne=()=>{let t='';for(let k=0;k<12;k++){const a=k*Math.PI/6;t+=`<line x1="${410+Math.cos(a)*46}" y1="${80+Math.sin(a)*46}" x2="${410+Math.cos(a)*66}" y2="${80+Math.sin(a)*66}" stroke="#facc15" stroke-width="5" stroke-linecap="round"/>`}
  return t+'<circle cx="410" cy="80" r="38" fill="#facc15" stroke="#eab308" stroke-width="2"/>'};
 if(saison==='sommer'){s+=sonne()+`<rect x="0" y="${H*.82}" width="${W}" height="${H*.2}" fill="#4ade80"/>`;
  const f=['#f472b6','#fb7185','#c084fc','#ffffff','#93c5fd','#fca5a5'],bl=[];
  for(let i=0;i<34;i++)bl.push([u(12,W-12),u(H*.84,H*.97),u(6,10),f[Math.floor(r()*f.length)]]);
  bl.sort((a,b)=>a[1]-b[1]).forEach(([x,y,z,c])=>{s+=`<line x1="${x}" y1="${y}" x2="${x}" y2="${y+z*3.5}" stroke="#15803d" stroke-width="2"/>`;
   for(let k=0;k<6;k++){const a=k*Math.PI/3;s+=`<circle cx="${x+Math.cos(a)*z*.9}" cy="${y+Math.sin(a)*z*.9}" r="${z*.6}" fill="${c}"/>`}s+=`<circle cx="${x}" cy="${y}" r="${z*.55}" fill="#f59e0b"/>`})}
 else if(saison==='fruehling'){s+=sonne()+`<rect x="0" y="${H*.82}" width="${W}" height="${H*.2}" fill="#86efac"/>`;
  const be=[];for(let i=0;i<14;i++)be.push([u(18,W-18),u(H*.86,H*.95),u(10,16)]);
  be.sort((a,b)=>a[1]-b[1]).forEach(([x,y,z])=>{s+=`<path d="M${x-z} ${y-z*.6}Q${x} ${y-z*1.1} ${x+z} ${y-z*.6}Q${x+z*.6} ${y+z*.5} ${x} ${y+z}Q${x-z*.6} ${y+z*.5} ${x-z} ${y-z*.6}Z" fill="#ef4444" stroke="#b91c1c"/>`+
   `<path d="M${x-z*.6} ${y-z*.7}L${x} ${y-z*1.2}L${x+z*.6} ${y-z*.7}L${x} ${y-z*.55}Z" fill="#16a34a"/>`;
   [[-.4,-.2],[.3,-.3],[0,.1],[-.2,.45],[.35,.15]].forEach(([a,b])=>{s+=`<circle cx="${x+a*z}" cy="${y+b*z}" r="${z*.08}" fill="#fde047"/>`})})}
 else if(saison==='herbst'){s+=`<rect x="0" y="${H*.93}" width="${W}" height="${H*.1}" fill="#a16207"/>`;
  const f=['#facc15','#f59e0b','#f97316','#ea580c','#d97706','#fbbf24'];
  for(let i=0;i<70;i++){const x=u(0,W),y=u(0,H),z=u(9,18),a=u(0,360);
   s+=`<g transform="rotate(${a} ${x} ${y})"><ellipse cx="${x}" cy="${y}" rx="${z*.62}" ry="${z}" fill="${f[Math.floor(r()*f.length)]}" stroke="#b45309"/><line x1="${x}" y1="${y-z*.8}" x2="${x}" y2="${y+z*1.3}" stroke="#92400e"/></g>`}}
 else{s+=`<ellipse cx="${W*.2}" cy="${H*1.02}" rx="${W*.5}" ry="${H*.14}" fill="#fff" stroke="#e2e8f0"/><ellipse cx="${W*.75}" cy="${H*1.04}" rx="${W*.55}" ry="${H*.13}" fill="#fff" stroke="#e2e8f0"/>`;
  for(let i=0;i<80;i++)s+=`<circle cx="${u(0,W)}" cy="${u(0,H)}" r="${u(2,4.5)}" fill="#fff"/>`}
 return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMax slice" xmlns="http://www.w3.org/2000/svg"><rect width="${W}" height="${H}" fill="${bg}"/>${s}</svg>`}
const MUETZE='<svg class="muetze" viewBox="0 0 110 90"><path d="M12 62Q30 8 78 10Q64 30 92 62Z" fill="#dc2626" stroke="#991b1b"/><ellipse cx="52" cy="64" rx="48" ry="11" fill="#fff" stroke="#e2e8f0"/><circle cx="80" cy="10" r="10" fill="#fff" stroke="#e2e8f0"/></svg>';
function saisonLokal(){const m=new Date().getMonth()+1;return m>=3&&m<=5?'fruehling':m>=6&&m<=8?'sommer':m>=9&&m<=11?'herbst':'winter'}

/* ---------- Anmelden ---------- */
async function anmelden(code){const j=await api('/api/login',{code});S.token=j.token;try{localStorage.setItem('tixi_token',j.token)}catch(e){}
 S.z=j.z;S.seite='home';S.tool='produkt';S.edit=null;render();if(j.plus)toast('💶 Für dich gibt es '+euro(j.plus)+' Tagesgeld!')}
function abmelden(still){if(!still&&S.token)api('/api/logout').catch(()=>{});S.token='';S.z=null;try{localStorage.removeItem('tixi_token')}catch(e){}render()}
async function laden(){const j=await api('/api/zustand');S.z=j.z;if(j.plus)toast('💶 Für dich gibt es '+euro(j.plus)+' Tagesgeld!')}
async function gehe(seite){if(S.z&&S.z.admin){try{S.z=(await api('/api/admin/ende')).z}catch(e){}}S.seite=seite;S.tool='produkt';S.edit=null;render();if(seite!=='home')tu(async()=>{await laden();render()})}

function seiteLogin(){
 const code=h('input',{class:'mono',placeholder:'ABCD-EFGH',autocomplete:'off',autocapitalize:'characters',maxlength:12});
 const name=h('input',{placeholder:'z. B. Nam',maxlength:20,autocomplete:'off'});const msg=h('p',{class:'fehler'});
 const los=()=>tu(async()=>{msg.textContent='';await anmelden(code.value)},msg);
 const neu=()=>tu(async()=>{msg.textContent='';const j=await api('/api/konto/neu',{name:name.value});name.value='';codeFenster(j.name,j.code)},msg);
 code.addEventListener('keydown',e=>{if(e.key==='Enter')los()});name.addEventListener('keydown',e=>{if(e.key==='Enter')neu()});
 return h('div',{class:'mitte'},h('div',{class:'titel'},'Tixi'),
  h('div',{class:'panel',style:'margin-top:0;width:100%'},h('h3',{},'Anmelden'),h('label',{},'Dein Code:'),code,h('button',{class:'primaer',onclick:los},'Anmelden'),
   h('div',{class:'trenner'}),h('h3',{},'Neu hier? Konto erstellen'),h('label',{},'Dein Tixi-Name:'),name,h('button',{onclick:neu},'Konto erstellen'),msg))}
function codeFenster(name,code){const m=modal('Willkommen, '+name+'!',true);
 m.inhalt.append(h('p',{},'Das ist dein persönlicher Code. Schreib ihn dir gut auf: Nur mit ihm kommst du wieder in dein Konto. Jeden Code gibt es nur einmal.'),
  h('input',{class:'code',value:code,readonly:true,onfocus:e=>e.target.select()}),
  h('div',{class:'zeile mitteln'},h('button',{onclick:e=>{(navigator.clipboard?navigator.clipboard.writeText(code):Promise.reject()).then(()=>{e.target.textContent='✓ Kopiert'}).catch(()=>toast('Bitte den Code von Hand abschreiben.'))}},'📋 Code kopieren'),
  h('button',{class:'primaer',onclick:()=>{m.zu();tu(()=>anmelden(code))}},'Weiter zu Tixi')))}

/* ---------- Startseite ---------- */
function seiteHome(){const z=S.z;
 return h('div',{class:'mitte'},h('div',{class:'von'},VON),h('div',{class:'rolle'},'CEO & Founder = Nam'),
  h('div',{class:'titel'},'Tixi',z.saison==='winter'?frag(MUETZE):null),
  h('button',{class:'gross',onclick:()=>gehe('preise')},'Preis'),
  z.advent_tag?h('button',{class:'gross rot',onclick:()=>gehe('advent')},'🎁 Adventskalender'):null,
  h('button',{class:'geld'+(z.cent<0?' minus':''),onclick:guthabenFenster},'💶 Guthaben: '+euro(z.cent)),
  h('div',{class:'abstand'}),h('button',{class:'konto',onclick:()=>abmelden()},'👤 '+z.name+' · Abmelden'))}

/* ---------- Preisliste ---------- */
function preisText(){const z=S.z;return ['Tixi – Preisliste',VON,'',...(z.produkte.length?z.produkte.map(p=>p.name+': '+p.preis):['Noch keine Produkte.']),'','Stand: '+datumDe(z.heute)].join('\n')}
function druckePreise(){const z=S.z;drucken(h('div',{class:'preisblatt'},h('h1',{},'Tixi'),h('div',{class:'klein-text'},VON),h('table',{},...(z.produkte.length?z.produkte.map(p=>h('tr',{},h('td',{},p.name),h('td',{class:'p'},p.preis))):[h('tr',{},h('td',{},'Noch keine Produkte.'))])),h('p',{class:'klein-text'},'Stand: '+datumDe(z.heute))))}
function kopieren(t,meldung){(navigator.clipboard?navigator.clipboard.writeText(t):Promise.reject()).then(()=>toast(meldung||'Kopiert.')).catch(()=>{const a=h('textarea',{},t);document.body.append(a);a.select();try{document.execCommand('copy');toast(meldung||'Kopiert.')}catch(e){toast('Kopieren geht hier nicht.',true)}a.remove()})}
function weiterschicken(){const t=preisText(),m=modal('📤 Weiterschicken'),b=(txt,fn)=>h('button',{onclick:()=>{fn();m.zu()}},txt);
 m.inhalt.append(h('div',{class:'zeile'},
  navigator.share?b('📱 Teilen …',()=>navigator.share({title:'Tixi – Preisliste',text:t}).catch(()=>{})):null,
  b('📋 In Zwischenablage kopieren',()=>kopieren(t,'Die Preisliste ist kopiert.')),
  b('✉ Per E-Mail',()=>{location.href='mailto:?subject='+encodeURIComponent('Tixi – Preisliste')+'&body='+encodeURIComponent(t)}),
  b('💬 Per WhatsApp',()=>window.open('https://wa.me/?text='+encodeURIComponent(t),'_blank','noopener')),
  b('👥 Per Microsoft Teams',()=>{kopieren(t,'Kopiert. Füge den Text in Teams ein (Strg+V).');window.open('https://teams.microsoft.com/','_blank','noopener')}),
  b('💾 Als Textdatei speichern',()=>{const a=h('a',{href:URL.createObjectURL(new Blob([t],{type:'text/plain'})),download:'Tixi_Preisliste.txt'});document.body.append(a);a.click();a.remove()})))}
function schloss(){const z=S.z;if(z.admin)return tu(async()=>{const j=await api('/api/admin/ende');S.z=j.z;S.tool='produkt';S.edit=null;render()});adminPasswort()}
function adminPasswort(){const m=modal('🔒 Admin'),pw=h('input',{type:'password',placeholder:'Passwort',autocomplete:'off'}),msg=h('p',{class:'fehler'});
 const los=()=>tu(async()=>{const j=await api('/api/admin',{passwort:pw.value});S.z=j.z;m.zu();render()},msg);
 pw.addEventListener('keydown',e=>{if(e.key==='Enter')los()});m.inhalt.append(pw,h('button',{class:'primaer',onclick:los},'OK'),msg);pw.focus()}
function seitePreise(){const z=S.z;
 const liste=h('ul',{class:'liste'},...(z.produkte.length?z.produkte.map(p=>h('li',{},h('span',{},p.name),h('span',{class:'rechts'},h('b',{},p.preis),
  z.admin?[h('button',{class:'klein',title:'Ändern',onclick:()=>{S.edit={id:p.id};S.tool='produkt';render()}},'✎'),
   h('button',{class:'klein rot',title:'Löschen',onclick:()=>{if(confirm('„'+p.name+'“ löschen?'))tu(async()=>{S.z=(await api('/api/admin/produkt',{aktion:'loeschen',id:p.id})).z;render()})}},'✕')]:null))):[h('li',{class:'leer'},'Noch keine Produkte.')]));
 return h('div',{},h('button',{class:'ecke l',onclick:schloss,title:'Admin'},z.admin?'🔓':'🔒'),h('button',{class:'ecke r',onclick:()=>gehe('home')},'✕'),
  h('div',{class:'panel'},h('h2',{},'Preise'),liste,h('div',{class:'zeile mitteln'},h('button',{onclick:druckePreise},'🖨 Drucken'),h('button',{onclick:weiterschicken},'📤 Weiterschicken')),
   z.admin?adminBereich():null))}

/* ---------- Admin: Produkte, Ideen, Geld, Sicherung ---------- */
function adminBereich(){const tabs=[['produkt','✏ Produkte'],['ideen','💡 Ideen'],['geld','💶 Geld'],['backup','💾 Backup']];
 const wechsel=t=>()=>tu(async()=>{S.tool=t;if(t==='ideen'||t==='geld')await laden();render()});
 return h('div',{},h('div',{class:'tabs'},tabs.map(([t,n])=>h('button',{class:S.tool===t?'an':'',onclick:wechsel(t)},n))),
  {produkt:formProdukt,ideen:ideenTab,geld:geldTab,backup:backupTab}[S.tool]())}
function formProdukt(){const e=S.edit||{},p=e.id?S.z.produkte.find(x=>x.id===e.id):null;
 const n=h('input',{placeholder:'Name',maxlength:60,value:e.name!=null?e.name:(p?p.name:'')}),pr=h('input',{placeholder:'Preis, z. B. 2,50 €',maxlength:20,value:e.preis!=null?e.preis:(p?p.preis:'')});
 const speichern=()=>tu(async()=>{const d={name:n.value,preis:pr.value};let j;
  if(e.ideeId)j=await api('/api/admin/idee',Object.assign({aktion:'karte',id:e.ideeId},d));
  else if(e.id)j=await api('/api/admin/produkt',Object.assign({aktion:'aendern',id:e.id},d));
  else j=await api('/api/admin/produkt',Object.assign({aktion:'neu'},d));
  S.z=j.z;S.edit=null;toast('Gespeichert.');render()});
 return h('div',{class:'box2'},h('h4',{},e.ideeId?'Idee als Karte':(e.id?'Produkt ändern':'Neues Produkt')),n,pr,
  h('div',{class:'zeile'},h('button',{class:'primaer',onclick:speichern},e.id?'Speichern':(e.ideeId?'Als Karte hinzufügen':'Hinzufügen')),(e.id||e.ideeId)?h('button',{onclick:()=>{S.edit=null;render()}},'Abbrechen'):null))}
function ideenTab(){const ideen=S.z.ideen||[];
 return h('div',{class:'box2'},h('h4',{},'💡 Ideen aller Konten'),
  h('div',{class:'zeile'},h('button',{onclick:()=>tu(async()=>{await laden();render()})},'↻ Aktualisieren')),
  ideen.length?ideen.map(i=>h('div',{class:'gz'},h('div',{class:'gtext'},i.text,h('small',{},'von '+i.von+' · '+datumDe(i.datum))),
   h('button',{class:'klein',onclick:()=>{S.edit={ideeId:i.id,name:i.text.replace(/\s+/g,' ').slice(0,60),preis:''};S.tool='produkt';render()}},'🃏 Karte'),
   h('button',{class:'klein rot',onclick:()=>{if(confirm('Diese Idee für alle Admins löschen?'))tu(async()=>{S.z=(await api('/api/admin/idee',{aktion:'loeschen',id:i.id})).z;render()})}},'✕'))):h('p',{class:'leer'},'Noch keine Ideen.'))}
function geldTab(){const z=S.z;
 const konto=h('select',{},z.konten.map(k=>h('option',{value:k},k))),produkt=h('select',{},h('option',{value:''},'Produkt wählen …'),z.produkte.map(p=>h('option',{value:p.id},p.name+' · '+p.preis)));
 konto.value=z.name;const betrag=h('input',{placeholder:'z. B. 2,50',inputmode:'decimal',maxlength:12}),notiz=h('input',{placeholder:'z. B. Cola',maxlength:60}),info=h('p',{class:'ok'});
 produkt.addEventListener('change',()=>{const p=z.produkte.find(x=>x.id===produkt.value);if(!p)return;notiz.value=p.name;const c=parseEuro(p.preis);betrag.value=c?euro(c).replace(' €',''):''});
 const buchen=art=>()=>tu(async()=>{info.textContent='';if(!confirm((art==='ab'?'Abbuchen':'Gutschreiben')+': '+betrag.value+' € · '+konto.value+'?'))return;
  const j=await api('/api/admin/buchen',{konto:konto.value,betrag:betrag.value,notiz:notiz.value,art});S.z=j.z;
  info.textContent='✓ '+euro(j.cent)+(art==='ab'?' von ':' an ')+j.konto+(art==='ab'?' abgebucht':' gutgeschrieben')+'. Neues Guthaben: '+euro(j.neu);info.className=j.neu<0?'fehler':'ok';betrag.value='';notiz.value='';produkt.value=''},info);
 return h('div',{class:'box2'},h('h4',{},'💶 Geld buchen (Admin)'),h('label',{},'Konto'),konto,h('label',{},'Produkt (füllt Betrag und Notiz aus)'),produkt,h('label',{},'Betrag in €'),betrag,h('label',{},'Notiz'),notiz,
  h('div',{class:'zeile'},h('button',{class:'primaer',onclick:buchen('ab')},'− Abbuchen'),h('button',{class:'gruen',onclick:buchen('gut')},'+ Gutschreiben')),info)}
function backupTab(){const msg=h('p',{class:'ok'}),datei=h('input',{type:'file',accept:'.json,application/json'});
 datei.addEventListener('change',()=>tu(async()=>{const f=datei.files[0];if(!f)return;if(!confirm('Backup einspielen? Alle jetzigen Daten werden ersetzt!'))return;
  const daten=JSON.parse(await f.text());const j=await api('/api/admin/restore',{daten});S.z=j.z;msg.textContent='✓ Backup eingespielt.';render()},msg));
 return h('div',{class:'box2'},h('h4',{},'💾 Backup'),h('p',{class:'klein-text'},'Lade regelmäßig ein Backup herunter. So gehen Konten und Guthaben nicht verloren, falls der Server die Daten verliert.'),
  h('button',{class:'primaer',onclick:()=>tu(async()=>{const j=await api('/api/admin/backup');const a=h('a',{href:URL.createObjectURL(new Blob([JSON.stringify(j.daten,null,1)],{type:'application/json'})),download:'tixi-backup-'+j.datum+'.json'});document.body.append(a);a.click();a.remove()})},'⬇ Backup herunterladen'),
  h('div',{class:'trenner'}),h('label',{},'Backup einspielen:'),datei,msg)}

/* ---------- Guthaben ---------- */
function guthabenFenster(){const z=S.z,m=modal('💶 '+z.name+': '+euro(z.cent));m.querySelector('h3').style.color=z.cent<0?'var(--rot)':'var(--gruen)';
 const andere=z.konten.filter(k=>k!==z.name),msg=h('p',{class:'fehler'});
 m.inhalt.append(h('p',{class:'klein-text'},'Jeden Tag gibt es 1 € Tagesgeld.'));
 if(!andere.length)m.inhalt.append(h('p',{class:'leer'},'Es gibt noch keine anderen Konten.'));
 else{const an=h('select',{},andere.map(k=>h('option',{value:k},k))),betrag=h('input',{placeholder:'z. B. 2,50',inputmode:'decimal',maxlength:12}),notiz=h('input',{placeholder:'Nachricht (nicht nötig)',maxlength:60});
  m.inhalt.append(h('div',{class:'box2'},h('h4',{},'💸 Geld senden'),h('label',{},'An'),an,h('label',{},'Betrag in €'),betrag,notiz,
   h('button',{class:'primaer',onclick:()=>tu(async()=>{msg.textContent='';if(!confirm(betrag.value+' € an '+an.value+' senden?'))return;
    const j=await api('/api/senden',{an:an.value,betrag:betrag.value,notiz:notiz.value});S.z=j.z;m.zu();render();toast('✓ '+euro(j.cent)+' an '+j.an+' gesendet.');guthabenFenster()},msg)},'💸 Senden'),msg))}
 m.inhalt.append(h('h4',{},'Buchungen'),h('div',{class:'buchungen'},z.buchungen.length?z.buchungen.map(b=>h('div',{class:b.cent<0?'minus':'plus'},datumDe(b.datum)+'  '+(b.cent>=0?'+':'')+euro(b.cent)+'  '+b.text)):'Noch keine Buchungen.'))}

/* ---------- Adventskalender ---------- */
function seiteAdvent(){const z=S.z;
 const gitter=h('div',{class:'gitter'},z.tueren.map(t=>{const moeglich=t.tag<=z.advent_tag;
  const kl=z.admin?(t.offen?'offen':'admin'):(t.offen?'offen':(moeglich?'':'zu'));
  return h('button',{class:kl,disabled:!z.admin&&!t.offen&&!moeglich,onclick:()=>z.admin?tuerFenster(t):oeffne(t)},t.tag,(t.offen||z.admin)?h('br'):null,(t.offen||z.admin)?t.icon:null)}));
 return h('div',{},h('button',{class:'ecke l',onclick:schloss},z.admin?'🔓':'🔒'),h('button',{class:'ecke r',onclick:()=>gehe('home')},'✕'),
  h('div',{class:'panel'},h('h2',{style:'color:var(--rot)'},'🎁 Adventskalender'),h('p',{class:'klein-text',style:'text-align:center;margin:0'},z.admin?'🔓 Bearbeiten: Tippe auf eine Tür':'Tippe auf eine Tür, um sie zu öffnen.'),gitter,
   h('div',{class:'zeile mitteln'},h('button',{class:'rot',onclick:alleOeffnen},'🚪 Alle Türen öffnen'),h('button',{onclick:gutscheineFenster},'🎟 Meine Gutscheine'))))}
function oeffne(t){if(t.offen)return toast('Diese Tür ist schon offen:\n'+t.name);
 tu(async()=>{const j=await api('/api/advent/oeffne',{tag:t.tag});S.z=j.z;const e=j.ergebnis;render();
  const m=modal('Tür '+e.tag);m.inhalt.append(h('p',{style:'white-space:pre-line'},'🎉 '+e.text));
  if(e.typ==='idee')m.inhalt.append(h('div',{class:'zeile'},h('button',{class:'primaer',onclick:()=>{m.zu();ideeFenster(e.gutschein_id)}},'Jetzt Idee aufschreiben'),h('button',{onclick:m.zu},'Später')));
  else if(e.typ!=='schrift')m.inhalt.append(h('p',{class:'klein-text'},'Der Gutschein liegt jetzt in „Meine Gutscheine“. Beim Einlösen wird er gedruckt.'),h('button',{onclick:m.zu},'OK'));
  else m.inhalt.append(h('button',{onclick:m.zu},'OK'))})}
function alleOeffnen(){tu(async()=>{const j=await api('/api/advent/alle');S.z=j.z;render();const m=modal('🎉 '+j.anzahl+' Türen geöffnet!');
 const zeilen=Object.entries(j.zaehler).map(([n,c])=>h('div',{},c+'× '+n));m.inhalt.append(h('div',{},zeilen,j.upgrade?h('div',{},'✨ Upgrade: schönere Schrift'):null,j.ideen?h('p',{class:'klein-text'},'Ideen-Gutscheine löst du in „Meine Gutscheine“ ein.'):null,h('button',{onclick:m.zu},'OK')))})}
function ideeFenster(gid){const m=modal('💡 Schreibe deine Idee für Tixi auf:'),t=h('textarea',{rows:5,maxlength:500,style:'width:100%;font:inherit;padding:10px;border:1px solid var(--linie);border-radius:10px'}),msg=h('p',{class:'fehler'});
 m.inhalt.append(t,h('div',{class:'zeile'},h('button',{class:'primaer',onclick:()=>tu(async()=>{S.z=(await api('/api/idee',{text:t.value,gutschein_id:gid})).z;m.zu();render();toast('Deine Idee ist gespeichert. Admins können sie sehen.')},msg)},'Speichern'),h('button',{onclick:m.zu},'Abbrechen')),msg);t.focus()}
function karteNode(g){return h('div',{class:'karte'},h('div',{class:'marke'},'Tixi'),h('div',{class:'kname'},g.icon+' '+g.titel),g.info?h('div',{class:'kinfo'},g.info):null,h('div',{class:'klein'},'Gutschein-Nr. '+g.nr+' · Tür '+g.tag+' · '+datumDe(S.z.heute)),h('div',{class:'klein'},VON))}
function gutscheineFenster(){const m=modal('🎟 Meine Gutscheine'),haken={};
 const druckbar=()=>S.z.gutscheine.filter(g=>g.status==='offen'&&g.typ!=='idee');
 async function einloesen(liste){const infos={};for(const g of liste)if(g.typ==='pack_wahl'){const w=prompt('Welches Pack möchtest du? (Tür '+g.tag+')');if(w&&w.trim())infos[g.id]=w.trim()}
  const j=await api('/api/gutschein/einloesen',{ids:liste.map(g=>g.id),infos});S.z=j.z;zeichne();if(j.gedruckt.length)drucken(h('div',{class:'blatt'},j.gedruckt.map(karteNode)));
  if(j.uebersprungen)toast(j.uebersprungen+' Gutschein(e) ohne Pack-Wahl übersprungen.',true)}
 const einzeln=g=>{if(g.typ==='idee'){m.zu();return ideeFenster(g.id)}if(g.typ!=='pack_wahl'&&!confirm('Gutschein jetzt einlösen und drucken? Danach ist er verbraucht.'))return;tu(()=>einloesen([g]))};
 const mehrere=()=>{const l=druckbar().filter(g=>haken[g.id]);if(!l.length)return toast('Bitte zuerst Gutscheine mit einem Haken auswählen.');if(!confirm(l.length+' Gutscheine einlösen und drucken? Danach sind sie verbraucht.'))return;tu(()=>einloesen(l))};
 function zeichne(){const b=m.inhalt;b.replaceChildren();
  if(druckbar().length)b.append(h('div',{class:'zeile'},h('button',{onclick:()=>{const alle=druckbar().every(g=>haken[g.id]);druckbar().forEach(g=>{haken[g.id]=!alle});zeichne()}},'☑ Alle wählen'),h('button',{class:'primaer',onclick:mehrere},'🖨 Ausgewählte drucken')));
  if(!S.z.gutscheine.length)b.append(h('p',{class:'leer'},'Noch keine Gutscheine. Öffne Türen im Adventskalender!'));
  for(const g of S.z.gutscheine){const offen=g.status==='offen';
   b.append(h('div',{class:'gz'+(offen?'':' alt')},offen&&g.typ!=='idee'?h('input',{type:'checkbox',checked:!!haken[g.id],onchange:e=>{haken[g.id]=e.target.checked}}):null,
    h('div',{class:'gtext'},g.icon+' '+g.titel,h('small',{},'Tür '+g.tag+(!offen&&g.info?' · '+g.info:''))),
    offen?h('button',{class:'primaer',onclick:()=>einzeln(g)},'Einlösen'):h('span',{class:'ok'},'✓ eingelöst')))}}
 zeichne()}
function tuerFenster(t){const z=S.z,m=modal('Tür '+t.tag+' bearbeiten'),eigen=t.typ==='eigen';
 const name=h('input',{placeholder:'Name des Gutscheins',maxlength:60,value:eigen?t.name:''}),msg=h('p',{class:'fehler'});let wahl=t.typ;
 const radios=z.typen.map(([typ,n,i])=>h('label',{style:'display:block;margin:4px 0'},h('input',{type:'radio',name:'inh',style:'width:auto;margin:0 8px 0 0',checked:wahl===typ,onchange:()=>{wahl=typ}}),i+' '+n));
 radios.push(h('label',{style:'display:block;margin:4px 0'},h('input',{type:'radio',name:'inh',style:'width:auto;margin:0 8px 0 0',checked:eigen,onchange:()=>{wahl='eigen'}}),'🎟 Eigener Gutschein:'));
 const mit=h('select',{},z.tueren.filter(x=>x.tag!==t.tag).map(x=>h('option',{value:x.tag},'Tür '+x.tag+' ('+x.icon+')')));
 m.inhalt.append(h('p',{class:'klein-text'},'Gilt für alle Konten.'),...radios,name,
  h('div',{class:'zeile'},h('button',{class:'primaer',onclick:()=>tu(async()=>{S.z=(await api('/api/admin/tuer',{aktion:'setzen',tag:t.tag,typ:wahl,name:name.value})).z;m.zu();render()},msg)},'Speichern'),h('button',{onclick:m.zu},'Abbrechen')),
  h('div',{class:'trenner'}),h('label',{},'Mit anderer Tür tauschen:'),mit,h('button',{onclick:()=>tu(async()=>{S.z=(await api('/api/admin/tuer',{aktion:'tauschen',tag:t.tag,mit:+mit.value})).z;m.zu();render()},msg)},'⇄ Tauschen'),msg)}

/* ---------- Anzeige ---------- */
function render(){const z=S.z;document.body.classList.toggle('schoen',!!(z&&z.schrift));
 const sa=z?z.saison:saisonLokal(),sz=$('#szene');if(sz.dataset.s!==sa){sz.replaceChildren(frag(szene(sa)));sz.dataset.s=sa}
 const app=$('#app');app.replaceChildren(!z?seiteLogin():({home:seiteHome,preise:seitePreise,advent:seiteAdvent}[S.seite]||seiteHome)());window.scrollTo(0,0)}
if(S.token){render();tu(async()=>{try{await laden()}catch(e){S.token='';S.z=null;throw e}render()})}else render();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()

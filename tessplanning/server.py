#!/usr/bin/env python3
"""Tessplanning : le planning de travail Flexiplanning de Thomas, relevé chaque jour.

- Se connecte à Flexiplanning avec l'e-mail et le mot de passe des options de l'appli.
- Relève les créneaux de la semaine passée et des semaines à venir.
- Compare avec le relevé précédent et garde l'historique de chaque changement.
- Page réservée au compte Home Assistant du propriétaire (owner_user_id) : rien n'est publié
  dans des capteurs HA, pour que les autres comptes ne puissent pas le lire.
Python standard uniquement.
"""
import datetime as dt
import html as htmlmod
import http.cookiejar
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = "/data" if os.path.isdir("/data") else os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)
DB_PATH = os.path.join(DATA, "planning.json")
LOCK = threading.RLock()
RUN_LOCK = threading.Lock()
SITE = "https://flexiplanningext.g-d-t.fr"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
HA_URL = "http://supervisor/core" if os.environ.get("SUPERVISOR_TOKEN") else os.environ.get("HA_URL", "")
HA_TOKEN = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HA_TOKEN", "")
JOURS = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]


def _options():
    try:
        with open("/data/options.json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {k: os.environ.get(k.upper(), "") for k in ("email", "password", "owner_user_id", "notify_service", "adp_username", "adp_password")}


OPT = _options()
EMAIL = (OPT.get("email") or "").strip()
PASSWORD = OPT.get("password") or ""
OWNER = (OPT.get("owner_user_id") or "").strip()
NOTIFY = (OPT.get("notify_service") or "").strip().removeprefix("notify.")
CHECK_TIME = (OPT.get("check_time") or "19:00").strip()
WEEKS = int(OPT.get("weeks_ahead") or 4)
ADP_USER = (OPT.get("adp_username") or "").strip()
ADP_PASSWORD = OPT.get("adp_password") or ""
TESSWORK_KEY = (OPT.get("cle_tesswork") or "").strip()   # lecture seule du planning par l'appli Travail (Tessmail Pro)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def now():
    return dt.datetime.now()


# ---------------------------------------------------------------- stockage
def load():
    try:
        with open(DB_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d.setdefault("days", {})        # "2026-12-08": ["09:30-11:00 Formation", ...]
    d.setdefault("history", [])     # changements détectés
    d.setdefault("last_check", "")
    d.setdefault("last_ok", "")
    d.setdefault("last_error", "")
    d.setdefault("endpoint", None)  # comment le site donne ses créneaux, trouvé au premier relevé
    d.setdefault("colors", {})
    d.setdefault("adp", {})         # partie Temps d'ADP : compteurs, congés, horaires attendus      # couleur de chaque activité, comme sur le site
    return d


def save(d):
    tmp = DB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DB_PATH)


# ---------------------------------------------------------------- site Flexiplanning
class Site:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def req(self, path, data=None, method=None, headers=None, json_body=None):
        url = path if path.startswith("http") else SITE + path
        h = {"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"}
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode()
            h["Content-Type"] = "application/json; charset=utf-8"
        elif data is not None:
            body = urllib.parse.urlencode(data).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        h.update(headers or {})
        r = urllib.request.Request(url, data=body, headers=h, method=method or ("POST" if body is not None else "GET"))
        with self.op.open(r, timeout=40) as resp:
            return resp.geturl(), resp.read().decode("utf-8", "replace")

    def login(self):
        if not EMAIL or not PASSWORD:
            raise RuntimeError("E-mail ou mot de passe manquant dans les réglages de l'appli")
        _, page = self.req("/Account/Login")
        forms = re.findall(r"<form\b([^>]*)>(.*?)</form>", page, re.S | re.I)
        form = next((f for f in forms if re.search(r"type=[\"']?password", f[1], re.I)), None)
        if not form:
            raise RuntimeError("Formulaire de connexion introuvable")
        m = re.search(r"action=[\"']([^\"']*)", form[0], re.I)
        action = htmlmod.unescape(m.group(1)) if m and m.group(1) else "/Account/Login"
        fields = {}
        for tag in re.findall(r"<input\b[^>]*>", form[1], re.I):
            name = re.search(r"name=[\"']([^\"']+)", tag, re.I)
            if not name:
                continue
            typ = (re.search(r"type=[\"']?([a-z]+)", tag, re.I) or [None, "text"])[1].lower()
            val = re.search(r"value=[\"']([^\"']*)", tag, re.I)
            n = name.group(1)
            if typ == "password":
                fields[n] = PASSWORD
            elif typ in ("email", "text") and n not in fields:
                fields[n] = EMAIL
            elif typ == "checkbox":
                fields[n] = "true"  # « se souvenir de moi »
            elif val:
                fields[n] = htmlmod.unescape(val.group(1))
        url, page = self.req(action, data=fields)
        if "/Account/Login" in url and re.search(r"type=[\"']?password", page, re.I):
            raise RuntimeError("Connexion refusée par Flexiplanning (vérifie l'e-mail et le mot de passe)")
        return page

    # ---- trouver d'où le calendrier tire ses créneaux
    def candidates(self, home):
        scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", home, re.S | re.I)
        for src in re.findall(r"<script\b[^>]*src=[\"']([^\"']+)", home, re.I):
            u = htmlmod.unescape(src)
            if u.startswith("http") and not u.startswith(SITE):
                continue
            if re.search(r"jquery|bootstrap|moment|fullcalendar|modernizr|popper|select2|datatables|\.min\.js", u, re.I):
                continue
            try:
                scripts.append(self.req(u)[1])
            except Exception as e:
                log("script", u, ":", e)
        code = "\n".join(scripts)
        found = []
        for m in re.finditer(r"[\"'](/[A-Za-z][\w\-]*/[\w\-]+(?:/[\w\-]+)?)[\"']", code):
            p = m.group(1)
            if p in found or re.search(r"\.(js|css|png|jpg|svg|ico)$|/Account/|Logoff|Logout", p, re.I):
                continue
            found.append(p)
            ctx = code[max(0, m.start() - 160): m.end() + 160].replace("\n", " ")
            log("piste :", p, "|", re.sub(r"\s+", " ", ctx)[:330])
        score = lambda p: -sum(k in p.lower() for k in ("event", "planning", "calend", "agenda", "creneau", "get", "load", "affect"))
        known = ["/Home/GetMyEvents"]  # vu dans le navigateur : le calendrier charge ses créneaux ici (POST)
        return known + [p for p in sorted(found, key=score) if p not in known]

    def try_endpoint(self, path, start, end):
        s, e = start.isoformat(), end.isoformat()
        variants = [
            ("form", {"start": s, "end": e}),
            ("form", {"start": s + "T00:00:00", "end": e + "T00:00:00"}),
            ("form", {"start": s + "T00:00:00" + TZ(), "end": e + "T00:00:00" + TZ()}),
            ("form", {"startDate": s, "endDate": e}),
            ("form", {"dateDebut": s, "dateFin": e}),
            ("json", {"start": s, "end": e}),
            ("get", {"start": s, "end": e}),
        ]
        for kind, params in variants:
            try:
                if kind == "get":
                    _, txt = self.req(path + "?" + urllib.parse.urlencode(params), headers={"X-Requested-With": "XMLHttpRequest"})
                elif kind == "json":
                    _, txt = self.req(path, json_body=params, headers={"X-Requested-With": "XMLHttpRequest"})
                else:
                    _, txt = self.req(path, data=params, headers={"X-Requested-With": "XMLHttpRequest"})
            except urllib.error.HTTPError as e:
                if e.code in (404, 405):
                    return None
                continue
            except Exception:
                continue
            evs = parse_events(txt)
            if evs is not None:
                v0 = params[list(params)[0]]
                return {"path": path, "kind": kind, "keys": list(params.keys()),
                        "suffix": "T00:00:00" in v0, "tz": v0.endswith(TZ()) and "T" in v0}
        return None

    def fetch(self, ep, start, end):
        s, e = start.isoformat(), end.isoformat()
        if ep.get("suffix"):
            s, e = s + "T00:00:00", e + "T00:00:00"
        if ep.get("tz"):
            s, e = s + TZ(), e + TZ()
        params = dict(zip(ep["keys"], (s, e)))
        hx = {"X-Requested-With": "XMLHttpRequest"}
        if ep["kind"] == "get":
            _, txt = self.req(ep["path"] + "?" + urllib.parse.urlencode(params), headers=hx)
        elif ep["kind"] == "json":
            _, txt = self.req(ep["path"], json_body=params, headers=hx)
        else:
            _, txt = self.req(ep["path"], data=params, headers=hx)
        evs = parse_events(txt)
        if evs is None:
            raise RuntimeError("Réponse inattendue du site (format changé ?)")
        return evs


def TZ():
    off = dt.datetime.now().astimezone().utcoffset() or dt.timedelta()
    m = int(off.total_seconds() // 60)
    return f"{'+' if m >= 0 else '-'}{abs(m) // 60:02d}:{abs(m) % 60:02d}"


def parse_events(txt):
    """Renvoie une liste de créneaux {date, start, end, label}, ou None si ce n'est pas un planning."""
    try:
        data = json.loads(txt)
    except ValueError:
        return None
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), data.get("d") if isinstance(data.get("d"), list) else None)
    if not isinstance(data, list):
        return None
    out = []
    for x in data:
        if not isinstance(x, dict):
            return None
        st = x.get("start") or x.get("Start") or x.get("dateDebut") or x.get("DateDebut")
        en = x.get("end") or x.get("End") or x.get("dateFin") or x.get("DateFin")
        if not st:
            return None
        a, b = to_dt(st), to_dt(en) if en else None
        if not a:
            return None
        label = x.get("title") or x.get("Title") or x.get("libelle") or x.get("Libelle") or x.get("description") or ""
        label = re.sub(r"<[^>]+>", " ", htmlmod.unescape(str(label)))
        label = re.sub(r"^\s*\d{1,2}[:h]\d{2}\s*-\s*\d{1,2}[:h]\d{2}\s*-?\s*", "", label)
        color = ""
        for k in ("backgroundColor", "BackgroundColor", "color", "Color", "couleur", "Couleur", "borderColor"):
            if isinstance(x.get(k), str) and x.get(k).strip():
                color = x[k].strip()
                break
        out.append({"date": a.date().isoformat(), "start": a.strftime("%H:%M"),
                    "end": b.strftime("%H:%M") if b else "", "label": re.sub(r"\s+", " ", label).strip(),
                    "color": color})
    return out


def to_dt(v):
    v = str(v)
    m = re.match(r"/Date\((\d+)", v)
    if m:
        return dt.datetime.fromtimestamp(int(m.group(1)) / 1000)
    try:
        d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
    except ValueError:
        return None


# ---------------------------------------------------------------- relevé et comparaison
def day_label(iso):
    d = dt.date.fromisoformat(iso)
    return f"{JOURS[d.weekday()]} {d.strftime('%d/%m')}"


def summary(slots):
    if not slots:
        return "repos"
    times = [s.split(" ", 1)[0] for s in slots]
    return f"{times[0].split('-')[0]}–{times[-1].split('-')[1]}"


def worked_minutes(slots):
    """Minutes travaillées : créneaux réunis (ceux qui se chevauchent ne comptent qu'une fois), pauses déduites."""
    work, pauses = [], []
    for s in slots:
        t, _, lab = s.partition(" ")
        try:
            a, b = t.split("-")
            iv = (int(a[:2]) * 60 + int(a[3:]), int(b[:2]) * 60 + int(b[3:]))
        except ValueError:
            continue
        (pauses if "pause" in lab.lower() else work).append(iv)
    minutes = set()
    for a, b in work:
        minutes.update(range(a, b))
    for a, b in pauses:
        minutes.difference_update(range(a, b))
    return len(minutes)


def run_check(reason="programmé", start=None, end=None):
    if not RUN_LOCK.acquire(timeout=90):
        return {"ok": False, "error": "Relevé déjà en cours"}
    try:
        return _run_check(reason, start, end)
    finally:
        RUN_LOCK.release()


def _run_check(reason, start=None, end=None):
    with LOCK:
        d = load()
    today = dt.date.today()
    if start is None:
        start = today - dt.timedelta(days=today.weekday() + 7)      # lundi de la semaine dernière
        end = today - dt.timedelta(days=today.weekday()) + dt.timedelta(weeks=WEEKS + 1)
    log(f"Relevé ({reason}) du {start} au {end}")
    try:
        site = Site()
        home = site.login()
        ep = d.get("endpoint")
        if ep:
            try:
                events = site.fetch(ep, start, end)
            except Exception as e:
                log("Accès habituel en échec, nouvelle recherche :", e)
                ep = None
        if not ep:
            for path in site.candidates(home)[:40]:
                ep = site.try_endpoint(path, start, end)
                if ep:
                    log("Planning trouvé via", ep)
                    break
            if not ep:
                raise RuntimeError("Je n'ai pas trouvé où le site range le planning (voir le journal de l'appli)")
            events = site.fetch(ep, start, end)
    except Exception as e:
        log("Erreur :", e)
        with LOCK:
            d = load()
            d["last_check"], d["last_error"] = now().isoformat(timespec="minutes"), str(e)
            save(d)
        return {"ok": False, "error": str(e)}

    new = {}
    for ev in events:
        new.setdefault(ev["date"], []).append(f"{ev['start']}-{ev['end']} {ev['label']}".strip())
    for k in new:
        new[k] = sorted(set(new[k]))
    changes = []
    with LOCK:
        d = load()
        d["endpoint"] = ep
        for ev in events:
            if ev.get("color") and ev["label"]:
                d["colors"][ev["label"]] = ev["color"]
        cur = start
        while cur < end:
            k = cur.isoformat()
            before, after = d["days"].get(k, []), new.get(k, [])
            # un jour déjà relevé (même « repos ») qui change = un changement de planning
            if k in d["days"] and before != after and cur >= today:
                changes.append({"seen": now().isoformat(timespec="minutes"), "day": k,
                                "before": before, "after": after,
                                "before_sum": summary(before), "after_sum": summary(after)})
            d["days"][k] = after
            cur += dt.timedelta(days=1)
        d["history"] = (changes + d["history"])[:500]
        if reason != "à la demande":
            d["last_check"] = d["last_ok"] = now().isoformat(timespec="minutes")
            d["last_error"] = ""
        save(d)
    log(f"Relevé terminé : {len(events)} créneaux, {len(changes)} changement(s)")
    if changes:
        notify(changes)
    if reason not in ("à la demande", "après paie"):
        run_adp()
        with LOCK:
            last = load().get("paie", {}).get("last_ok", "")
        t0 = dt.date.today()
        # tous les 3 jours, et chaque jour à partir du 25 (bulletin du mois payé vers le 26, contrôle le 28)
        if last[:10] < (t0 - dt.timedelta(days=2)).isoformat() or (t0.day >= 25 and last[:10] < t0.isoformat()):
            run_paie(2, False)                            # bulletins à jour (tous les 3 jours)
    return {"ok": True, "changes": len(changes), "slots": len(events)}


# ---------------------------------------------------------------- planning équipe (consultation, en direct, rien n'est gardé)
TEAM_CACHE = {}


def _json(txt):
    try:
        return json.loads(txt)
    except ValueError:
        return None


def _list(data):
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    return data if isinstance(data, list) else None


def team_day(day):
    """Planning de l'équipe pour un jour : collaborateurs + créneaux, lus en direct sur la page Consultation."""
    k = day.isoformat()
    hit = TEAM_CACHE.get(k)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    site = Site()
    site.login()
    _, page = site.req("/Home/Consultation")
    # magasin sélectionné (liste déroulante idMag)
    mags = re.findall(r"<option[^>]*value=[\"']([^\"']+)[\"'][^>]*>([^<]*)</option>", page, re.I)
    sel = re.search(r"<option[^>]*value=[\"']([^\"']+)[\"'][^>]*selected", page, re.I)
    hidden = re.search(r"id=[\"']idMag[\"'][^>]*value=[\"']([^\"']*)", page, re.I) or \
        re.search(r"value=[\"']([^\"']*)[\"'][^>]*id=[\"']idMag[\"']", page, re.I)
    mag = (sel.group(1) if sel else "") or (hidden.group(1) if hidden else "") or (mags[0][0] if mags else "")
    with LOCK:
        known = load().get("team_ep")
    s, e = day.isoformat(), (day + dt.timedelta(days=1)).isoformat()
    tries = [known] if known else []
    for keys in (("start", "end", "idMag"), ("start", "end", "mag"), ("start", "end", "id"), ("dateDebut", "dateFin", "idMag")):
        for fmt in ("d", "dt", "tz"):
            tries.append({"keys": keys, "fmt": fmt})
    hx = {"X-Requested-With": "XMLHttpRequest"}

    def vals(fmt):
        if fmt == "dt":
            return s + "T00:00:00", e + "T00:00:00"
        if fmt == "tz":
            return s + "T00:00:00" + TZ(), e + "T00:00:00" + TZ()
        return s, e

    for t in tries:
        a, b = vals(t["fmt"])
        params = {t["keys"][0]: a, t["keys"][1]: b, t["keys"][2]: mag}
        try:
            _, ev_txt = site.req("/Home/GetEventsMag", data=params, headers=hx)
            _, rs_txt = site.req("/Home/GetRessources", data=params, headers=hx)
        except Exception:
            continue
        evs, rss = _list(_json(ev_txt)), _list(_json(rs_txt))
        if evs is None or rss is None or not rss:
            continue
        resources = []
        for r in rss:
            if isinstance(r, dict):
                rid = r.get("id") or r.get("Id") or r.get("resourceId")
                title = r.get("title") or r.get("Title") or r.get("nom") or r.get("Nom") or str(rid)
                resources.append({"id": str(rid), "title": re.sub(r"\s+", " ", htmlmod.unescape(str(title))).strip(),
                                  "group": str(r.get("groupId") or r.get("parentId") or "")})
        events = []
        for x in evs:
            if not isinstance(x, dict):
                continue
            st, en = to_dt(x.get("start") or x.get("Start") or ""), to_dt(x.get("end") or x.get("End") or "")
            if not st:
                continue
            rid = x.get("resourceId") or x.get("ResourceId") or (x.get("resourceIds") or [None])[0]
            lab = re.sub(r"<[^>]+>", " ", htmlmod.unescape(str(x.get("title") or x.get("Title") or "")))
            col = next((x[c] for c in ("backgroundColor", "color", "Color", "borderColor") if isinstance(x.get(c), str) and x[c]), "")
            events.append({"resourceId": str(rid), "start": st.strftime("%H:%M"), "end": en.strftime("%H:%M") if en else "",
                           "label": re.sub(r"\s+", " ", lab).strip(), "color": col})
        out = {"ok": True, "day": k, "mag": next((n.strip() for v, n in mags if v == mag), ""), "resources": resources, "events": events}
        if t != known:
            log("Planning équipe trouvé via", t)
            with LOCK:
                d = load()
                d["team_ep"] = t
                save(d)
        TEAM_CACHE.clear() if len(TEAM_CACHE) > 30 else None
        TEAM_CACHE[k] = (time.time(), out)
        return out
    for name in ("GetEventsMag", "GetRessources"):
        i = page.find(name)
        log("équipe, piste", name, ":", re.sub(r"\s+", " ", page[max(0, i - 250): i + 250]) if i >= 0 else "absent de la page")
    raise RuntimeError("Planning équipe illisible pour l'instant (voir le journal de l'appli)")


# ---------------------------------------------------------------- ADP (partie Temps uniquement)
ADP_LOCK = threading.Lock()


def run_adp():
    if not ADP_USER or not ADP_PASSWORD:
        return {"ok": False, "error": "ADP non configuré"}
    if not ADP_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "Relevé ADP déjà en cours"}
    try:
        import adp
        try:
            raw = adp.fetch(ADP_USER, ADP_PASSWORD, WEEKS)
        except Exception as e:
            log("ADP :", e)
            with LOCK:
                d = load()
                d["adp"]["error"], d["adp"]["last_check"] = str(e), now().isoformat(timespec="minutes")
                save(d)
            return {"ok": False, "error": str(e)}
        adp.dump(raw)
        adp.dump_pay(raw)
        bal, req, exp = adp.parse_balances(raw["balances"]), adp.parse_requests(raw["requests"]), adp.parse_timecards(raw["timecards"])
        msgs = []
        with LOCK:
            d = load()
            old = {r["id"]: r for r in d["adp"].get("requests", [])}
            had = bool(d["adp"].get("last_ok"))
            for r in req:
                o = old.get(r["id"])
                if had and (o is None or o["status"] != r["status"]) and r["end"] >= dt.date.today().isoformat():
                    per = day_label(r["start"]) + ("" if r["end"] == r["start"] else " → " + day_label(r["end"]))
                    msgs.append(f"{r['kind'] or 'Congé'} {per} : {r['status'] or 'nouveau'}")
            d["adp"] = {"balances": bal, "requests": req, "expected": exp, "error": "",
                        "last_ok": now().isoformat(timespec="minutes"), "last_check": now().isoformat(timespec="minutes")}
            save(d)
        log(f"ADP : {len(bal)} compteur(s), {len(req)} congé(s), {len(exp)} jour(s) de fiche de présence")
        if msgs:
            send_notification("🌴 Congés ADP", "\n".join(msgs[:8]))
        return {"ok": True, "balances": len(bal), "requests": len(req)}
    finally:
        ADP_LOCK.release()


def poser_conge(start, end=None, kind=None, dry_run=False):
    """Pose une demande de congé dans ADP (demandée par Claude via hassio.addon_stdin, ou par la page)."""
    end = end or start
    kind = (kind or "Congés Payés journée").strip()
    if not ADP_USER or not ADP_PASSWORD:
        return {"ok": False, "error": "ADP non configuré"}
    if not ADP_LOCK.acquire(timeout=600):
        return {"ok": False, "error": "ADP occupé, réessaie dans quelques minutes"}
    per = day_label(start) + ("" if end == start else " → " + day_label(end))
    try:
        import adp
        try:
            res = adp.submit_leave(ADP_USER, ADP_PASSWORD, start, end, kind, dry_run)
        except Exception as e:
            log(f"CONGÉ ÉCHEC {kind} {start}→{end} : {e}")
            send_notification("❌ Congé non posé", f"{kind} {per} : {e}")
            return {"ok": False, "error": str(e)}
        log(f"CONGÉ OK {kind} {start}→{end} : {res['status']} {res.get('message', '')}")
        if dry_run:
            return res
        send_notification("🌴 Congé posé dans ADP", f"{kind} {per} : {res['status']}")
    finally:
        ADP_LOCK.release()
    threading.Thread(target=run_adp, daemon=True).start()   # met à jour les congés posés dans l'appli
    return res


def run_paie(months=7, with_planning=True):
    """Bulletins + pointages des derniers mois, et planning Flexiplanning des mêmes mois."""
    if not ADP_USER or not ADP_PASSWORD:
        return {"ok": False, "error": "ADP non configuré"}
    if not ADP_LOCK.acquire(timeout=900):
        return {"ok": False, "error": "ADP occupé"}
    try:
        import adp
        try:
            res = adp.fetch_pay(ADP_USER, ADP_PASSWORD, months)
        except Exception as e:
            log("Paie :", e)
            with LOCK:
                d = load()
                d.setdefault("paie", {})["error"] = str(e)
                save(d)
            return {"ok": False, "error": str(e)}
        with LOCK:
            d = load()
            old = d.get("paie", {})
            hist = {b["date"]: b for b in old.get("bulletins", [])}
            for b in res["bulletins"]:
                hist[b["date"]] = b                      # garde aussi les anciens bulletins déjà relevés
            pts = dict(old.get("pointages", {}))
            pts.update(res["pointages"])
            d["paie"] = {"bulletins": sorted(hist.values(), key=lambda b: b["date"] or "", reverse=True)[:24],
                         "pointages": pts, "last_ok": now().isoformat(timespec="minutes"), "error": ""}
            save(d)
    finally:
        ADP_LOCK.release()
    # planning des mêmes mois (jours passés : aucun changement notifié)
    if not with_planning:
        return {"ok": True}
    # semaine par semaine, du lundi au lundi, comme le relevé habituel (le site ne renvoie pas bien les mois entiers)
    t = dt.date.today()
    start = (t.replace(day=1) - dt.timedelta(days=31 * months)).replace(day=1)
    mon = start - dt.timedelta(days=start.weekday())
    stop = t - dt.timedelta(days=t.weekday())
    while mon < stop:
        run_check("à la demande", mon, mon + dt.timedelta(days=7))
        mon += dt.timedelta(days=7)
    run_check("après paie")          # relevé habituel (semaine dernière → semaines à venir)
    return {"ok": True}


def stdin_loop():
    """Commandes reçues par le service hassio.addon_stdin, ex. {"action": "conge", "start": "2027-01-02"}."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            cmd = json.loads(line)
            if isinstance(cmd, str):
                cmd = json.loads(cmd)
            action = cmd.get("action")
            if action == "conge":
                start = dt.date.fromisoformat(str(cmd["start"])).isoformat()
                end = dt.date.fromisoformat(str(cmd.get("end") or start)).isoformat()
                log("Demande reçue : congé", start, "→", end, cmd.get("type") or "")
                poser_conge(start, end, cmd.get("type"), bool(cmd.get("test")))
            elif action == "adp":
                run_adp()
            elif action == "paie":
                run_paie(int(cmd.get("mois") or 7), cmd.get("planning", True) is not False)
            else:
                log("Commande inconnue :", line[:200])
        except Exception as e:
            log("Commande illisible :", line[:200], e)


def change_text(c):
    if c["before_sum"] != c["after_sum"]:
        return f"{c['before_sum']} → {c['after_sum']}"
    gone = [x for x in c["before"] if x not in c["after"]]
    new = [x for x in c["after"] if x not in c["before"]]
    return "horaires inchangés · " + ", ".join(gone) + " → " + ", ".join(new)


def notify(changes):
    lines = [f"{day_label(c['day'])} : {change_text(c)}" for c in changes[:8]]
    msg = "\n".join(lines) + (f"\n… et {len(changes) - 8} autre(s)" if len(changes) > 8 else "")
    send_notification("📅 Planning modifié", msg)


def send_notification(title, msg):
    if not NOTIFY or not HA_TOKEN:
        return
    try:
        req = urllib.request.Request(f"{HA_URL}/api/services/notify/{NOTIFY}", method="POST",
                                     data=json.dumps({"title": title, "message": msg}).encode(),
                                     headers={"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as e:
        log("Notification :", e)


def view():
    with LOCK:
        d = load()
    today = dt.date.today()
    monday = today - dt.timedelta(days=today.weekday())
    weeks = []
    mondays = {monday + dt.timedelta(weeks=w) for w in range(-1, WEEKS + 1)}
    for k in d["days"]:
        x = dt.date.fromisoformat(k)
        mondays.add(x - dt.timedelta(days=x.weekday()))
    for ws in sorted(mondays):
        days = []
        for i in range(7):
            k = (ws + dt.timedelta(days=i)).isoformat()
            slots = d["days"].get(k, [])
            days.append({"day": k, "label": day_label(k), "slots": slots, "sum": summary(slots),
                         "minutes": worked_minutes(slots), "today": k == today.isoformat(),
                         "known": k in d["days"]})
        weeks.append({"monday": ws.isoformat(), "days": days, "minutes": sum(x["minutes"] for x in days),
                      "known": any(x["day"] in d["days"] for x in days)})
    def one(day):
        k = day.isoformat()
        sl = d["days"].get(k)
        return {"day": k, "label": day_label(k), "known": sl is not None,
                "sum": summary(sl or []), "minutes": worked_minutes(sl or [])}
    jour, demain = one(today), one(today + dt.timedelta(days=1))
    return {"weeks": weeks, "today": jour, "tomorrow": demain, "colors": d["colors"], "history": [dict(h, label=day_label(h["day"]), text=change_text(h))   # le plus récent en haut
                        for h in sorted(d["history"], key=lambda h: (h.get("seen", ""), [-ord(c) for c in h["day"]]), reverse=True)[:100]],
            "last_check": d["last_check"], "last_ok": d["last_ok"], "last_error": d["last_error"],
            "check_time": CHECK_TIME, "configured": bool(EMAIL and PASSWORD),
            "page_version": int(os.path.getmtime(os.path.join(BASE, "web", "index.html"))),
            "adp": dict(d["adp"], configured=bool(ADP_USER and ADP_PASSWORD))}


def loop():
    time.sleep(15)
    with LOCK:
        done = load()["last_ok"][:10] == dt.date.today().isoformat()
    if not done:
        run_check("démarrage")
    while True:
        try:
            t = now()
            today = t.date().isoformat()
            with LOCK:
                last_sched = load().get("last_sched", "")
            # le relevé de l'heure prévue, une fois par jour, même si l'appli a redémarré dans la journée
            if t.strftime("%H:%M") >= CHECK_TIME and last_sched != today:
                with LOCK:
                    d = load()
                    d["last_sched"] = today
                    save(d)
                run_check("quotidien")
        except Exception as e:
            log("boucle :", e)
        time.sleep(30)


# ---------------------------------------------------------------- page web (réservée au propriétaire)
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _allowed(self):
        if self.client_address[0] not in ("172.30.32.2", "127.0.0.1"):
            return False
        allowed = {u.strip() for u in OWNER.split(",") if u.strip()}   # comptes HA autorisés (toi + kiosque cuisine)
        return not allowed or self.headers.get("X-Remote-User-Id", "") in allowed

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _deny(self):
        self._send(403, "<h2 style='font-family:sans-serif'>🔒 Planning privé</h2>".encode(), "text/html; charset=utf-8")

    def do_GET(self):
        if not self._allowed() and not urlparse(self.path).path.startswith("/interne/"):
            return self._deny()
        p = urlparse(self.path).path.rstrip("/") or "/"
        if p == "/interne/pay-raw":  # réponses brutes de la partie Paie, pour l'appli Travail
            import secrets as _s
            if len(TESSWORK_KEY) >= 20 and _s.compare_digest(self.headers.get("X-Tesswork-Key", ""), TESSWORK_KEY):
                try:
                    with open(os.path.join(DATA, "adp_pay_raw.json"), "rb") as f:
                        return self._send(200, f.read())
                except OSError:
                    return self._send(404, {"ok": False, "error": "Paie pas encore relevée"})
            return self._send(403, {"ok": False})
        if p == "/interne/paie":     # bulletins + pointages + planning des mois passés (appli Travail)
            import secrets as _s
            if len(TESSWORK_KEY) >= 20 and _s.compare_digest(self.headers.get("X-Tesswork-Key", ""), TESSWORK_KEY):
                with LOCK:
                    d = load()
                return self._send(200, {"paie": d.get("paie", {}), "planning": d.get("days", {}),
                                        "conges": d.get("adp", {}).get("requests", [])})
            return self._send(403, {"ok": False})
        if p == "/interne/team":     # appli Travail : planning de l'équipe d'un jour (?day=AAAA-MM-JJ)
            import secrets as _s
            from urllib.parse import parse_qs
            if not (len(TESSWORK_KEY) >= 20 and _s.compare_digest(self.headers.get("X-Tesswork-Key", ""), TESSWORK_KEY)):
                return self._send(403, {"ok": False})
            try:
                day = dt.date.fromisoformat((parse_qs(urlparse(self.path).query).get("day") or [""])[0])
            except ValueError:
                return self._send(400, {"ok": False, "error": "Date invalide"})
            try:
                return self._send(200, team_day(day))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)})
        if p == "/interne/view":     # appli Travail : planning + ADP en lecture seule, avec la clé partagée
            import secrets as _s
            if len(TESSWORK_KEY) >= 20 and _s.compare_digest(self.headers.get("X-Tesswork-Key", ""), TESSWORK_KEY):
                return self._send(200, view())
            return self._send(403, {"ok": False})
        if p in ("/", "/index.html"):
            with open(os.path.join(BASE, "web", "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if p == "/api/view":
            return self._send(200, view())
        if p == "/api/adp-raw":       # réponses brutes d'ADP (Temps), pour vérifier la lecture
            try:
                with open(os.path.join(DATA, "adp_raw.json"), "rb") as f:
                    return self._send(200, f.read())
            except OSError:
                return self._send(404, {"ok": False})
        if p == "/api/adp-shot":      # capture de la dernière connexion ADP ratée
            try:
                with open(os.path.join(DATA, "adp_debug.png"), "rb") as f:
                    return self._send(200, f.read(), "image/png")
            except OSError:
                return self._send(404, {"ok": False})
        self._send(404, {"ok": False})

    def do_POST(self):
        if not self._allowed():
            return self._deny()
        p = urlparse(self.path).path.rstrip("/")
        if p == "/api/refresh":
            return self._send(200, run_check("manuel"))
        if p == "/api/adp":
            return self._send(200, run_adp())
        if p == "/api/conge":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}") if n < 10000 else {}
                start = dt.date.fromisoformat(str(body.get("start"))).isoformat()
                end = dt.date.fromisoformat(str(body.get("end") or start)).isoformat()
            except (ValueError, TypeError):
                return self._send(400, {"ok": False, "error": "Date invalide"})
            return self._send(200, poser_conge(start, end, body.get("type")))
        if p == "/api/team":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}") if n < 10000 else {}
                day = dt.date.fromisoformat(str(body.get("day")))
            except (ValueError, TypeError):
                return self._send(400, {"ok": False, "error": "Date invalide"})
            try:
                return self._send(200, team_day(day))
            except Exception as e:
                log("Équipe :", e)
                return self._send(200, {"ok": False, "error": str(e)})
        if p == "/api/week":
            # semaine demandée depuis le calendrier (ex. dans 2 mois) : relevée en direct sur le site
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}") if n < 10000 else {}
                day = dt.date.fromisoformat(str(body.get("day")))
            except (ValueError, TypeError):
                return self._send(400, {"ok": False, "error": "Date invalide"})
            mon = day - dt.timedelta(days=day.weekday())
            return self._send(200, run_check("à la demande", mon, mon + dt.timedelta(days=7)))
        self._send(404, {"ok": False})


def main():
    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=stdin_loop, daemon=True).start()
    log("Tessplanning démarré" + ("" if EMAIL and PASSWORD else " — renseigne l'e-mail et le mot de passe dans les réglages"))
    ThreadingHTTPServer(("0.0.0.0", 8098), Handler).serve_forever()


if __name__ == "__main__":
    main()

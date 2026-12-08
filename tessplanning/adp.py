"""Relevé de la partie « Temps » de MonADP (jamais la paie).

Un navigateur Chromium invisible se connecte avec l'identifiant et le mot de passe ADP
des réglages, ouvre les pages Temps et garde les réponses de l'API temps d'ADP :
  - /time/v3/workers/<id>/time-off-balances   → compteurs (CP, RCE, ancienneté…)
  - /time/v3/workers/<id>/time-off-requests   → congés et absences posés
  - /time/v2/workers/<id>/time-cards          → fiche de présence (horaires attendus)
Rien d'autre n'est lu.
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.parse

DATA = "/data" if os.path.isdir("/data") else os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
SHOT = os.path.join(DATA, "adp_debug.png")
BASE = "https://mon.adp.com"


def log(*a):
    print("[ADP]", *a, file=sys.stderr, flush=True)


def _visible(page, selector):
    loc = page.locator(selector)
    for i in range(loc.count()):
        el = loc.nth(i)
        try:
            if el.is_visible():
                return el
        except Exception:
            pass
    return None


def _click_submit(page):
    for sel in ("button[type=submit]", "#verifUseridBtn", "#signBtn", "button:has-text('Suivant')",
                "button:has-text('Se connecter')", "button:has-text('Connexion')", "sdf-button[type=submit]"):
        b = _visible(page, sel)
        if b:
            b.click()
            return True
    page.keyboard.press("Enter")
    return True


def _login(page, user, password):
    page.goto(BASE + "/static/redbox/time/balances", wait_until="domcontentloaded", timeout=60000)
    for step in range(6):
        page.wait_for_timeout(2500)
        url = page.url
        if url.startswith(BASE + "/static/redbox"):
            log("connecté")
            return
        pwd = _visible(page, "input[type=password]")
        if pwd:
            pwd.fill(password)
            log("mot de passe saisi")
            _click_submit(page)
            continue
        uid = _visible(page, "input#login-form_username, input[name=username], input[type=email], input[autocomplete=username], input[type=text]")
        if uid:
            uid.fill(user)
            log("identifiant saisi")
            _click_submit(page)
            continue
        log("étape", step, "page inattendue :", urllib.parse.urlsplit(url).netloc + urllib.parse.urlsplit(url).path)
    page.screenshot(path=SHOT)
    if re.search(r"code|verif|otp|mfa", page.content(), re.I) and not page.url.startswith(BASE + "/static"):
        raise RuntimeError("ADP demande un code de vérification : connexion automatique impossible")
    raise RuntimeError("Connexion ADP impossible (identifiant/mot de passe ou page changée)")


def fetch(user, password, weeks_ahead=4):
    if not user or not password:
        raise RuntimeError("Identifiant ou mot de passe ADP manquant dans les réglages")
    from playwright.sync_api import sync_playwright
    got = {"balances": None, "requests": None, "timecards": []}
    worker = {"id": None}

    def on_response(r):
        u = r.url
        if "/time/" not in u or not u.startswith(BASE):
            return
        m = re.search(r"/workers/([^/]+)/", u)
        if m:
            worker["id"] = m.group(1)
        try:
            if "time-off-balances" in u:
                got["balances"] = r.json()
            elif "time-off-requests" in u and got["requests"] is None:
                got["requests"] = r.json()
        except Exception as e:
            log("réponse illisible", e)

    with sync_playwright() as p:
        exe = "/usr/bin/chromium" if os.path.exists("/usr/bin/chromium") else None
        b = p.chromium.launch(executable_path=exe, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = b.new_context(locale="fr-FR", timezone_id="Europe/Paris",
                            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36")
        page = ctx.new_page()
        page.on("response", on_response)
        try:
            _login(page, user, password)
            page.wait_for_timeout(4000)
            if not worker["id"]:
                raise RuntimeError("Identifiant salarié ADP introuvable")
            # tous les congés et absences posés (sans le filtre « 30 prochains jours » de la page)
            r = page.request.get(f"{BASE}/time/v3/workers/{worker['id']}/time-off-requests", headers={"Accept": "application/json"})
            if r.ok:
                got["requests"] = r.json()
            else:
                log("congés posés →", r.status)
            # fiche de présence : semaine passée + semaines à venir
            today = dt.date.today()
            mon = today - dt.timedelta(days=today.weekday() + 7)
            for w in range(weeks_ahead + 2):
                a = mon + dt.timedelta(weeks=w)
                z = a + dt.timedelta(days=6)
                flt = f"timeCards/timePeriod/startDate eq '{a.isoformat()}' and timeCards/timePeriod/endDate eq '{z.isoformat()}'"
                url = f"{BASE}/time/v2/workers/{worker['id']}/time-cards?$expand=dayEntries&$filter={urllib.parse.quote(flt)}"
                r = page.request.get(url, headers={"Accept": "application/json"})
                if r.ok:
                    got["timecards"].append(r.json())
                else:
                    log("fiche de présence", a, "→", r.status)
            if got["balances"] is None:
                r = page.request.get(f"{BASE}/time/v3/workers/{worker['id']}/time-off-balances", headers={"Accept": "application/json"})
                if r.ok:
                    got["balances"] = r.json()
        except Exception:
            try:
                page.screenshot(path=SHOT)
            except Exception:
                pass
            raise
        finally:
            b.close()
    return got


# ---------------------------------------------------------------- lecture des réponses (formats ADP souples)
def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _txt(v):
    if isinstance(v, dict):
        return v.get("shortName") or v.get("longName") or v.get("labelName") or v.get("codeValue") or v.get("name") or ""
    return "" if v is None else str(v)


def parse_balances(raw):
    out = []
    for o in _walk(raw):
        if not isinstance(o, dict):
            continue
        name = _txt(o.get("timeOffPolicyCode") or o.get("policyCode") or o.get("balanceTypeCode") or o.get("nameCode"))
        q = o.get("totalQuantity") or o.get("balanceQuantity") or o.get("quantity")
        if isinstance(o.get("timeOffBalances"), list) or not name or q is None:
            continue
        if isinstance(q, dict):
            val, unit = q.get("quantityValue"), _txt(q.get("unitCode") or q.get("unitTimeCode"))
        else:
            val, unit = q, ""
        asof = o.get("asOfDate") or (o.get("balancePeriod") or {}).get("endDate") or ""
        out.append({"name": name, "value": val, "unit": unit, "asof": str(asof)[:10]})
    seen, res = set(), []
    for x in out:
        k = (x["name"], str(x["value"]), x["asof"])
        if k not in seen:
            seen.add(k)
            res.append(x)
    return res


def parse_requests(raw):
    out = []
    for o in _walk(raw):
        if not isinstance(o, dict):
            continue
        per = o.get("timeOffPeriod") or o.get("requestPeriod") or o.get("period")
        if not isinstance(per, dict):
            continue
        start = str(per.get("startDate") or per.get("startDateTime") or "")[:10]
        end = str(per.get("endDate") or per.get("endDateTime") or start)[:10]
        if not start:
            continue
        status = _txt(o.get("requestStatusCode") or o.get("statusCode") or o.get("status"))
        kind = _txt(o.get("timeOffPolicyCode") or o.get("policyCode") or o.get("timeOffTypeCode") or o.get("eventCode"))
        rid = str(o.get("timeOffRequestID") or o.get("requestID") or o.get("itemID") or f"{kind}-{start}-{end}")
        out.append({"id": rid, "start": start, "end": end, "status": status, "kind": kind})
    seen, res = set(), []
    for x in out:
        if x["id"] not in seen:
            seen.add(x["id"])
            res.append(x)
    return sorted(res, key=lambda x: x["start"])


def parse_timecards(raws):
    """Horaires attendus par jour : {"2026-12-10": ["11:00-13:00", "14:00-19:00"]}."""
    days = {}
    for raw in raws:
        for o in _walk(raw):
            if not isinstance(o, dict) or not o.get("entryDate"):
                continue
            k = str(o["entryDate"])[:10]
            sl = days.setdefault(k, [])
            for s in _walk(o):
                if not isinstance(s, dict):
                    continue
                st = s.get("startDateTime") or s.get("startTime")
                en = s.get("endDateTime") or s.get("endTime")
                if st and en:
                    a, z = str(st)[11:16] or str(st)[:5], str(en)[11:16] or str(en)[:5]
                    if re.match(r"\d\d:\d\d", a) and f"{a}-{z}" not in sl:
                        sl.append(f"{a}-{z}")
            sl.sort()
    return days


def dump(raw):
    with open(os.path.join(DATA, "adp_raw.json"), "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=1)

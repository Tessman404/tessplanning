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
    got = {"balances": None, "requests": None, "timecards": [], "pay": [], "all_urls": []}
    wid_file = os.path.join(DATA, "adp_worker.txt")
    try:
        worker = {"id": open(wid_file).read().strip() or None}
    except OSError:
        worker = {"id": None}

    def on_response(r):
        u = r.url
        if u.startswith(BASE) and len(got["all_urls"]) < 400:
            got["all_urls"].append(u.split("?")[0])
        # partie Paie (bulletins) : on garde les réponses JSON pour les lire ensuite
        if u.startswith(BASE) and "/time/" not in u and re.search(r"pay|statement|bulletin|paie", u, re.I):
            try:
                if "json" in (r.headers.get("content-type") or ""):
                    got["pay"].append({"url": u.split("?")[0], "query": u.split("?")[1][:300] if "?" in u else "", "json": r.json()})
            except Exception:
                pass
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
            for _ in range(3):           # ouvrir la page Temps et attendre qu'elle interroge l'API
                if got["balances"] is not None and worker["id"]:
                    break
                try:
                    with page.expect_response(lambda r: "time-off-balances" in r.url, timeout=30000):
                        page.goto(BASE + "/static/redbox/time/balances", wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    log("page Temps sans réponse :", type(e).__name__)
            page.wait_for_timeout(1500)
            if not worker["id"]:
                raise RuntimeError("Identifiant salarié ADP introuvable")
            try:
                with open(wid_file, "w") as f:
                    f.write(worker["id"])
            except OSError:
                pass
            # tous les congés et absences posés (sans le filtre « 30 prochains jours » de la page)
            t0 = dt.date.today()
            flt = f"datePeriod/startDate ge '{(t0 - dt.timedelta(days=365)).isoformat()}' and datePeriod/endDate le '{(t0 + dt.timedelta(days=400)).isoformat()}'"
            r = page.request.get(f"{BASE}/time/v3/workers/{worker['id']}/time-off-requests?$filter={urllib.parse.quote(flt)}",
                                 headers={"Accept": "application/json"})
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
    """Un solde par compteur : CP en cours, CP écoulés, R.C.E., congés d'ancienneté…"""
    out = []
    for o in _walk(raw):
        if not isinstance(o, dict) or not isinstance(o.get("policyBalances"), list):
            continue
        name = _txt(o.get("timeOffPolicyCode")).strip()
        item = {"name": name, "value": None, "unit": "", "earned": None, "taken": None}
        for pb in o["policyBalances"]:
            kind = ((pb.get("balanceTypeCode") or {}).get("codeValue") or "").lower()
            q, t = pb.get("totalQuantity"), pb.get("totalTime")
            if isinstance(q, dict):
                val, unit = q.get("quantityValue"), _txt(q.get("unitTimeCode"))
            elif isinstance(t, dict):
                val, unit = t.get("timeValue"), _txt(t.get("nameCode"))
            else:
                continue
            if kind == "available" or item["value"] is None and kind not in ("earned", "taken"):
                item["value"], item["unit"] = val, unit
            elif kind in ("earned", "taken"):
                item[kind] = val
        m = re.search(r"\((\d\d)/(\d\d)/(\d{4})\)", name)
        item["asof"] = f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else ""
        item["name"] = re.sub(r"\s*\(\d\d/\d\d/\d{4}\)\s*", "", name)
        if item["value"] is not None:
            out.append(item)
    return out


def parse_requests(raw):
    """Congés et absences posés (les anomalies de pointage et heures en plus sont ignorées)."""
    out = []
    for o in (raw or {}).get("timeOffRequests", []) or []:
        st = o.get("requestStatusCode") or {}
        for e in o.get("timeOffEntries", []) or []:
            per = e.get("dateTimePeriod") or e.get("datePeriod") or {}
            start = str(per.get("startDateTime") or per.get("startDate") or "")[:10]
            end = str(per.get("endDateTime") or per.get("endDate") or start)[:10]
            kind = _txt(e.get("payCode") or e.get("timeOffPolicyCode"))
            if not start or re.search(r"anomalie|heures en", kind, re.I):
                continue
            a, z = str(per.get("startDateTime") or "")[11:16], str(per.get("endDateTime") or "")[11:16]
            if start == end and a and z and a != "00:00":   # absence de quelques heures seulement
                continue
            out.append({"id": f"{o.get('timeOffRequestID')}-{start}", "start": start, "end": end, "kind": kind,
                        "status": st.get("shortName") or st.get("codeValue") or "", "code": (st.get("codeValue") or "").lower(),
                        "submitted": str(o.get("requestDateTime") or "")[:10]})
    return sorted(out, key=lambda x: x["start"])


def parse_timecards(raws):
    """Pointages réels par jour (présence générée par le web) : {"2026-12-08": ["09:27", "13:03", "13:59"]}."""
    days = {}
    for raw in raws:
        for tc in (raw or {}).get("timeCards", []) or []:
            for de in tc.get("dayEntries", []) or []:
                k = str(de.get("entryDate") or "")[:10]
                if not k:
                    continue
                pts = []
                for te in de.get("timeEntries", []) or []:
                    a = str((te.get("startPeriod") or {}).get("startDateTime") or "")[11:16]
                    z = str((te.get("endPeriod") or {}).get("endDateTime") or "")[11:16]
                    if a:
                        pts.append(a + ("-" + z if z else ""))
                days[k] = sorted(set(pts))
    return days


def dump_pay(raw):
    try:
        with open(os.path.join(DATA, "adp_pay_raw.json"), "w", encoding="utf-8") as f:
            json.dump({"page": raw.get("pay_url"), "reponses": raw.get("pay", []), "menu": raw.get("menu"),
                       "routes": raw.get("routes"), "urls": sorted(set(raw.get("all_urls", [])))}, f, ensure_ascii=False)
    except Exception as e:
        log("paie non enregistrée :", e)


def dump(raw):
    with open(os.path.join(DATA, "adp_raw.json"), "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- poser un congé (même parcours que sur le site)
def _shadow_click(page, tag, text, exact=True):
    """Clique l'élément <tag> (composants ADP, dans des shadow DOM) dont le texte correspond."""
    return page.evaluate("""([tag, text, exact]) => {
        const all = (root, out=[]) => { for (const el of root.querySelectorAll('*')) { out.push(el); if (el.shadowRoot) all(el.shadowRoot, out); } return out; };
        const ok = e => { const t = (e.textContent || '').trim(); return exact ? t === text : t.includes(text); };
        const el = all(document).filter(e => e.tagName === tag.toUpperCase() && ok(e) && e.getClientRects().length)[0];
        if (!el) return false;
        el.click();
        return true;
    }""", [tag, text, exact])


def _panel_text(page):
    return page.evaluate("""() => {
        const all = (root, out=[]) => { for (const el of root.querySelectorAll('*')) { out.push(el); if (el.shadowRoot) all(el.shadowRoot, out); } return out; };
        const p = all(document).find(e => /^Étape \\d sur 4/.test((e.textContent || '').trim()) && e.childElementCount === 0);
        let box = p; for (let i = 0; i < 8 && box && box.parentElement; i++) box = box.parentElement;
        return box ? box.innerText : '';
    }""")


def submit_leave(user, password, start, end, kind="Congés Payés journée", dry_run=False):
    """Pose une demande d'absence dans MonADP (Temps › Ajouter un évènement), envoyée au valideur.

    start / end : dates ISO (AAAA-MM-JJ). Renvoie {"ok", "status", "message"}.
    """
    if not user or not password:
        raise RuntimeError("Identifiant ou mot de passe ADP manquant dans les réglages")
    a, z = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    if z < a:
        raise RuntimeError("La date de fin est avant la date de début")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        exe = "/usr/bin/chromium" if os.path.exists("/usr/bin/chromium") else None
        b = p.chromium.launch(executable_path=exe, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = b.new_context(locale="fr-FR", timezone_id="Europe/Paris", viewport={"width": 1400, "height": 900},
                            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36")
        page = ctx.new_page()
        try:
            _login(page, user, password)
            page.goto(BASE + "/static/redbox/time/balances?view=ptoRequest", wait_until="domcontentloaded", timeout=60000)
            # étape 1 : type d'évènement
            search = page.locator("input[placeholder='Rechercher']").first
            search.wait_for(state="visible", timeout=30000)
            search.fill(kind)
            page.wait_for_timeout(1200)
            if not _shadow_click(page, "sdf-select-item", kind):
                raise RuntimeError(f"Type « {kind} » introuvable dans ADP")
            page.wait_for_timeout(600)
            _shadow_click(page, "sdf-button", "Suivant", exact=False)
            # étape 2 : dates
            dates = page.locator("input[placeholder='JJ/MM/AAAA']")
            dates.first.wait_for(state="visible", timeout=30000)
            for i, d in enumerate((a, z)):
                dates.nth(i).click()
                dates.nth(i).fill("")
                page.keyboard.type(d.strftime("%d%m%Y"), delay=40)
            page.keyboard.press("Tab")
            page.wait_for_timeout(800)
            _shadow_click(page, "sdf-button", "Suivant", exact=False)
            page.wait_for_timeout(2500)
            txt = _panel_text(page)
            if "Étape 3" not in txt:
                raise RuntimeError("ADP refuse ces dates : " + re.sub(r"\s+", " ", txt)[:300])
            if dry_run:                  # essai : s'arrête avant d'envoyer
                log("essai OK, rien envoyé :", re.sub(r"\s+", " ", txt)[:200])
                return {"ok": True, "status": "essai (non envoyé)", "message": ""}
            # étape 3 : vérifier et envoyer
            with page.expect_response(lambda r: "time-off-request.submit" in r.url and r.request.method == "POST",
                                      timeout=60000) as resp:
                if not (_shadow_click(page, "sdf-button", "Envoyer", exact=False)
                        or _shadow_click(page, "sdf-button", "Suivant", exact=False)):
                    raise RuntimeError("Bouton Envoyer introuvable")
            r = resp.value
            try:
                body = r.json()
            except Exception:
                body = {}
            msgs = [m.get("userMessage", {}).get("messageTxt", "") for m in _walk(body)
                    if isinstance(m, dict) and isinstance(m.get("userMessage"), dict)]
            errors = [m.get("userMessage", {}).get("messageTxt", "") for m in _walk(body)
                      if isinstance(m, dict) and isinstance(m.get("userMessage"), dict)
                      and ((m.get("messageTypeCode") or {}).get("codeValue") or "").lower() == "error"]
            page.wait_for_timeout(2500)
            final = re.sub(r"\s+", " ", _panel_text(page))
            if not r.ok or errors:
                raise RuntimeError("ADP a refusé la demande : " + ("; ".join(errors) or f"HTTP {r.status}"))
            status = "En attente" if "En attente" in final else ("Validé" if "Valid" in final else "envoyée")
            log("congé posé", kind, start, end, "→", status)
            return {"ok": True, "status": status, "message": "; ".join(m for m in msgs if m)}
        except Exception:
            try:
                page.screenshot(path=SHOT)
            except Exception:
                pass
            raise
        finally:
            b.close()


# ---------------------------------------------------------------- paie : bulletins + pointages des mois passés
def _clean_line(t):
    """Retire de la ligne d'un bulletin les numéros sensibles (sécurité sociale, IBAN), sans toucher aux montants."""
    if re.search(r"S[EÉ]CURIT[EÉ] SOCIALE|IBAN", t, re.I):
        return re.split(r":", t, 1)[0] + ": [masqué]" if ":" in t else "[masqué]"
    t = re.sub(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}\b", "[masqué]", t)               # IBAN sans libellé
    t = re.sub(r"(?<![\d,])[12](?:\s?\d){12}(?:\s?\d{2})?(?![\d,])", "[masqué]", t)        # n° de sécu (13/15 chiffres)
    return t.strip()


def _pdf_lines(data):
    import io
    from pypdf import PdfReader
    out = []
    for pg in PdfReader(io.BytesIO(data)).pages:
        for line in (pg.extract_text() or "").splitlines():
            line = re.sub(r"\s+", " ", line).strip()
            if line:
                out.append(_clean_line(line))
    return out


def _amt(o):
    try:
        return round(float((o or {}).get("amountValue")), 2)
    except (TypeError, ValueError):
        return None


def fetch_pay(user, password, months=7):
    """Bulletins des derniers mois (montants + lignes du bulletin en texte, sans garder le PDF)
    et pointages ADP jour par jour sur la même période."""
    if not user or not password:
        raise RuntimeError("Identifiant ou mot de passe ADP manquant dans les réglages")
    from playwright.sync_api import sync_playwright
    out = {"bulletins": [], "pointages": {}}
    with sync_playwright() as p:
        exe = "/usr/bin/chromium" if os.path.exists("/usr/bin/chromium") else None
        b = p.chromium.launch(executable_path=exe, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = b.new_context(locale="fr-FR", timezone_id="Europe/Paris",
                            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36")
        page = ctx.new_page()
        try:
            _login(page, user, password)
            page.goto(BASE + "/static/redbox/pay", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            r = page.request.get(BASE + f"/v1_0/O/A/payStatements?adjustments=yes&numberoflastpaydates={months + 2}",
                                 headers={"Accept": "application/json"})
            if not r.ok:
                raise RuntimeError(f"Liste des bulletins inaccessible ({r.status})")
            lst = (r.json() or {}).get("payStatements", []) or []
            for st in lst[:months + 1]:
                item = {"date": st.get("payDate"), "net": _amt(st.get("netPayAmount")), "brut": _amt(st.get("grossPayAmount")),
                        "gains": [], "retenues": [], "totaux": {}, "lignes": []}
                href = (st.get("payDetailUri") or {}).get("href")
                if href:
                    rd = page.request.get(BASE + href, headers={"Accept": "application/json"})
                    if rd.ok:
                        ps = (rd.json() or {}).get("payStatement", {}) or {}
                        item["periode"] = ps.get("payPeriod")
                        item["gains"] = [{"libelle": e.get("earningCodeName"), "montant": _amt(e.get("earningAmount")),
                                          "cumul": _amt(e.get("earningYTDAmount"))} for e in ps.get("earnings", []) or []]
                        item["retenues"] = [{"libelle": e.get("codeName"), "montant": _amt(e.get("deductionAmount"))}
                                            for e in ps.get("deductions", []) or []]
                        for sec in ps.get("otherPay", []) or []:
                            for x in sec.get("otherPayDetail", []) or []:
                                lab = next((v for k, v in x.items() if isinstance(v, str) and "name" in k.lower()), None)
                                val = next((_amt(v) for k, v in x.items() if isinstance(v, dict) and "amountValue" in v
                                            and "ytd" not in k.lower() and "cumul" not in k.lower()), None)
                                if lab:
                                    item["totaux"][lab] = val
                img = (st.get("statementImageUri") or {}).get("href")
                if img:
                    try:
                        ri = page.request.get(img if img.startswith("http") else BASE + img)
                        if ri.ok and ri.body()[:4] == b"%PDF":
                            item["lignes"] = _pdf_lines(ri.body())
                        else:
                            log("bulletin PDF", item["date"], "→", ri.status)
                    except Exception as e:
                        log("bulletin PDF illisible :", e)
                out["bulletins"].append(item)
            # pointages réels sur la période des bulletins
            wid = None
            try:
                wid = open(os.path.join(DATA, "adp_worker.txt")).read().strip()
            except OSError:
                pass
            if wid:
                today = dt.date.today()
                start = (today.replace(day=1) - dt.timedelta(days=31 * months)).replace(day=1)
                mon = start - dt.timedelta(days=start.weekday())
                raws = []
                while mon <= today:
                    z = mon + dt.timedelta(days=6)
                    flt = f"timeCards/timePeriod/startDate eq '{mon.isoformat()}' and timeCards/timePeriod/endDate eq '{z.isoformat()}'"
                    rr = page.request.get(f"{BASE}/time/v2/workers/{wid}/time-cards?$expand=dayEntries&$filter={urllib.parse.quote(flt)}",
                                          headers={"Accept": "application/json"})
                    if rr.ok:
                        raws.append(rr.json())
                    mon += dt.timedelta(weeks=1)
                out["pointages"] = parse_timecards(raws)
        finally:
            b.close()
    log(f"Paie : {len(out['bulletins'])} bulletin(s), {len(out['pointages'])} jour(s) de pointage")
    return out

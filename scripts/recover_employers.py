"""Recover Giulia's scheduled scans on the configured job portals."""
import hashlib
import html
import json
import xml.etree.ElementTree as ET
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROME = ZoneInfo("Europe/Rome")
DATA = Path("data/jobs.json")
CATALOG = json.loads(Path("data/source_catalog.json").read_text())
CITIES = {"firenze", "arezzo", "figline valdarno", "incisa valdarno", "figline e incisa valdarno", "reggello", "rignano sull'arno", "san giovanni valdarno", "montevarchi", "terranuova bracciolini", "cavriglia", "loro ciuffenna", "castelfranco piandiscò", "bucine", "laterina pergine valdarno"}
ROLES = {"Vendita": "vendit|commess|sales advisor|sales assistant|cassier|gastronom|banconist|supermercat|surgelat", "Magazzino": "magazzin|warehouse|ricevimento merci|smistamento merci", "Ristorazione": "barista|ristorazione|mensa|cucina|porzionamento|distribuzione pasti", "Produzione": "confezionamento|pelletteria|operaio.*produzione", "Servizi": "servizi operativi"}
def now():
    return datetime.now(ROME)

def read(url):
    req = urllib.request.Request(url, headers={"User-Agent": "GiuliaJobRadar/1.1"})
    with urllib.request.urlopen(req, timeout=6) as res:
        return res.read(12000000).decode("utf-8", "replace")

def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()

def save(change):
    # Reapply only this run's changes to the latest tree on every non-fast-forward.
    for attempt in range(4):
        git("fetch", "origin", "main")
        git("reset", "--hard", "origin/main")
        doc = json.loads(DATA.read_text())
        if not change(doc):
            return False
        DATA.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        git("add", str(DATA))
        git("commit", "-m", "Record Giulia employer-feed recovery")
        try:
            git("push", "origin", "HEAD:main")
            return True
        except subprocess.CalledProcessError:
            if attempt == 3:
                raise
            time.sleep(2)

def scan(source, previous, seen_at, slot):
    domain = source["searchDomain"]
    aliases = [domain] + (["adecco.com"] if domain == "adecco.it" else [])
    def allowed(url):
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        return parsed.scheme == "https" and any(host == d or host.endswith("." + d) for d in aliases)
    def matches(url):
        slug = urllib.parse.unquote(url).replace("-", " ").lower()
        return any(re.search(expr, slug, re.I) for expr in ROLES.values()) and any(city in slug for city in CITIES)
    candidates = []
    errors = []
    if source.get("sitemap"):
        try:
            root = ET.fromstring(read(source["sitemap"]))
            candidates.extend(u.text for u in root.findall(".//{*}url/{*}loc") if u.text and allowed(u.text) and matches(u.text))
        except Exception as exc:
            errors.append(str(exc))
    # Recheck recent individual listings even when a native search needs a connector.
    candidates.extend(j["url"] for j in sorted(previous, key=lambda x: str(x.get("firstSeenAt", "")), reverse=True)
                      if j.get("active") and allowed(j.get("url", "")))
    jobs, checked = [], 0
    for url in list(dict.fromkeys(candidates))[:4]:
        try:
            page = read(url)
            for raw in re.findall(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', page, re.I | re.S):
                try:
                    value = json.loads(raw)
                except ValueError:
                    continue
                nodes = value if isinstance(value, list) else value.get("@graph", [value]) if isinstance(value, dict) else []
                for item in nodes:
                    if not isinstance(item, dict) or item.get("@type") != "JobPosting":
                        continue
                    checked += 1
                    title = html.unescape(item.get("title", "")).strip()
                    cat = next((k for k, exp in ROLES.items() if re.search(exp, title, re.I)), None)
                    if not cat or re.search("manager|responsabile|director|senior|capo reparto|portafoglio clienti|agente di commercio", title, re.I):
                        continue
                    locations = item.get("jobLocation") or []
                    if not isinstance(locations, list):
                        locations = [locations]
                    city = next((loc["address"]["addressLocality"] for loc in locations if isinstance(loc, dict)
                            and isinstance(loc.get("address"), dict) and str(loc["address"].get("addressLocality","")).lower().strip() in CITIES), None)
                    expiry = str(item.get("validThrough") or "")[:10]
                    if not city or not expiry or expiry < seen_at[:10]:
                        continue
                    company = (item.get("hiringOrganization") or {}).get("name")
                    if not company:
                        continue
                    jobs.append(dict(id="portal-"+hashlib.sha256(url.encode()).hexdigest()[:16], date=str(item.get("datePosted") or seen_at)[:10],
                        company=company, title=title, location=city, workMode="Non dichiarato", contract="Non dichiarato", salary="Non dichiarato",
                        category=cat, score=8, source=source["name"], url=url, summary=title+" presso "+company+", "+city+".",
                        checks=["Scheda individuale verificata "+seen_at], remote=False, active=True, firstSeenAt=seen_at, firstSeenRun=slot))
        except Exception as exc:
            errors.append(str(exc))
    if not checked:
        raise ValueError("; ".join(errors[:2]) or "Nessuna scheda individuale verificata; usare la ricerca principale")
    return jobs, checked

def main():
    instant = now()
    cron = os.environ.get("EVENT_CRON", "")
    if cron:
        hour = int(cron.split()[1])
        due = instant.astimezone(timezone.utc).replace(hour=hour, minute=15, second=0, microsecond=0)
        if due > instant:
            due -= timedelta(days=1)
        due = due.astimezone(ROME)
        if due.hour not in (10, 16):
            return
        due -= timedelta(minutes=45)
    else:
        due = instant
    manual = not cron
    slot = "Manuale" if manual else due.strftime("%H:%M")
    day = due.date().isoformat()
    key = "manual-" + os.environ["GITHUB_RUN_ID"] if manual else day + "/" + slot
    record = dict(startedAt=instant.isoformat(), status="running", newJobs=None, sourcesChecked=[], errors={})
    def slot_runs(audit):
        return audit.get("runs", {}) if audit.get("date") == day else audit.get("history", {}).get(day, {})
    def checkpoint(doc):
        audit = doc["audit"]
        primary = slot_runs(audit).get(slot, {})
        if not manual and primary.get("status") in ("complete", "completed"):
            return False
        runs = audit.setdefault("employerRecovery", {})
        if runs.get(key, {}).get("status") == "partial":
            return False
        runs[key] = record.copy()
        return True
    if not save(checkpoint):
        print("Slot già coperto")
        return
    print("Checkpoint pubblicato:", key, flush=True)
    jobs = []
    record["entriesRead"] = {}
    previous = json.loads(DATA.read_text())["jobs"]
    for source in CATALOG["sources"]:
        tenant = source["name"]
        try:
            found, count = scan(source, previous, instant.isoformat(), slot)
            jobs.extend(found)
            record["entriesRead"][tenant] = count
            record["sourcesChecked"].append(tenant)
        except Exception as exc:
            record["errors"][tenant] = str(exc)
        print(tenant, record["errors"].get(tenant, record["entriesRead"].get(tenant)), flush=True)
    def finish(doc):
        audit = doc["audit"]
        urls = {j["url"].rstrip("/") for j in doc["jobs"]}
        ids = {j["id"] for j in doc["jobs"]}
        new = []
        for job in jobs:
            url = job["url"].rstrip("/")
            if url not in urls and job["id"] not in ids:
                new.append(job)
                urls.add(url)
                ids.add(job["id"])
        doc["jobs"][:0] = new
        ok = bool(record["sourcesChecked"])
        record.update(completedAt=now().isoformat(), status="partial" if ok else "failed",
                      newJobs=len(new) or None, verifiedNewJobs=len(new), requiredSourcesTotal=len(CATALOG["sources"]),
                      requiredSourcesChecked=len(record["sourcesChecked"]), activeJobs=sum(j.get("active") is True for j in doc["jobs"]),
                      notes="Recupero delle schede individuali sui portali del catalogo. Copertura parziale.")
        audit["employerRecovery"][key] = record.copy()
        if not manual:
            if audit.get("date", "") < day:
                audit.setdefault("history", {}).setdefault(audit["date"], {}).update(audit["runs"])
                audit.update(date=day, runs={})
            runs = audit["runs"] if audit["date"] == day else audit.setdefault("history", {}).setdefault(day, {})
            old = runs.get(slot, {})
            if old.get("status") in (None, "failed"):
                runs[slot] = dict(record, scheduledFor=due.isoformat(), previousAttempt=old or None)
            else:
                old["employerRecoveryKey"] = key
        if ok:
            doc["generatedAt"] = record["completedAt"]
        return True
    save(finish)
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print("changed=true", file=out)
    print(json.dumps(record, ensure_ascii=False))
    if not record["sourcesChecked"]:
        raise RuntimeError("Nessuna fonte verificata")

if __name__ == "__main__":
    main()

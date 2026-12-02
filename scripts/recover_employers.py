"""Recover Giulia's scheduled scans through public employer vacancy feeds."""
import json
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
TENANTS = ["JYSK", "METROMAKRO", "HMGroup", "Kiabi", "IKEA"]
CITIES = {"firenze", "arezzo", "figline valdarno", "incisa valdarno", "figline e incisa valdarno", "reggello", "rignano sull'arno", "san giovanni valdarno", "montevarchi", "terranuova bracciolini", "cavriglia", "loro ciuffenna", "castelfranco piandiscò", "bucine", "laterina pergine valdarno"}
ROLES = {"Vendita": "vendit|commess|sales advisor|sales assistant|cassier|gastronom", "Magazzino": "magazzin|warehouse|ricevimento merci", "Ristorazione": "barista|ristorazione|mensa|cucina", "Produzione": "confezionamento|pelletteria"}
def now():
    return datetime.now(ROME)

def get(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "GiuliaJobRadar/1.0"})
    with urllib.request.urlopen(req, timeout=12) as res:
        return json.load(res)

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

def scan(tenant, seen_at, slot):
    base = "https://api.smartrecruiters.com/v1/companies/" + tenant + "/postings"
    vacancies = []
    offset = 0
    while True:
        page = get(base + "?" + urllib.parse.urlencode({"country": "it", "limit": 100, "offset": offset}))
        entries = page["content"]
        for item in entries:
            loc = item.get("location") or {}
            title = item["name"]
            city = loc.get("city", "").strip()
            if city.lower() not in CITIES or loc.get("country", "").lower() != "it":
                continue
            category = next((name for name, expr in ROLES.items() if re.search(expr, title, re.I)), None)
            if not category or re.search("manager|responsabile|director|senior|capo reparto|portafoglio clienti|agente di commercio|account executive", title, re.I):
                continue
            detail = get(base + "/" + urllib.parse.quote(item["id"], safe=""))
            url = detail.get("postingUrl")
            if not url or urllib.parse.urlsplit(url).hostname != "jobs.smartrecruiters.com":
                continue
            company = detail["company"]["name"]
            vacancies.append(dict(id="sr-" + tenant + "-" + item["id"], date=item["releasedDate"][:10],
                company=company, title=title, location=city, workMode="Non dichiarato",
                contract=(detail.get("typeOfEmployment") or {}).get("label") or "Non dichiarato",
                salary="Non dichiarato", category=category, score=8, source=company, url=url,
                summary=title + " presso " + company + ", " + city + ".",
                checks=["Scheda individuale ATS aziendale verificata " + seen_at],
                remote=False, active=True, firstSeenAt=seen_at, firstSeenRun=slot))
        offset += len(entries)
        if offset >= page["totalFound"] or not entries:
            return vacancies, offset

def main():
    instant = now()
    cron = os.environ.get("EVENT_CRON", "")
    if cron:
        hour = int(cron.split()[1])
        due = instant.astimezone(timezone.utc).replace(hour=hour, minute=35, second=0, microsecond=0)
        if due > instant:
            due -= timedelta(days=1)
        due = due.astimezone(ROME)
        if due.hour not in (8, 15):
            return
    else:
        due = instant
    manual = not cron
    slot = "Manuale" if manual else due.strftime("%H:00")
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
    for tenant in TENANTS:
        try:
            found, count = scan(tenant, instant.isoformat(), slot)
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
                      newJobs=len(new) or None, verifiedNewJobs=len(new), requiredSourcesTotal=60,
                      requiredSourcesChecked=len(record["sourcesChecked"]), activeJobs=sum(j.get("active") is True for j in doc["jobs"]),
                      notes="Recupero tramite portali aziendali. Copertura parziale.")
        audit["employerRecovery"][key] = record.copy()
        if not manual:
            if audit.get("date", "") < day:
                audit.setdefault("history", {}).setdefault(audit["date"], {}).update(audit["runs"])
                audit.update(date=day, runs={})
            runs = audit["runs"] if audit["date"] == day else audit.setdefault("history", {}).setdefault(day, {})
            old = runs.get(slot, {})
            if old.get("status") in (None, "failed"):
                runs[slot] = dict(record, scheduledFor=due.replace(minute=0).isoformat(), previousAttempt=old or None)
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

"""Poll public job boards and alert only on new postings that match your filters."""
import argparse
import datetime
import json
import logging
import os
import re
import smtplib
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ATOM = "{http://www.w3.org/2005/Atom}"
WORKDAY_PAGE = 20
log = logging.getLogger("watcher")


def http(url, body=None, attempts=5):
    headers = {"User-Agent": "job-signal-watcher", "Accept": "application/json, application/xml"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers)
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code != 429 or attempt == attempts - 1:
                raise
            retry_after = error.headers.get("Retry-After", "")
            time.sleep(min(int(retry_after), 60) if retry_after.isdigit() else 2 ** (attempt + 1))


def job(key, title, url, location=""):
    return {"id": str(key), "title": title.strip(), "url": url, "location": location.strip()}


def fetch_greenhouse(board, fetch):
    data = json.loads(fetch(f"https://boards-api.greenhouse.io/v1/boards/{board['token']}/jobs"))
    return [job(j["id"], j["title"], j["absolute_url"], (j.get("location") or {}).get("name") or "")
            for j in data["jobs"]]


def fetch_lever(board, fetch):
    data = json.loads(fetch(f"https://api.lever.co/v0/postings/{board['token']}?mode=json"))
    result = []
    for j in data:
        location = (j.get("categories") or {}).get("location") or ""
        if j.get("workplaceType") == "remote":
            location += " (remote)"
        result.append(job(j["id"], j["text"], j["hostedUrl"], location))
    return result


def fetch_ashby(board, fetch):
    data = json.loads(fetch(f"https://api.ashbyhq.com/posting-api/job-board/{board['token']}"))
    result = []
    for j in data["jobs"]:
        location = j.get("location") or ""
        if j.get("isRemote"):
            location += " (remote)"
        result.append(job(j["id"], j["title"], j["jobUrl"], location))
    return result


def fetch_rippling(board, fetch):
    data = json.loads(fetch(f"https://api.rippling.com/platform/api/ats/v1/board/{board['token']}/jobs"))
    return [job(j["uuid"], j["name"], j["url"], (j.get("workLocation") or {}).get("label") or "")
            for j in data]


def fetch_workday(board, fetch):
    tenant, host, site = board["tenant"], board["host"], board["site"]
    base = f"https://{tenant}.{host}.myworkdayjobs.com"
    result = []
    for term in board.get("searches", [""]):
        for page in range(board.get("max_pages", 10)):
            body = {"limit": WORKDAY_PAGE, "offset": page * WORKDAY_PAGE,
                    "searchText": term, "appliedFacets": {}}
            postings = json.loads(fetch(f"{base}/wday/cxs/{tenant}/{site}/jobs", body))["jobPostings"]
            for j in postings:
                path = j.get("externalPath")
                if not path:
                    continue
                location = j.get("locationsText") or ""
                # "3 Locations" hides the real places, so treat it as unknown.
                if re.fullmatch(r"\d+ Locations", location):
                    location = ""
                posting = job(path, j["title"], f"{base}/{site}{path}", location)
                posting["detail"] = f"{base}/wday/cxs/{tenant}/{site}{path}"
                result.append(posting)
            if len(postings) < WORKDAY_PAGE:
                break
    return result


def resolve_location(posting, fetch):
    """Replace a Workday list summary with every location from the posting's detail page."""
    try:
        info = json.loads(fetch(posting["detail"]))["jobPostingInfo"]
        places = [info.get("location"), *info.get("additionalLocations", [])]
        suffix = " (remote)" if info.get("remoteType") == "Remote" else ""
        posting["location"] = "; ".join(p + suffix for p in places if p)
    except Exception:
        log.warning("No detail for %s", posting["url"], exc_info=True)


def fetch_rss(board, fetch):
    root = ET.fromstring(fetch(board["url"]))
    result = []
    for item in root.iter("item"):
        link = item.findtext("link", "")
        result.append(job(item.findtext("guid") or link, item.findtext("title", ""), link))
    for entry in root.iter(f"{ATOM}entry"):
        element = entry.find(f"{ATOM}link")
        link = element.get("href", "") if element is not None else ""
        result.append(job(entry.findtext(f"{ATOM}id") or link, entry.findtext(f"{ATOM}title", ""), link))
    return result


FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "rippling": fetch_rippling,
    "workday": fetch_workday,
    "rss": fetch_rss,
}


def title_matches(title, config):
    exclude = config.get("exclude_title_pattern")
    if exclude and re.search(exclude, title, re.I):
        return False
    return bool(re.search(config["title_pattern"], title, re.I))


def location_matches(location, config):
    # A posting with no location is kept: a false positive is cheaper than a miss.
    if not location:
        return True
    wanted = config.get("location_pattern")
    unwanted = config.get("exclude_location_pattern")
    # Each ";"-separated place is judged alone; one acceptable place is enough.
    return any(
        (not wanted or re.search(wanted, place, re.I))
        and not (unwanted and re.search(unwanted, place, re.I))
        for place in location.split(";")
    )


def collect(config, seen, fetch=http):
    """Return (new matching postings, names of boards that failed)."""
    found, failed, keys = [], [], set(seen)
    for board in config["boards"]:
        name = board["name"]
        try:
            postings = FETCHERS[board["type"]](board, fetch)
        except Exception:
            log.exception("Could not read %s", name)
            failed.append(name)
            continue
        log.info("%s: %d postings", name, len(postings))
        for posting in postings:
            key = f"{board['type']}:{name}:{posting['id']}"
            if key in keys or not title_matches(posting["title"], config):
                continue
            if "detail" in posting:
                resolve_location(posting, fetch)
            if location_matches(posting["location"], config):
                keys.add(key)
                found.append({**posting, "company": name, "key": key})
    return found, failed


def format_matches(found):
    return "\n".join(
        f"- {p['company']} | {p['title']} | {p['location'] or 'location not listed'} | {p['url']}"
        for p in found
    )


def send_email(found):
    message = EmailMessage()
    message["Subject"] = f"{len(found)} new job match(es)"
    message["From"] = os.environ["SMTP_USER"]
    message["To"] = os.environ.get("ALERT_TO") or os.environ["SMTP_USER"]
    message.set_content(format_matches(found))
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587")), timeout=30) as smtp:
        smtp.starttls()
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(message)


TOAST_SCRIPT = r"""
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02')
$text = $xml.GetElementsByTagName('text')
$null = $text.Item(0).AppendChild($xml.CreateTextNode($env:TOAST_TITLE))
$null = $text.Item(1).AppendChild($xml.CreateTextNode($env:TOAST_BODY))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
    [Windows.UI.Notifications.ToastNotification]::new($xml))
"""


def toast(title, body):
    if sys.platform != "win32":
        return
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", TOAST_SCRIPT],
            env={**os.environ, "TOAST_TITLE": title, "TOAST_BODY": body},
            check=True, capture_output=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        log.warning("Desktop notification failed", exc_info=True)


def notify(found, directory):
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with open(directory / "matches.md", "a", encoding="utf-8") as report:
        report.write(f"\n## {stamp}\n\n{format_matches(found)}\n")
    toast(f"{len(found)} new job match(es)", f"{found[0]['company']}: {found[0]['title']}")
    if os.environ.get("SMTP_HOST"):
        send_email(found)


def run(config, directory, dry_run=False, fetch=http, notifier=notify):
    state = directory / "seen.json"
    seen = set(json.loads(state.read_text(encoding="utf-8"))) if state.exists() else set()
    found, failed = collect(config, seen, fetch)
    if found:
        print(format_matches(found))
    print(f"{len(found)} new match(es); {len(failed)} board(s) failed")
    if found and not dry_run:
        # State is saved only after notifying, so a failed alert is retried next run.
        notifier(found, directory)
        temp = state.with_suffix(".tmp")
        temp.write_text(json.dumps(sorted(seen | {p["key"] for p in found})), encoding="utf-8")
        temp.replace(state)
    if failed and not dry_run:
        toast("Job watcher could not read some boards", ", ".join(failed))
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="defaults to config.json, then config.example.json")
    parser.add_argument("--dry-run", action="store_true", help="print matches without alerting or saving state")
    args = parser.parse_args()

    path = args.config or ROOT / "config.json"
    if not args.config and not path.exists():
        path = ROOT / "config.example.json"

    logging.basicConfig(filename=ROOT / "watcher.log", level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s %(levelname)s %(message)s")
    # Job titles can contain characters the Windows console code page lacks.
    if sys.stdout:
        sys.stdout.reconfigure(errors="replace")
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        return run(config, ROOT, args.dry_run)
    except Exception:
        log.exception("Run failed")
        raise


if __name__ == "__main__":
    sys.exit(main())

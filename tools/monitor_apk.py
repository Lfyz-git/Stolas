"""Read-only Alpine monitoring against the latest published Stolas release."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import lock_apk

MARKER = "<!-- stolas-alpine-monitor:v1 -->"
MAINTAINER = "Lfyz-git"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    """The token is sent only to api.github.com; mutating calls are never retried."""
    def __init__(self, repository, token):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
            raise ValueError("Invalid GitHub repository")
        self.base = "https://api.github.com/repos/" + repository
        self.token = token

    def call(self, path, body=None, method=None):
        method = method or ("POST" if body is not None else "GET")
        for attempt in range(3):
            headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            if self.token:
                headers["Authorization"] = "Bearer " + self.token
            request = urllib.request.Request(self.base + path, method=method, headers=headers,
                data=None if body is None else json.dumps(body).encode())
            try:
                with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                retry = error.code in (408, 429, 500, 502, 503, 504)
                error.close()
            except (OSError, ValueError):
                retry = True
            if method != "GET" or not retry or attempt == 2:
                raise ValueError("GitHub API request failed; no APK conclusion") from None
            time.sleep(2 ** attempt)

    def pages(self, path):
        separator = "&" if "?" in path else "?"
        for page in range(1, 101):
            items = self.call(f"{path}{separator}per_page=100&page={page}")
            if not isinstance(items, list):
                raise ValueError("Invalid GitHub list response")
            yield from items
            if len(items) < 100:
                return
        raise ValueError("GitHub pagination limit exceeded")

    def lock(self, sha):
        content = self.call("/contents/config/apk.lock.json?ref=" + sha)
        if content.get("encoding") != "base64":
            raise ValueError("Release APK lock is not readable")
        return json.loads(base64.b64decode(content["content"]))


def baselines(api):
    # Publication time, not main's VERSION or the tag's commit timestamp. Include
    # published prereleases; drafts never describe something users can install.
    releases = [r for r in api.pages("/releases") if not r["draft"] and r.get("published_at")]
    if not releases:
        raise ValueError("No published GitHub Release")
    release = max(releases, key=lambda r: r["published_at"])
    tag = release["tag_name"]
    if not re.fullmatch(r"v?[0-9][a-zA-Z0-9.+_-]*", tag):
        raise ValueError("Unsupported release tag")
    obj = api.call("/git/ref/tags/" + urllib.parse.quote(tag, safe=""))["object"]
    for _ in range(5):
        if obj["type"] == "commit":
            break
        if obj["type"] != "tag":
            raise ValueError("Release tag does not resolve to a commit")
        obj = api.call("/git/tags/" + obj["sha"])["object"]
    else:
        raise ValueError("Too many annotated tags")
    default = api.call("")["default_branch"]
    main_sha = api.call("/commits/" + urllib.parse.quote(default, safe=""))["sha"]
    for sha in (obj["sha"], main_sha):
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Invalid GitHub commit")
    return ({"version": tag, "sha": obj["sha"], "main_sha": main_sha},
            api.lock(obj["sha"]), api.lock(main_sha))


def validate_lock(lock):
    if set(lock["architectures"]) != set(lock_apk.ARCHITECTURES):
        raise ValueError("Both APK architectures are required")
    roots = lock.get("roots", list(lock_apk.LEGACY_ROOT_PACKAGES))
    if not isinstance(roots, list) or not roots or any(not isinstance(r, str) or
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9+_.-]*", r) for r in roots):
        raise ValueError("Invalid APK roots")
    repositories = {}
    for arch, packages in lock["architectures"].items():
        names, repos = set(), set()
        for p in packages:
            if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9+_.-]*", p["name"]) or
                    not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9+_.~-]*", p["version"]) or
                    not re.fullmatch(r"[0-9a-f]{64}", p["sha256"]) or p["name"] in names):
                raise ValueError("Invalid APK lock entry")
            names.add(p["name"])
            parsed = lock_apk.validate_url(p["url"])
            repository = p["url"].rsplit("/", 1)[0]
            if (parsed.netloc != "dl-cdn.alpinelinux.org" or not re.fullmatch(
                    r"/alpine/v[0-9]+\.[0-9]+/main/" + arch, urllib.parse.urlsplit(repository).path)
                    or parsed.path.rsplit("/", 1)[1] != p["name"] + "-" + p["version"] + ".apk"):
                raise ValueError("Unsupported Alpine repository or mismatched APK URL")
            repos.add(repository)
        if len(repos) != 1 or not set(roots).issubset(names):
            raise ValueError("Incomplete or mixed APK lock")
        repositories[arch] = repos.pop()
    return roots, repositories


def pinned_status(package):
    # Require a second independent 404/410 before calling a pin unavailable.
    for attempt in range(2):
        try:
            payload = lock_apk.fetch(package["url"])
            return "sha256_mismatch" if hashlib.sha256(payload).hexdigest() != package["sha256"] else None
        except lock_apk.DownloadError as error:
            if error.status not in (404, 410):
                raise
            if attempt:
                return "http_" + str(error.status)
            time.sleep(1)


def differences(old, new, arch):
    return [{"architecture": arch, "package": name, "old": old.get(name), "new": new.get(name)}
            for name in sorted(old.keys() | new.keys()) if old.get(name) != new.get(name)]


def inspect(release, published, current):
    report = {"status": "check_failed", "release": release, "updates": [], "unreleased": [], "unavailable": []}
    stage = "lock metadata"
    try:
        roots, repositories = validate_lock(published)
        validate_lock(current)
        for arch in lock_apk.ARCHITECTURES:
            stage = "APKINDEX " + arch
            index = lock_apk.resolve_packages(lock_apk.fetch(repositories[arch] + "/APKINDEX.tar.gz"), roots)
            old = {p["name"]: p["version"] for p in published["architectures"][arch]}
            latest = {name: p["V"] for name, p in index.items()}
            report["updates"].extend(differences(old, latest, arch))
            # Compare full pins, so a reviewed URL/hash change also needs a release.
            before = {p["name"]: p for p in published["architectures"][arch]}
            after = {p["name"]: p for p in current["architectures"][arch]}
            for row in differences(before, after, arch):
                report["unreleased"].append(row)
        report["base_changed"] = ({"old": published["base"], "new": current["base"]}
                                  if published["base"] != current["base"] else None)
        current_roots = current.get("roots", list(lock_apk.LEGACY_ROOT_PACKAGES))
        report["roots_changed"] = ({"old": sorted(roots), "new": sorted(current_roots)}
                                   if set(roots) != set(current_roots) else None)
        checked = {}
        for source, lock in (("release", published), ("main", current)):
            for arch, packages in sorted(lock["architectures"].items()):
                for p in packages:
                    key = (p["url"], p["sha256"])
                    if key not in checked:
                        stage = "pinned APK " + arch + "/" + p["name"]
                        checked[key] = pinned_status(p)
                    if checked[key]:
                        report["unavailable"].append({"source": source, "architecture": arch,
                            "package": p["name"], "version": p["version"], "url": p["url"], "reason": checked[key]})
        report["status"] = ("pinned_package_unavailable" if report["unavailable"] else
            "updates_available" if report["updates"] or report["unreleased"] or report["base_changed"] or report["roots_changed"] else "up_to_date")
    except (ValueError, OSError, LookupError, TypeError, AttributeError) as error:
        report["error"] = {"stage": stage, "type": type(error).__name__, "http_status": getattr(error, "status", None)}
    return report


def fingerprint(report):
    material = {k: report[k] for k in ("base_changed", "roots_changed")}
    for key in ("updates", "unreleased", "unavailable"):
        material[key] = sorted(report[key], key=lambda row: json.dumps(row, sort_keys=True))
    material["version"] = report["release"]["version"]
    return hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def render(report):
    release = report.get("release", {})
    lines = [f"Stolas {release.get('version', 'unknown')}: `{report['status']}`", ""]
    if report["status"] == "check_failed":
        return "\n".join(lines + ["Техническая ошибка: проверка не завершена. Обновление APK не подтверждено."])
    lines += ["База: последний опубликованный GitHub Release (включая prerelease).",
              f"Commit релиза: `{release['sha']}`; main: `{release['main_sha']}`.", ""]
    for title, rows in (("Изменения Alpine относительно релиза", report["updates"]),
                        ("Изменения lock в main, ещё не опубликованные", report["unreleased"])):
        if rows:
            lines += ["### " + title, "", "| Архитектура | APK | Релиз | Сейчас |", "| --- | --- | --- | --- |"]
            for r in rows:
                old, new = r["old"], r["new"]
                if isinstance(old, dict) or isinstance(new, dict):
                    old, new = (old or {}).get("version"), (new or {}).get("version")
                    if old == new:
                        new += " (URL/SHA-256 изменён)"
                lines.append(f"| {r['architecture']} | {r['package']} | {old or '—'} | {new or '—'} |")
            lines.append("")
    if report["unavailable"]:
        lines += ["### Недоступные закреплённые APK", ""]
        for r in report["unavailable"]:
            lines.append(f"- {r['source']} / {r['architecture']}: `{r['package']}={r['version']}` — {r['reason']}; {r['url']}")
        lines.append("")
    if report["base_changed"] or report["roots_changed"]:
        lines += ["В main также изменены базовый образ или корневые зависимости.", ""]
    if report["status"] != "up_to_date":
        lines += [f"@{MAINTAINER}, рекомендуется рассмотреть выпуск следующей версии Stolas после проверки зависимостей и CI.",
                  "Это уведомление не обновляет pins, образы или установки и не подтверждает наличие CVE."]
    return "\n".join(lines) + "\n"


def notify(api, report):
    if report["status"] not in ("updates_available", "pinned_package_unavailable"):
        return "none"
    stamp = "<!-- apk-fingerprint:" + fingerprint(report) + " -->"
    issues = [i for i in api.pages("/issues?state=open&creator=github-actions%5Bbot%5D")
              if not i.get("pull_request") and i["user"]["login"] == "github-actions[bot]" and MARKER in (i.get("body") or "")]
    if any(stamp in (i.get("body") or "") for i in issues):
        return "unchanged"
    title = "Alpine APK: " + report["release"]["version"] + (" — закреплённые пакеты недоступны" if report["unavailable"] else " — доступны изменения")
    body = MARKER + "\n" + stamp + "\n\n" + render(report)
    if not issues:
        api.call("/issues", {"title": title, "body": body, "assignees": [MAINTAINER]})
        return "created"
    issue = min(issues, key=lambda i: i["number"])
    path = "/issues/" + str(issue["number"])
    # Comment first: if the subsequent PATCH fails, a retry finds the stamp and
    # does not notify twice. A failed POST is never retried blindly.
    comments = api.pages(path + "/comments")
    if not any(c["user"]["login"] == "github-actions[bot]" and stamp in c["body"] for c in comments):
        api.call(path + "/comments", {"body": stamp + "\n" + render(report)})
    api.call(path, {"title": title, "body": body}, method="PATCH")
    return "updated"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.getenv("GITHUB_REPOSITORY", "Lfyz-git/Stolas"))
    parser.add_argument("--notify", action="store_true", help="create/update the maintainer Issue; default is read-only preview")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)
    report = {"status": "check_failed"}
    try:
        api = GitHub(args.repository, os.getenv("GITHUB_TOKEN", ""))
        report = inspect(*baselines(api))
        report["notification"] = notify(api, report) if args.notify else "preview"
    except (ValueError, OSError, LookupError, TypeError, AttributeError):
        report["status"] = "check_failed"
        report["error"] = "Monitor failed; inspect GitHub access and network availability."
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    print(text, end="")
    if args.report:
        args.report.write_text(text)
    if args.summary:
        args.summary.write_text(render(report))
    return int(report["status"] == "check_failed")


if __name__ == "__main__":
    sys.exit(main())

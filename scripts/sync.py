"""시트 목록 → GitHub 저장소 동기화 배치

하는 일 (행마다)
1. 저장소 ID(O열)가 없으면
   - 같은 이름 저장소가 이미 있으면 그 ID를 시트에 적음 (기존 저장소 채택)
   - 없으면 새 저장소를 만들고 ID를 적음
2. 저장소 ID가 있으면 ID로 저장소를 찾고,
   시트 내용(아이템·분류·저장소 이름·플랫폼·난이도·초기비용·수익방식·설명)이
   지난번과 달라졌으면 저장소 이름·설명을 고침
3. 결과를 시트 O~R열(ID, 해시, 시각, 결과)과 G열(생성), I열(주소)에 적음

외부 라이브러리 없이 파이썬 표준 라이브러리만 사용 (GitHub Actions 무료 실행).
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

# 시트 열 번호 (0부터)
C_PRJ, C_ITEM, C_CAT, C_OWNER, C_NAME, C_CREATED, C_URL = 1, 2, 3, 4, 5, 6, 8
C_PLATFORM, C_LEVEL, C_COST, C_REVENUE, C_DESC = 9, 10, 11, 12, 13
C_ID, C_HASH, C_TIME, C_RESULT = 14, 15, 16, 17
HASH_COLS = [C_ITEM, C_CAT, C_NAME, C_PLATFORM, C_LEVEL, C_COST, C_REVENUE, C_DESC]

GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com")


class RateLimited(Exception):
    """GitHub 생성 한도에 걸려 오늘은 더 진행하지 않음."""


# ---------------------------------------------------------------- HTTP
def http(method: str, url: str, body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {}), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = {"message": raw.decode(errors="replace")[:300]}
        return e.code, payload, dict(e.headers)


class GitHub:
    def __init__(self, token: str, sleep=time.sleep):
        self.h = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "sheet-repo-sync-batch",
        }
        self.sleep = sleep

    def call(self, method: str, path: str, body: dict | None = None):
        for attempt in range(4):
            status, data, hdr = http(method, GITHUB_API + path, body, self.h)
            msg = str(data.get("message", "")).lower() if isinstance(data, dict) else ""
            limited = status == 429 or (status == 403 and ("rate limit" in msg or "abuse" in msg))
            if not limited:
                return status, data
            wait = int(hdr.get("Retry-After") or hdr.get("retry-after") or 60 * (attempt + 1))
            if attempt == 3 or wait > 600:
                raise RateLimited(f"GitHub 한도 초과: {data.get('message')}")
            print(f"  ⏳ GitHub 한도 - {wait}초 기다린 뒤 다시 시도", flush=True)
            self.sleep(wait)
        raise RateLimited("GitHub 한도 초과")

    def me(self):
        return self.call("GET", "/user")

    def by_id(self, repo_id: str):
        return self.call("GET", f"/repositories/{repo_id}")

    def by_name(self, owner: str, name: str):
        return self.call("GET", f"/repos/{owner}/{urllib.parse.quote(name)}")

    def create(self, name: str, description: str, private: bool):
        return self.call("POST", "/user/repos",
                         {"name": name, "description": description, "private": private})

    def update(self, owner: str, current: str, changes: dict):
        return self.call("PATCH", f"/repos/{owner}/{urllib.parse.quote(current)}", changes)


# ---------------------------------------------------------------- 시트(GAS 웹앱)
class Sheet:
    def __init__(self, url: str, token: str):
        self.url, self.token = url, token

    def read(self):
        status, data, _ = http("GET", self.url + "?" + urllib.parse.urlencode({"token": self.token}))
        if status != 200 or not data.get("ok"):
            raise SystemExit(f"시트 읽기 실패: {status} {data.get('error') or data}")
        return data["rows"]

    def write(self, updates: list[dict]):
        if not updates:
            return
        status, data, _ = http("POST", self.url, {"token": self.token, "updates": updates})
        if status != 200 or not data.get("ok"):
            raise SystemExit(f"시트 쓰기 실패: {status} {data.get('error') or data}")


# ---------------------------------------------------------------- 규칙
def cell(values: list, i: int) -> str:
    return str(values[i]).strip() if i < len(values) else ""


def row_hash(values: list) -> str:
    joined = "␟".join(cell(values, i) for i in HASH_COLS)
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def description(values: list) -> str:
    text = f"[{cell(values, C_PRJ)}] {cell(values, C_ITEM)}"
    if cell(values, C_DESC):
        text += f" - {cell(values, C_DESC)}"
    text = " ".join(text.split())  # 줄바꿈·제어문자 제거
    return text[:350]


def owner_of(values: list, default: str) -> str:
    url = cell(values, C_OWNER).rstrip("/")
    if url.startswith("https://github.com/"):
        return url.rsplit("/", 1)[-1] or default
    return default


# ---------------------------------------------------------------- 본체
def run(gh: GitHub, sheet: Sheet, default_owner: str, private: bool, dry_run: bool,
        flush_every: int = 20, now=None):
    now = now or (lambda: datetime.now(KST).strftime("%Y-%m-%d %H:%M"))
    status, me = gh.me()
    if status != 200:
        raise SystemExit(f"GitHub 토큰 확인 실패: {status} {me.get('message')}")
    login = me["login"]
    print(f"GitHub 계정: {login}  (DRY_RUN={dry_run})", flush=True)

    rows = sheet.read()
    pending: list[dict] = []
    stats = {"생성": 0, "기존채택": 0, "변경반영": 0, "변경없음": 0, "건너뜀": 0, "오류": 0}
    report: list[tuple] = []
    seen: dict[str, int] = {}
    stopped = None

    def put(row, col, value):
        pending.append({"row": row, "col": col + 1, "value": value})

    def finish(row, result, kind):
        stats[kind] += 1
        put(row, C_TIME, now())
        put(row, C_RESULT, result)
        report.append((row, kind, result))
        print(f"  행 {row}: {kind} - {result}", flush=True)

    for idx, r in enumerate(rows, 1):
        row, v = r["row"], r["values"]
        name = cell(v, C_NAME)
        if not name or not cell(v, C_PRJ):
            continue
        owner = owner_of(v, default_owner)
        if owner.lower() != login.lower():
            finish(row, f"소유자 {owner}가 토큰 계정 {login}과 달라 건너뜀", "건너뜀")
            continue
        key = name.lower()
        if key in seen:
            finish(row, f"저장소 이름 중복(행 {seen[key]}과 같음) - 이름을 바꿔 주세요", "건너뜀")
            continue
        seen[key] = row

        h, desc, rid = row_hash(v), description(v), cell(v, C_ID)
        print(f"[{idx}/{len(rows)}] {cell(v, C_PRJ)} {name}", flush=True)
        try:
            if not rid:
                st, repo = gh.by_name(owner, name)
                if st == 200:
                    # 이미 있는 저장소는 설명을 덮어쓰지 않고 ID만 기록 (이후 시트가 바뀔 때부터 반영)
                    kind = "기존채택"
                elif st == 404:
                    if stopped:
                        continue
                    kind = "생성"
                    if dry_run:
                        repo = {"id": "(DRY)", "html_url": f"https://github.com/{owner}/{name}"}
                    else:
                        st, repo = gh.create(name, desc, private)
                        if st not in (200, 201):
                            finish(row, f"생성 실패 {st}: {repo.get('message')} {repo.get('errors', '')}", "오류")
                            continue
                        time.sleep(1)  # 연속 생성 속도 조절
                else:
                    finish(row, f"조회 실패 {st}: {repo.get('message')}", "오류")
                    continue
                if not dry_run:
                    put(row, C_ID, str(repo["id"]))
                    put(row, C_HASH, h)
                    put(row, C_CREATED, "생성")
                    put(row, C_URL, repo["html_url"])
                finish(row, f"{kind} {repo['html_url']}", kind)
            else:
                if h == cell(v, C_HASH):
                    stats["변경없음"] += 1
                    continue
                st, repo = gh.by_id(rid)
                if st == 404:
                    finish(row, f"저장소 ID {rid}를 찾을 수 없음(삭제됐거나 권한 없음)", "오류")
                    continue
                if st != 200:
                    finish(row, f"조회 실패 {st}: {repo.get('message')}", "오류")
                    continue
                changes, notes = {}, []
                if repo["name"] != name:
                    changes["name"] = name
                    notes.append(f"이름 {repo['name']}→{name}")
                if (repo.get("description") or "") != desc:
                    changes["description"] = desc
                    notes.append("설명")
                url = repo["html_url"]
                if changes and not dry_run:
                    st, upd = gh.update(repo["owner"]["login"], repo["name"], changes)
                    if st != 200:
                        finish(row, f"수정 실패 {st}: {upd.get('message')}", "오류")
                        continue
                    url = upd["html_url"]
                if not dry_run:
                    put(row, C_HASH, h)
                    put(row, C_URL, url)
                    put(row, C_CREATED, "생성")
                finish(row, "변경 반영: " + (", ".join(notes) or "시트 내용만 바뀜(저장소 영향 없음)"), "변경반영")
        except RateLimited as e:
            stopped = str(e)
            finish(row, f"{e} - 내일 이어서 진행", "오류")

        if len(pending) >= flush_every * 4 and not dry_run:
            sheet.write(pending)
            pending.clear()

    if not dry_run:
        sheet.write(pending)
    return stats, report, stopped


def write_summary(stats, report, stopped, dry_run):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    lines = [f"## 시트 → 저장소 동기화 결과 {'(시험 실행)' if dry_run else ''}", "",
             " | ".join(f"{k} {v}" for k, v in stats.items()), ""]
    if stopped:
        lines += [f"> ⚠️ {stopped} — 남은 생성은 다음 실행에서 이어서 합니다.", ""]
    if report:
        lines += ["| 행 | 구분 | 내용 |", "|---|---|---|"]
        lines += [f"| {r} | {k} | {m.replace('|', '/')} |" for r, k, m in report[:300]]
    text = "\n".join(lines)
    print("\n" + text)
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def main():
    need = ["GH_PAT", "SHEET_WEBAPP_URL", "SHEET_TOKEN"]
    missing = [k for k in need if not os.environ.get(k)]
    if missing:
        raise SystemExit("GitHub Secret이 비어 있습니다: " + ", ".join(missing))
    dry = os.environ.get("DRY_RUN", "false").lower() == "true"
    private = os.environ.get("REPO_PRIVATE", "false").lower() == "true"
    stats, report, stopped = run(
        GitHub(os.environ["GH_PAT"]),
        Sheet(os.environ["SHEET_WEBAPP_URL"], os.environ["SHEET_TOKEN"]),
        os.environ.get("GH_OWNER", "jeong-jihyun"), private, dry)
    write_summary(stats, report, stopped, dry)
    if stats["오류"] and not stopped:
        sys.exit(1)  # 실패한 행이 있으면 Actions에서 빨간불로 알림


if __name__ == "__main__":
    main()

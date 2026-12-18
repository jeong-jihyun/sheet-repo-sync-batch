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

import csv
import hashlib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

# 시트 열 번호 (0부터) - 2026-12 시트 구성
# A 번호 | B 프로젝트 ID | C 아이템 | D 분류 | E 깃 위치 | F 저장소 이름 | G 생성여부 | H 설계서 존재 여부
# I 설계 ai | J 깃 주소 | K Vercel URL | L 플랫폼 | M 난이도 | N 초기비용 | O 수익 방식 | P 설명
C_PRJ, C_ITEM, C_CAT, C_OWNER, C_NAME, C_CREATED, C_URL = 1, 2, 3, 4, 5, 6, 9
C_PLATFORM, C_LEVEL, C_COST, C_REVENUE, C_DESC = 11, 12, 13, 14, 15
C_ID, C_HASH, C_TIME, C_RESULT = 16, 17, 18, 19   # Q~T (시트 웹앱이 있을 때만 시트에 기록)
C_DOCS = 20  # state.json 전용: docs 폴더 상태 (needed/done)
N_COLS = C_DOCS + 1
LAYOUT = 2   # 시트 열 구성이 바뀌면 올린다. 옛 구성으로 만든 해시는 비교에 쓰지 않는다.
REBASE = "__rebase__"  # 옛 구성 해시: 저장소는 건드리지 않고 기준 해시만 새로 잡는다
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
            if status >= 500 and attempt < 3:  # GitHub 서버 일시 오류(502 등)는 잠깐 뒤 다시 시도
                self.sleep(5 * (attempt + 1))
                continue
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

    def put_file(self, owner: str, name: str, path: str, text: str, message: str):
        import base64
        return self.call("PUT", f"/repos/{owner}/{urllib.parse.quote(name)}/contents/{path}",
                         {"message": message, "content": base64.b64encode(text.encode()).decode()})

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


# ---------------------------------------------------------------- 시트(CSV 읽기) + state.json 기록
def read_csv_rows(csv_url: str) -> list[dict]:
    req = urllib.request.Request(csv_url, headers={"User-Agent": "sheet-repo-sync-batch"})
    with urllib.request.urlopen(req, timeout=60) as r:
        text = r.read().decode("utf-8-sig")
    if text.lstrip().startswith("<"):
        raise SystemExit("시트를 CSV로 읽지 못했습니다. 시트 공유가 '링크가 있는 모든 사용자 보기'인지 확인하세요.")
    rows = list(csv.reader(io.StringIO(text)))
    return [{"row": i + 2, "values": (r + [""] * N_COLS)[:N_COLS]} for i, r in enumerate(rows[1:])]


class StateStore:
    """시트 대신(또는 시트와 함께) 프로젝트 ID 기준으로 기록을 state.json에 남긴다.

    - read(): 시트 행을 읽고, 시트에 비어 있는 저장소 ID·해시를 state.json 값으로 채운다
    - write(): state.json에 반영하고, 시트 웹앱(Sheet)이 있으면 시트에도 적는다
    """
    COLS = {C_ID + 1: "id", C_HASH + 1: "hash", C_TIME + 1: "time", C_RESULT + 1: "result",
            C_URL + 1: "url", C_NAME + 1: None, C_DOCS + 1: "docs"}

    def __init__(self, path: str, reader, sheet: Sheet | None = None):
        self.path, self.reader, self.sheet = path, reader, sheet
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except FileNotFoundError:
            self.data = {}
        self.row_key: dict[int, str] = {}

    def read(self):
        rows = self.reader()
        for r in rows:
            v, key = r["values"], cell(r["values"], C_PRJ)
            if not key:
                continue
            self.row_key[r["row"]] = key
            saved = self.data.get(key, {})
            if not cell(v, C_ID) and saved.get("id"):
                v[C_ID] = str(saved["id"])
            v.extend([""] * (C_DOCS + 1 - len(v)))
            docs = saved.get("docs", "")
            if not docs and str(saved.get("result", "")).startswith("생성"):
                docs = "needed"  # 배치가 만든 저장소인데 아직 docs 폴더가 없는 경우
            v[C_DOCS] = docs
            if not cell(v, C_HASH) and saved.get("hash"):
                v[C_HASH] = saved["hash"] if saved.get("layout") == LAYOUT else REBASE
        return rows

    def write(self, updates: list[dict]):
        for u in updates:
            key = self.row_key.get(u["row"])
            field = self.COLS.get(u["col"])
            if key and field:
                self.data.setdefault(key, {})[field] = u["value"]
                if field == "hash":
                    self.data[key]["layout"] = LAYOUT
        if self.sheet:
            self.sheet.write(updates)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(self.data.items())), f, ensure_ascii=False, indent=1)
            f.write("\n")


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
        flush_every: int = 20, now=None, pause_sec: int = 0, max_pauses: int = 0, only=None):
    """pause_sec/max_pauses: 생성 한도에 걸리면 pause_sec초 쉬고 이어서 만들기를 최대 max_pauses번.
    only: 프로젝트 ID 집합. 주면 그 행만 처리한다(나머지는 읽기만)."""
    pauses = 0
    now = now or (lambda: datetime.now(KST).strftime("%Y-%m-%d %H:%M"))
    status, me = gh.me()
    if status != 200:
        raise SystemExit(f"GitHub 토큰 확인 실패: {status} {me.get('message')}")
    login = me["login"]
    print(f"GitHub 계정: {login}  (DRY_RUN={dry_run})", flush=True)

    rows = sheet.read()
    pending: list[dict] = []
    stats = {"생성": 0, "기존채택": 0, "변경반영": 0, "변경없음": 0, "건너뜀": 0, "오류": 0, "docs추가": 0}
    report: list[tuple] = []
    seen: dict[str, int] = {}
    stopped = None

    def put(row, col, value):
        pending.append({"row": row, "col": col + 1, "value": value})

    def with_pause(call):
        """GitHub 생성 한도에 걸리면 pause_sec초 쉬고 다시 (최대 max_pauses번)."""
        nonlocal pauses
        while True:
            try:
                return call()
            except RateLimited:
                if pauses >= max_pauses:
                    raise
                pauses += 1
                print(f"  ⏸ GitHub 생성 한도 - {pause_sec // 60}분 쉬었다가 이어서 합니다 "
                      f"({pauses}/{max_pauses})", flush=True)
                sheet.write(pending)  # 쉬는 동안 지금까지 결과를 먼저 저장
                pending.clear()
                gh.sleep(pause_sec)

    def add_docs(row, owner, repo_name, v):
        put(row, C_DOCS, "needed")  # 중간에 멈춰도 다음 실행에서 다시 시도되도록 먼저 표시
        text = (f"# docs\n\n[{cell(v, C_PRJ)}] {cell(v, C_ITEM)}\n\n"
                f"{cell(v, C_DESC)}\n\n설계 문서·자료를 이 폴더에 넣습니다.\n")
        st, data = with_pause(lambda: gh.put_file(owner, repo_name, "docs/README.md", text,
                                                  "docs 폴더 추가"))
        ok = st in (200, 201) or (st == 422 and "sha" in str(data.get("message", "")))  # 이미 있음
        put(row, C_DOCS, "done" if ok else "needed")
        if ok:
            stats["docs추가"] += 1
        else:
            print(f"  docs 추가 실패 {st}: {data.get('message')} - 다음 실행에서 다시", flush=True)
        time.sleep(1)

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
        if only and cell(v, C_PRJ) not in only:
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
                        st, repo = with_pause(lambda: gh.create(name, desc, private))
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
                    if kind == "생성":
                        add_docs(row, owner, repo["name"], v)
                finish(row, f"{kind} {repo['html_url']}", kind)
            else:
                if cell(v, C_DOCS) == "needed" and not dry_run:
                    st, repo = gh.by_id(rid)
                    if st == 200:
                        add_docs(row, repo["owner"]["login"], repo["name"], v)
                if cell(v, C_HASH) == REBASE:
                    # 시트 열 구성이 바뀌기 전 해시 - 저장소 이름·설명은 그대로 두고 기준만 새로 잡는다
                    if not dry_run:
                        put(row, C_HASH, h)
                    stats["변경없음"] += 1
                    continue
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
    if not os.environ.get("GH_PAT"):
        raise SystemExit("GitHub Secret GH_PAT가 비어 있습니다")
    dry = os.environ.get("DRY_RUN", "false").lower() == "true"
    private = os.environ.get("REPO_PRIVATE", "false").lower() == "true"

    # 시트 웹앱(앱스 스크립트)이 설정돼 있으면 시트 O~R열에도 기록, 없으면 CSV로 읽기만
    webapp = None
    if os.environ.get("SHEET_WEBAPP_URL") and os.environ.get("SHEET_TOKEN"):
        webapp = Sheet(os.environ["SHEET_WEBAPP_URL"], os.environ["SHEET_TOKEN"])
        reader = webapp.read
        print("시트 읽기/기록: 앱스 스크립트 웹앱 + state.json")
    else:
        sheet_id = os.environ.get("SHEET_ID", "1Y8cRcvVHOuH5UUxpsonQGS4oXwR7UDyuxW7yO3SBJn8")
        csv_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv"
        reader = lambda: read_csv_rows(csv_url)  # noqa: E731
        print("시트 읽기: CSV(로그인 없음) / 기록: state.json")
    store = StateStore(os.environ.get("STATE_FILE", "state.json"), reader, webapp)
    only = {x.strip() for x in os.environ.get("ONLY_PRJ", "").split(",") if x.strip()} or None
    if only:
        print(f"이번 실행은 {', '.join(sorted(only))} 행만 처리합니다")

    stats, report, stopped = run(
        GitHub(os.environ["GH_PAT"]), store,
        os.environ.get("GH_OWNER", "jeong-jihyun"), private, dry,
        pause_sec=int(os.environ.get("LIMIT_PAUSE_MIN", "60")) * 60,
        max_pauses=int(os.environ.get("LIMIT_MAX_PAUSES", "4")), only=only)
    write_summary(stats, report, stopped, dry)
    for r, k, m in report:
        if k == "오류":
            print(f"::error::행 {r}: {m}")  # 실패 이유를 Actions 화면(주석)에 남김
    if stats["오류"] and not stopped:
        sys.exit(1)  # 실패한 행이 있으면 Actions에서 빨간불로 알림


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0, 1):
            print(f"::error::{e.code}")  # 토큰·시트 읽기 실패 이유를 Actions 화면(주석)에 남김
        raise

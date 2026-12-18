"""가짜 GitHub·가짜 시트로 배치 동작을 확인하는 시험"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import sync  # noqa: E402


def row(n, prj, item, name, desc="설명", rid="", h="", owner="https://github.com/jeong-jihyun"):
    v = [str(n), prj, item, "분류", owner, name, "", "", "", "", "", "플랫폼", "하", "무료", "패시브", desc,
         rid, h, "", ""]
    return {"row": n + 1, "values": v}


class FakeGitHub:
    def __init__(self, repos, limit_after=None):
        self.repos = {r["id"]: dict(r) for r in repos}
        self.next_id = 9000
        self.created, self.updated = [], []
        self.limit_after = limit_after
        self.sleep = lambda s: None

    def me(self):
        return 200, {"login": "jeong-jihyun"}

    def _find(self, name):
        return next((r for r in self.repos.values() if r["name"].lower() == name.lower()), None)

    def _out(self, r):
        return {**r, "owner": {"login": "jeong-jihyun"},
                "html_url": f"https://github.com/jeong-jihyun/{r['name']}"}

    def by_name(self, owner, name):
        r = self._find(name)
        return (200, self._out(r)) if r else (404, {"message": "Not Found"})

    def by_id(self, rid):
        r = self.repos.get(int(rid))
        return (200, self._out(r)) if r else (404, {"message": "Not Found"})

    def create(self, name, desc, private):
        if self.limit_after is not None and len(self.created) >= self.limit_after:
            raise sync.RateLimited("GitHub 한도 초과: secondary rate limit")
        self.next_id += 1
        self.repos[self.next_id] = {"id": self.next_id, "name": name, "description": desc}
        self.created.append(name)
        return 201, self._out(self.repos[self.next_id])

    def put_file(self, owner, name, path, text, message):
        self.files = getattr(self, "files", [])
        self.files.append((name, path))
        return 201, {}

    def update(self, owner, current, changes):
        r = self._find(current)
        r.update(changes)
        self.updated.append((current, changes))
        return 200, self._out(r)


class FakeSheet:
    def __init__(self, rows):
        self.rows, self.writes = rows, []

    def read(self):
        return self.rows

    def write(self, updates):
        self.writes.extend(updates)

    def value(self, r, col):  # col: 0부터
        vals = [u["value"] for u in self.writes if u["row"] == r and u["col"] == col + 1]
        return vals[-1] if vals else None


@mock.patch("sync.time.sleep", lambda s: None)
class SyncTest(unittest.TestCase):
    def go(self, gh, sheet, dry=False):
        return sync.run(gh, sheet, "jeong-jihyun", False, dry, now=lambda: "2026-11-27 09:17")

    def test_create_new_repo_and_record_id(self):
        gh, sh = FakeGitHub([]), FakeSheet([row(1, "PRJ-0101", "레시피 전자책", "recipe-ebook-store")])
        stats, _, _ = self.go(gh, sh)
        self.assertEqual(gh.created, ["recipe-ebook-store"])
        self.assertEqual(sh.value(2, sync.C_ID), "9001")
        self.assertEqual(sh.value(2, sync.C_CREATED), "생성")
        self.assertEqual(sh.value(2, sync.C_URL), "https://github.com/jeong-jihyun/recipe-ebook-store")
        self.assertTrue(sh.value(2, sync.C_HASH))
        self.assertEqual(stats["생성"], 1)

    def test_adopt_existing_repo_without_overwriting_description(self):
        gh = FakeGitHub([{"id": 55, "name": "goodnotes-digital-planner", "description": "직접 쓴 설명"}])
        sh = FakeSheet([row(1, "PRJ-0001", "굿노트", "goodnotes-digital-planner")])
        stats, _, _ = self.go(gh, sh)
        self.assertEqual(gh.created, [])
        self.assertEqual(gh.updated, [])
        self.assertEqual(gh.repos[55]["description"], "직접 쓴 설명")
        self.assertEqual(sh.value(2, sync.C_ID), "55")
        self.assertEqual(stats["기존채택"], 1)

    def test_unchanged_row_does_nothing(self):
        r = row(1, "PRJ-0001", "굿노트", "planner", rid="55")
        r["values"][sync.C_HASH] = sync.row_hash(r["values"])
        gh = FakeGitHub([{"id": 55, "name": "planner", "description": "x"}])
        sh = FakeSheet([r])
        stats, _, _ = self.go(gh, sh)
        self.assertEqual((gh.created, gh.updated, sh.writes), ([], [], []))
        self.assertEqual(stats["변경없음"], 1)

    def test_changed_description_and_rename_by_id(self):
        old = row(1, "PRJ-0001", "굿노트", "old-name", desc="옛 설명")
        h_old = sync.row_hash(old["values"])
        new = row(1, "PRJ-0001", "굿노트", "new-name", desc="새 설명", rid="55", h=h_old)
        gh = FakeGitHub([{"id": 55, "name": "old-name", "description": "옛"}])
        sh = FakeSheet([new])
        stats, _, _ = self.go(gh, sh)
        self.assertEqual(gh.repos[55]["name"], "new-name")
        self.assertEqual(gh.repos[55]["description"], "[PRJ-0001] 굿노트 - 새 설명")
        self.assertEqual(sh.value(2, sync.C_URL), "https://github.com/jeong-jihyun/new-name")
        self.assertEqual(stats["변경반영"], 1)

    def test_duplicate_name_skipped(self):
        gh = FakeGitHub([])
        sh = FakeSheet([row(1, "PRJ-0200", "a", "freelancer-rate-quote-calculator"),
                        row(2, "PRJ-0300", "b", "freelancer-rate-quote-calculator")])
        stats, _, _ = self.go(gh, sh)
        self.assertEqual(gh.created, ["freelancer-rate-quote-calculator"])
        self.assertIn("중복", sh.value(3, sync.C_RESULT))
        self.assertIsNone(sh.value(3, sync.C_ID))

    def test_deleted_repo_reported(self):
        r = row(1, "PRJ-0001", "a", "gone", rid="77", h="old")
        gh, sh = FakeGitHub([]), FakeSheet([r])
        stats, _, _ = self.go(gh, sh)
        self.assertIn("찾을 수 없음", sh.value(2, sync.C_RESULT))
        self.assertEqual(stats["오류"], 1)

    def test_rate_limit_stops_creation_but_keeps_progress(self):
        gh = FakeGitHub([], limit_after=2)
        sh = FakeSheet([row(i, f"PRJ-{i:04d}", "x", f"repo-{i}") for i in range(1, 6)])
        stats, _, stopped = self.go(gh, sh)
        self.assertEqual(len(gh.created), 2)
        self.assertTrue(stopped)
        self.assertEqual(sh.value(2, sync.C_ID), "9001")  # 앞의 진행은 시트에 남음
        self.assertIsNone(sh.value(6, sync.C_RESULT))     # 뒤 행은 손대지 않음 → 내일 이어서

    def test_rate_limit_pauses_then_finishes_all(self):
        gh = FakeGitHub([], limit_after=2)
        waits = []

        def sleep(s):  # 쉬고 나면 한도가 풀린다고 가정
            waits.append(s)
            gh.limit_after += 2
        gh.sleep = sleep
        sh = FakeSheet([row(i, f"PRJ-{i:04d}", "x", f"repo-{i}") for i in range(1, 6)])
        stats, _, stopped = sync.run(gh, sh, "jeong-jihyun", False, False,
                                     now=lambda: "t", pause_sec=3600, max_pauses=4)
        self.assertEqual(len(gh.created), 5)
        self.assertEqual(waits, [3600, 3600])
        self.assertIsNone(stopped)
        self.assertEqual(sh.value(6, sync.C_ID), "9005")

    def test_server_error_retried(self):
        answers = [(502, {"message": "Server Error"}, {}), (200, {"id": 1}, {})]
        with mock.patch("sync.http", side_effect=lambda *a, **k: answers.pop(0)):
            st, _ = sync.GitHub("t", sleep=lambda s: None).by_name("o", "r")
        self.assertEqual(st, 200)

    def test_dry_run_changes_nothing(self):
        gh, sh = FakeGitHub([]), FakeSheet([row(1, "PRJ-0101", "a", "new-repo")])
        stats, report, _ = self.go(gh, sh, dry=True)
        self.assertEqual((gh.created, sh.writes), ([], []))
        self.assertEqual(stats["생성"], 1)

    def test_blank_and_header_like_rows_ignored(self):
        gh = FakeGitHub([])
        sh = FakeSheet([row(1, "", "", ""), row(2, "PRJ-0002", "a", "")])
        stats, _, _ = self.go(gh, sh)
        self.assertEqual(gh.created, [])

    def test_description_is_clean_and_short(self):
        v = row(1, "PRJ-1", "아이템", "n", desc="줄\n바꿈  " + "가" * 500)["values"]
        d = sync.description(v)
        self.assertNotIn("\n", d)
        self.assertLessEqual(len(d), 350)


@mock.patch("sync.time.sleep", lambda s: None)
class StateStoreTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "state.json")

    def test_first_run_saves_ids_and_second_run_changes_nothing(self):
        rows = lambda: [row(1, "PRJ-0101", "a", "new-repo"),  # noqa: E731
                        row(2, "PRJ-0001", "b", "existing")]
        gh = FakeGitHub([{"id": 55, "name": "existing", "description": "x"}])
        sync.run(gh, sync.StateStore(self.path, rows), "jeong-jihyun", False, False)
        import json
        saved = json.load(open(self.path, encoding="utf-8"))
        self.assertEqual(saved["PRJ-0101"]["id"], "9001")
        self.assertEqual(saved["PRJ-0001"]["id"], "55")

        # 다음 날: 시트는 그대로(O열 비어 있음) → state.json 덕분에 다시 만들지 않음
        stats, _, _ = sync.run(gh, sync.StateStore(self.path, rows), "jeong-jihyun", False, False)
        self.assertEqual(gh.created, ["new-repo"])
        self.assertEqual(stats["변경없음"], 2)

    def test_docs_added_on_create_and_backfilled_for_earlier_created(self):
        import json
        # 예전 실행에서 만든 저장소(결과 '생성 ...', docs 없음)
        json.dump({"PRJ-0001": {"id": "55", "hash": "x", "result": "생성 https://github.com/jeong-jihyun/old"},
                   "PRJ-0002": {"id": "56", "hash": "x", "result": "기존채택 https://github.com/jeong-jihyun/adopted"}},
                  open(self.path, "w", encoding="utf-8"))
        gh = FakeGitHub([{"id": 55, "name": "old", "description": ""},
                         {"id": 56, "name": "adopted", "description": ""}])
        rows = lambda: [row(1, "PRJ-0001", "a", "old"), row(2, "PRJ-0002", "b", "adopted"),  # noqa: E731
                        row(3, "PRJ-0003", "c", "brand-new")]
        stats, _, _ = sync.run(gh, sync.StateStore(self.path, rows), "jeong-jihyun", False, False)
        self.assertEqual(sorted(gh.files), [("brand-new", "docs/README.md"), ("old", "docs/README.md")])
        saved = json.load(open(self.path, encoding="utf-8"))
        self.assertEqual(saved["PRJ-0001"]["docs"], "done")
        self.assertEqual(saved["PRJ-0003"]["docs"], "done")
        self.assertNotIn("docs", saved["PRJ-0002"])  # 원래 있던 저장소는 손대지 않음
        # 다음 실행: 다시 만들지 않음
        gh.files = []
        sync.run(gh, sync.StateStore(self.path, rows), "jeong-jihyun", False, False)
        self.assertEqual(gh.files, [])

    def test_sheet_change_detected_via_state(self):
        gh = FakeGitHub([])
        sync.run(gh, sync.StateStore(self.path, lambda: [row(1, "PRJ-0101", "a", "r1", desc="옛")]),
                 "jeong-jihyun", False, False)
        stats, _, _ = sync.run(gh, sync.StateStore(self.path, lambda: [row(1, "PRJ-0101", "a", "r1", desc="새")]),
                               "jeong-jihyun", False, False)
        self.assertEqual(stats["변경반영"], 1)
        self.assertIn("새", gh.repos[9001]["description"])

    def test_dry_run_does_not_write_state(self):
        gh = FakeGitHub([])
        sync.run(gh, sync.StateStore(self.path, lambda: [row(1, "PRJ-1", "a", "r")]),
                 "jeong-jihyun", False, True)
        self.assertFalse(os.path.exists(self.path))

    def test_csv_parsing_handles_multiline_and_short_rows(self):
        text = "번호,프로젝트 ID,아이템\n1,PRJ-0001,\"두 줄\n설명\"\n2,PRJ-0002\n"
        fake = mock.MagicMock()
        fake.__enter__.return_value.read.return_value = text.encode()
        with mock.patch("sync.urllib.request.urlopen", return_value=fake):
            rows = sync.read_csv_rows("http://x")
        self.assertEqual([r["row"] for r in rows], [2, 3])
        self.assertEqual(rows[0]["values"][2], "두 줄\n설명")
        self.assertEqual(len(rows[1]["values"]), sync.N_COLS)

    def test_csv_login_page_is_reported(self):
        fake = mock.MagicMock()
        fake.__enter__.return_value.read.return_value = b"<html>login</html>"
        with mock.patch("sync.urllib.request.urlopen", return_value=fake):
            with self.assertRaises(SystemExit):
                sync.read_csv_rows("http://x")


class LayoutTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.path = os.path.join(tempfile.mkdtemp(), "state.json")

    def test_old_layout_hash_rebases_without_touching_repo(self):
        import json
        json.dump({"PRJ-0001": {"id": "55", "hash": "oldlayouthash"}}, open(self.path, "w"))
        gh = FakeGitHub([{"id": 55, "name": "old-name", "description": "직접 쓴 설명", "owner": {"login": "jeong-jihyun"},
                          "html_url": "https://github.com/jeong-jihyun/old-name"}])
        stats, _, _ = sync.run(gh, sync.StateStore(self.path, lambda: [row(1, "PRJ-0001", "굿노트", "new-name")]),
                               "jeong-jihyun", False, False)
        self.assertEqual(gh.repos[55]["name"], "old-name")
        self.assertEqual(gh.repos[55]["description"], "직접 쓴 설명")
        self.assertEqual(stats["변경없음"], 1)
        saved = json.load(open(self.path))["PRJ-0001"]
        self.assertEqual(saved["layout"], sync.LAYOUT)
        self.assertNotEqual(saved["hash"], "oldlayouthash")

    def test_only_processes_listed_projects(self):
        gh = FakeGitHub([])
        rows = [row(1, "PRJ-0468", "a", "list-reconcile-tool"), row(2, "PRJ-0001", "b", "other")]
        stats, _, _ = sync.run(gh, sync.StateStore(self.path, lambda: rows), "jeong-jihyun", False, False,
                               only={"PRJ-0468"})
        self.assertEqual(gh.created, ["list-reconcile-tool"])


class RetryTest(unittest.TestCase):
    def test_waits_and_retries_on_secondary_limit(self):
        answers = [(403, {"message": "You have exceeded a secondary rate limit"}, {"Retry-After": "5"}),
                   (201, {"id": 1}, {})]
        waits = []
        with mock.patch("sync.http", side_effect=lambda *a, **k: answers.pop(0)):
            st, data = sync.GitHub("t", sleep=waits.append).create("r", "d", False)
        self.assertEqual((st, waits), (201, [5]))

    def test_gives_up_after_long_wait(self):
        with mock.patch("sync.http", return_value=(429, {"message": "rate limit"}, {"Retry-After": "3600"})):
            with self.assertRaises(sync.RateLimited):
                sync.GitHub("t", sleep=lambda s: None).create("r", "d", False)

    def test_normal_403_is_not_retried(self):
        with mock.patch("sync.http", return_value=(403, {"message": "Resource not accessible"}, {})):
            st, _ = sync.GitHub("t").create("r", "d", False)
        self.assertEqual(st, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)

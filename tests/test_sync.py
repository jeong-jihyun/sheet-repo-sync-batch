"""가짜 GitHub·가짜 시트로 배치 동작을 확인하는 시험"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import sync  # noqa: E402


def row(n, prj, item, name, desc="설명", rid="", h="", owner="https://github.com/jeong-jihyun"):
    v = [str(n), prj, item, "분류", owner, name, "", "", "", "플랫폼", "하", "무료", "패시브", desc,
         rid, h, "", ""]
    return {"row": n + 1, "values": v}


class FakeGitHub:
    def __init__(self, repos, limit_after=None):
        self.repos = {r["id"]: dict(r) for r in repos}
        self.next_id = 9000
        self.created, self.updated = [], []
        self.limit_after = limit_after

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

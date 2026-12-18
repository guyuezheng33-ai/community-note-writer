"""scripts/run_fill.ps1 的控制流（离线）：用假仓库 + 假 python 脚本驱动，不联网、不提交。

假仓库里的 src/ 脚本模拟：
  preflight_dec12.py  → 打印 PASS/FAIL 汇总
  ops/slot_status.py  → 从 sim.json 读窗口与周计数，输出 JSON
  main.py             → 每次调用按 sim.json 的 per_round 增加周计数、占用窗口
  ops/outcome_ledger.py → 打印 ok
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_fill.ps1"

SLOT = r'''
import json, sys
s = json.load(open("sim.json", encoding="utf-8"))
print(json.dumps({"window_limit": 10, "window_used": s["used"], "window_remaining": max(0, 10 - s["used"]),
  "next_slot_utc": "2026-12-16T08:00:00Z", "aoe_week": 1, "week_count": s["week"], "week_target": 35,
  "week_goal": 38, "hours_left_in_week": 50.0, "pace_required_now": 27, "pace_deficit": 27 - s["week"],
  "weeks_met": 0, "halted_today": s.get("halt", False), "lock_present": False, "alerts": []}))
'''
MAIN = r'''
import json, sys
s = json.load(open("sim.json", encoding="utf-8"))
s.setdefault("calls", []).append(sys.argv[1:])
gain = s["per_round"].pop(0) if s["per_round"] else 0
s["week"] += gain; s["used"] += gain
json.dump(s, open("sim.json", "w", encoding="utf-8"))
print("=== RUN SUMMARY ===")
print(f"  submitted: {gain}")
print(s.get("tail", ""))
print("Done.")
sys.exit(s.get("main_exit", 0))
'''
PRE = r'''
import json
s = json.load(open("sim.json", encoding="utf-8"))
print("=== 汇总：PASS=13  FAIL=%d  MANUAL=0 ===" % s.get("pre_fail", 0))
'''
LEDGER = "print('ok')\n"


def _powershell() -> str | None:
    return shutil.which("powershell") or shutil.which("pwsh")


@unittest.skipUnless(sys.platform == "win32" and _powershell(), "Windows PowerShell required")
class TestRunFill(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "src" / "ops").mkdir(parents=True)
        (self.repo / "src" / "offline").mkdir(parents=True)
        (self.repo / "data" / "ops").mkdir(parents=True)
        # 真实仓库里 scripts\run_round_detached.py 负责「无控制台」启动 main.py；
        # 假仓库也要有它，否则跑的是 run_fill.ps1 里的兼容分支，测不到真实路径。
        (self.repo / "scripts").mkdir()
        shutil.copy2(ROOT / "scripts" / "run_round_detached.py",
                     self.repo / "scripts" / "run_round_detached.py")
        (self.repo / ".env").write_text("TEST_MODE=false\nRUN_BUDGET_MINUTES=1\n", encoding="utf-8")
        (self.repo / "src" / "ops" / "slot_status.py").write_text(SLOT, encoding="utf-8")
        (self.repo / "src" / "ops" / "outcome_ledger.py").write_text(LEDGER, encoding="utf-8")
        (self.repo / "src" / "main.py").write_text(MAIN, encoding="utf-8")
        (self.repo / "src" / "offline" / "preflight_dec12.py").write_text(PRE, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def sim(self, **kw):
        base = {"used": 0, "week": 20, "per_round": [], "halt": False}
        base.update(kw)
        (self.repo / "sim.json").write_text(json.dumps(base), encoding="utf-8")

    def read_sim(self):
        return json.loads((self.repo / "sim.json").read_text(encoding="utf-8"))

    def run_fill(self, *extra):
        cmd = [_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
               "-RepoRoot", str(self.repo), "-PythonExe", sys.executable, *extra]
        env = dict(os.environ)
        return subprocess.run(cmd, cwd=self.repo, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=180, env=env, check=False)

    def test_window_full_does_not_call_main(self):
        self.sim(used=10)
        r = self.run_fill()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("window full", r.stdout)
        self.assertNotIn("calls", self.read_sim())

    def test_rounds_until_window_full(self):
        self.sim(used=4, per_round=[3, 3, 3])
        r = self.run_fill()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.read_sim()
        self.assertEqual(len(s["calls"]), 2)              # 4→7→10，第二轮后窗口满
        self.assertEqual(s["week"], 26)
        first = s["calls"][0]
        self.assertIn("--num-posts", first)
        self.assertNotIn("--dry-run", first)
        self.assertNotIn("--resume-after-halt", " ".join(first))
        summary = (self.repo / "data" / "ops" / "fill_logs" / "fill_summary.jsonl").read_text(encoding="utf-8-sig")
        self.assertIn('"week_count":26', summary.replace(" ", ""))

    def test_no_progress_stops(self):
        self.sim(used=0, per_round=[0, 5])
        r = self.run_fill()
        self.assertIn("no progress", r.stdout)
        self.assertEqual(len(self.read_sim()["calls"]), 1)

    def test_halt_today_stops_before_main(self):
        self.sim(used=0, halt=True)
        r = self.run_fill()
        self.assertIn("halt", r.stdout.lower())
        self.assertNotIn("calls", self.read_sim())

    def test_preflight_fail_exits_3(self):
        self.sim(used=0, pre_fail=1)
        r = self.run_fill()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertNotIn("calls", self.read_sim())

    def test_test_mode_true_exits_2(self):
        (self.repo / ".env").write_text("TEST_MODE=true\n", encoding="utf-8")
        self.sim(used=0)
        r = self.run_fill()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_server_halt_in_output_stops(self):
        self.sim(used=0, per_round=[1, 1], tail="HALT auth: server returned 403 on submit.")
        r = self.run_fill()
        self.assertEqual(len(self.read_sim()["calls"]), 1)
        self.assertIn("HALT", r.stdout)

    def test_dry_run_passes_flag_and_single_round(self):
        self.sim(used=10, per_round=[0])
        r = self.run_fill("-DryRun")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.read_sim()
        self.assertEqual(len(s["calls"]), 1)
        self.assertIn("--dry-run", s["calls"][0])

    # —— 2026-12-18 死锁自愈（run_fill.ps1 第 0 步）——
    def test_dead_pid_lock_is_reaped(self):
        """被强杀留下的锁（pid 已死）必须在预检前被删掉，否则整点轮次永久空转。"""
        self.sim(used=10)
        lock = self.repo / "data" / "ops" / "state.json.lock"
        lock.write_text("pid=999999 utc=2026-12-18T09:00:00Z", encoding="utf-8")
        r = self.run_fill()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("REAP", r.stdout)
        self.assertIn("not running", r.stdout)
        self.assertFalse(lock.exists())
        self.assertIn("window full", r.stdout)

    def test_live_python_lock_is_kept(self):
        """真的在跑的 python 持有锁时绝不能被删，否则同一时刻会有两个 main.py 抢额度。"""
        self.sim(used=10)
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            lock = self.repo / "data" / "ops" / "state.json.lock"
            lock.write_text("pid=%d utc=2026-12-18T09:00:00Z" % sleeper.pid, encoding="utf-8")
            r = self.run_fill()
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertNotIn("REAP", r.stdout)
            self.assertTrue(lock.exists(), "活进程持有的锁被误删")
        finally:
            sleeper.kill()
            sleeper.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()

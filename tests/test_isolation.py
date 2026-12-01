"""의존성 격리 테스트 — 별도 프로세스에서 anthropic / python-dotenv 를 차단하고 확인한다.

차단은 sys.modules[name] = None 으로 하므로 패키지가 설치돼 있어도, 없어도 같은 결과다.
월간(보호) 경로 collect.py / main.py 는 anthropic 이 필요하며, 이는 의도된 제약으로 별도 검증한다.
"""

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PRELUDE = """
import sys
for _m in {blocked!r}:
    sys.modules[_m] = None
sys.path.insert(0, {root!r})
"""

FREE_PATH = ("dates", "content_quality", "backends", "backends.anthropic_backend", "collect_insight",
             "collect_lifestyle", "run_insight", "run_lifestyle")


def run(code, blocked, env_extra=None, drop=()):
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(env_extra or {})
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-c", PRELUDE.format(blocked=tuple(blocked), root=str(ROOT)) + code],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, cwd=str(ROOT), timeout=120,
    )


BLOCK_SETS = (("anthropic",), ("anthropic", "dotenv"))


class FreePathWithoutOptionalPackagesTests(unittest.TestCase):
    def test_free_path_modules_import_without_sdk_or_dotenv(self):
        code = "import " + ", ".join(FREE_PATH) + "\nassert 'collect' not in sys.modules\nprint('IMPORT_OK')"
        for blocked in BLOCK_SETS:
            with self.subTest(blocked=blocked):
                r = run(code, blocked)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("IMPORT_OK", r.stdout)

    def test_adapter_import_does_not_import_sdk(self):
        r = run("import backends.anthropic_backend\nprint('anthropic' in sys.modules and sys.modules['anthropic'] is not None)", ())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "False")

    def test_unset_backend_is_skipped_exit_0_even_without_packages(self):
        code = "import run_insight, run_lifestyle\nprint(run_insight.main()); print(run_lifestyle.main())"
        for blocked in BLOCK_SETS:
            with self.subTest(blocked=blocked):
                r = run(code, blocked, drop=("AI_BACKEND",))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.count("STATUS=SKIPPED"), 2)
                self.assertIn("DATA_CHANGED=false", r.stdout)

    def test_anthropic_backend_is_blocked_by_policy_before_sdk_check_exit_1(self):
        # AI 정책이 SDK 설치 여부 확인보다 먼저다: SDK 유무와 관계없이 같은 BLOCKED 결과.
        for module in ("run_insight", "run_lifestyle"):
            code = f"import {module}\nraise SystemExit({module}.main())"
            for blocked in BLOCK_SETS:
                with self.subTest(module=module, blocked=blocked):
                    r = run(code, blocked, env_extra={"AI_BACKEND": "anthropic", "ANTHROPIC_API_KEY": "dummy"})
                    self.assertEqual(r.returncode, 1, r.stderr)
                    self.assertIn("STATUS=BLOCKED", r.stdout)
                    self.assertIn("DATA_CHANGED=false", r.stdout)
                    self.assertIn("EXIT_CODE=1", r.stdout)
                    self.assertIn("(calls_blocked)", r.stdout)
                    self.assertNotIn("SDK is not installed", r.stdout)
                    self.assertNotIn("dummy", r.stdout + r.stderr)

    def test_blocked_run_never_imports_sdk_collect_or_dotenv(self):
        code = (
            "import run_insight\n"
            "rc = run_insight.main()\n"
            "print('RC', rc)\n"
            "print('LOADED', [m for m in ('anthropic', 'collect', 'dotenv') if sys.modules.get(m) is not None])\n"
        )
        r = run(code, (), env_extra={"AI_BACKEND": "anthropic", "ANTHROPIC_API_KEY": "dummy"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("RC 1", r.stdout)
        self.assertIn("LOADED []", r.stdout)
        self.assertNotIn("dummy", r.stdout + r.stderr)

    def test_dotenv_value_cannot_enable_backend(self):
        # AI_BACKEND가 프로세스 환경에 없으면(.env에만 있어도) 읽지 않으므로 SKIPPED/exit 0이다.
        code = "import run_insight\nraise SystemExit(run_insight.main())"
        for blocked in BLOCK_SETS:
            with self.subTest(blocked=blocked):
                r = run(code, blocked, drop=("AI_BACKEND",))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("STATUS=SKIPPED", r.stdout)

    def test_monthly_path_imports_without_sdk_and_is_blocked_before_any_sdk_use(self):
        # collect.py(월간)는 SDK를 호출 지점에서만 임포트한다: 임포트는 SDK 없이 성공하고,
        # 실제 사용은 AI 정책 가드(schema v1에서는 항상 차단)가 SDK 임포트보다 먼저 막는다.
        code = (
            "import collect\n"
            "from dates import get_previous_month_period\n"
            "from ai_policy import AiCallBlocked\n"
            "try:\n    collect.collect(get_previous_month_period())\n"
            "except AiCallBlocked as e:\n    print('BLOCKED', e.code)\n"
            "print('LOADED', sys.modules.get('anthropic') is not None)\n"
        )
        for blocked in BLOCK_SETS:
            with self.subTest(blocked=blocked):
                r = run(code, blocked, env_extra={"ANTHROPIC_API_KEY": "dummy"})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("BLOCKED calls_blocked", r.stdout)
                self.assertIn("LOADED False", r.stdout)
                self.assertNotIn("dummy", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()

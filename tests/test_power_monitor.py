#!/usr/bin/env python3
"""Unit tests for img-config/power_monitor.sh using stubbed libgpiod/systemd commands."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "img-config" / "power_monitor.sh"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_pid_dead(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_alive(pid)


class PowerMonitorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bindir = self.root / "bin"
        self.state = self.root / "state"
        self.bindir.mkdir()
        self.state.mkdir()

        # Minimal stubs shared by all tests (avoid touching root, journald, or host gpioset).
        _write_exe(self.bindir / "id", "#!/usr/bin/env bash\necho 0\n")
        _write_exe(self.bindir / "systemd-cat", "#!/usr/bin/env bash\ncat >/dev/null\n")
        _write_exe(self.bindir / "gpioinfo", "#!/usr/bin/env bash\necho 'gpioinfo (libgpiod) v2.1'\n")
        _write_exe(self.bindir / "gpioset", "#!/usr/bin/env bash\nexit 0\n")
        _write_exe(self.bindir / "pgrep", "#!/usr/bin/env bash\nexit 1\n")
        _write_exe(
            self.bindir / "systemctl",
            f"#!/usr/bin/env bash\necho \"$*\" >> {str(self.state / 'systemctl.log')!r}\n",
        )

    def tearDown(self) -> None:
        for pidfile in self.state.glob("*.pid"):
            for line in pidfile.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.isdigit():
                    try:
                        os.kill(int(line), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        self._tmp.cleanup()

    def _run_monitor(
        self,
        extra_env: dict[str, str] | None = None,
        timeout: float = 8.0,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bindir}:{env.get('PATH', '')}"
        env["VERIFY_SAMPLES"] = "3"
        env["VERIFY_INTERVAL_MS"] = "10"
        env["GLITCH_BACKOFF_MAX"] = "1"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _systemctl_calls(self) -> list[str]:
        log = self.state / "systemctl.log"
        if not log.exists():
            return []
        return [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_v2_arming_race_with_pwrgood_does_not_block(self) -> None:
        """If PWRLOSS catches an edge during startup while WATCH_PWRGOOD=true,
        wait_any_event returns immediately and stop_monitors kills the sibling."""
        count_file = self.state / "gpioget.count"
        pwrgood_pid = self.state / "pwrgood.pid"
        sibling_alive = self.state / "sibling_alive_during_verify"

        _write_exe(
            self.bindir / "gpioget",
            f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--help" ]]; then
  echo "  -c, --chip <chip>"
  exit 0
fi
n=0
[[ -f {str(count_file)!r} ]] && n=$(cat {str(count_file)!r})
n=$((n + 1))
echo "$n" > {str(count_file)!r}
if [[ "$n" -le 2 ]]; then
  echo '"10"=inactive "19"=active'
else
  if [[ -f {str(pwrgood_pid)!r} ]]; then
    pid=$(cat {str(pwrgood_pid)!r})
    if kill -0 "$pid" 2>/dev/null; then
      echo "$pid" > {str(sibling_alive)!r}
    fi
  fi
  echo '"10"=active "19"=active'
fi
""",
        )
        _write_exe(
            self.bindir / "gpiomon",
            f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--help" ]]; then
  echo "  --debounce-period <period>"
  exit 0
fi
for arg in "$@"; do last="$arg"; done
if [[ "$last" == "10" ]]; then
  exit 0
fi
echo "$$" > {str(pwrgood_pid)!r}
exec sleep 30
""",
        )

        res = self._run_monitor({"WATCH_PWRGOOD": "true"}, timeout=5.0)
        self.assertIn("Using libgpiod v2 tool syntax", res.stderr)
        self.assertIn("already captured an edge during arming", res.stderr)
        self.assertNotIn("no such job", res.stderr.lower())
        self.assertNotIn("not a child", res.stderr.lower())
        self.assertEqual(self._systemctl_calls(), ["poweroff"])
        self.assertTrue(pwrgood_pid.exists(), "PWRGOOD monitor should have started")
        self.assertFalse(
            sibling_alive.exists(),
            "PWRGOOD monitor was still alive when verify_loss called gpioget",
        )
        pid = int(pwrgood_pid.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_pid_dead(pid), f"Sibling PWRGOOD pid {pid} was left running")

    def test_v2_arming_race_default_pwrloss_only(self) -> None:
        """With WATCH_PWRGOOD=false, an early PWRLOSS exit 0 during startup skips
        wait -n (avoiding 'no such job' / rc=127 noise) and verifies immediately."""
        count_file = self.state / "gpioget.count"

        _write_exe(
            self.bindir / "gpioget",
            f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--help" ]]; then
  echo "  -c, --chip <chip>"
  exit 0
fi
n=0
[[ -f {str(count_file)!r} ]] && n=$(cat {str(count_file)!r})
n=$((n + 1))
echo "$n" > {str(count_file)!r}
if [[ "$n" -le 2 ]]; then
  echo '"10"=inactive "19"=active'
else
  echo '"10"=active "19"=active'
fi
""",
        )
        _write_exe(
            self.bindir / "gpiomon",
            """#!/usr/bin/env bash
if [[ "${1:-}" == "--help" ]]; then
  echo "  --debounce-period <period>"
  exit 0
fi
exit 0
""",
        )

        res = self._run_monitor({"WATCH_PWRGOOD": "false"}, timeout=5.0)
        self.assertIn("already captured an edge during arming", res.stderr)
        self.assertNotIn("no such job", res.stderr.lower())
        self.assertNotIn("not a child", res.stderr.lower())
        self.assertNotIn("unbound variable", res.stderr.lower())
        self.assertEqual(self._systemctl_calls(), ["poweroff"])

    def test_v2_early_event_flag_resets_after_glitch(self) -> None:
        """After an early-event glitch, re-arming resets EARLY_EVENT so the next
        iteration waits normally for a monitor event."""
        get_count = self.state / "gpioget.count"
        pl_count = self.state / "pl_mon.count"
        second_arm = self.state / "second_arm_completed"
        pwrgood_pid = self.state / "pwrgood.pid"

        _write_exe(
            self.bindir / "gpioget",
            f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--help" ]]; then
  echo "  -c, --chip <chip>"
  exit 0
fi
n=0
[[ -f {str(get_count)!r} ]] && n=$(cat {str(get_count)!r})
n=$((n + 1))
echo "$n" > {str(get_count)!r}
# Calls 1-2: initial + pre-arm 1. Calls 3-5: verify_loss 1 (glitch -> normal).
# Call 6: pre-arm 2 (normal). Calls 7+: verify_loss 2 (real loss).
if [[ "$n" -le 6 ]]; then
  echo '"10"=inactive "19"=active'
else
  echo '"10"=active "19"=active'
fi
""",
        )
        _write_exe(
            self.bindir / "gpiomon",
            f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--help" ]]; then
  echo "  --debounce-period <period>"
  exit 0
fi
for arg in "$@"; do last="$arg"; done
if [[ "$last" == "10" ]]; then
  c=0
  [[ -f {str(pl_count)!r} ]] && c=$(cat {str(pl_count)!r})
  c=$((c + 1))
  echo "$c" > {str(pl_count)!r}
  if [[ "$c" -eq 1 ]]; then
    exit 0
  fi
  sleep 0.3
  echo "ok" > {str(second_arm)!r}
  exit 0
fi
echo "$$" >> {str(pwrgood_pid)!r}
exec sleep 30
""",
        )

        res = self._run_monitor({"WATCH_PWRGOOD": "true"}, timeout=8.0)
        self.assertIn("Glitch detected and ignored. Re-arming monitors.", res.stderr)
        self.assertIn("Monitors started:", res.stderr)
        self.assertTrue(
            second_arm.exists(),
            "Second iteration did not wait for the re-armed monitor (stale EARLY_EVENT?)",
        )
        self.assertEqual(self._systemctl_calls(), ["poweroff"])
        for line in pwrgood_pid.read_text(encoding="utf-8").splitlines():
            if line.strip().isdigit():
                self.assertTrue(_wait_pid_dead(int(line.strip())))

    def test_v2_monitor_failure_kills_sibling_and_exits_nonzero(self) -> None:
        """If a v2 monitor exits non-zero during startup, the script dies and
        cleanup terminates any still-running sibling monitor."""
        pwrgood_pid = self.state / "pwrgood.pid"

        _write_exe(
            self.bindir / "gpioget",
            """#!/usr/bin/env bash
if [[ "${1:-}" == "--help" ]]; then
  echo "  -c, --chip <chip>"
  exit 0
fi
echo '"10"=inactive "19"=active'
""",
        )
        _write_exe(
            self.bindir / "gpiomon",
            f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--help" ]]; then
  echo "  --debounce-period <period>"
  exit 0
fi
for arg in "$@"; do last="$arg"; done
if [[ "$last" == "10" ]]; then
  exit 2
fi
echo "$$" > {str(pwrgood_pid)!r}
exec sleep 30
""",
        )

        res = self._run_monitor({"WATCH_PWRGOOD": "true"}, timeout=5.0)
        self.assertEqual(res.returncode, 1)
        self.assertIn("Failed to start v2 monitors", res.stderr)
        self.assertIn("exited 2", res.stderr)
        self.assertEqual(self._systemctl_calls(), [])
        self.assertTrue(pwrgood_pid.exists())
        pid = int(pwrgood_pid.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_pid_dead(pid), f"Sibling PWRGOOD pid {pid} was orphaned on failure")

    def test_abnormal_initial_state_exits_cleanly_without_monitors(self) -> None:
        """When no line can be watched at startup, exit 0 cleanly without arming."""
        mon_log = self.state / "gpiomon.log"

        _write_exe(
            self.bindir / "gpioget",
            """#!/usr/bin/env bash
if [[ "${1:-}" == "--help" ]]; then
  echo "  -c, --chip <chip>"
  exit 0
fi
echo '"10"=active "19"=active'
""",
        )
        _write_exe(
            self.bindir / "gpiomon",
            f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--help" ]]; then
  echo "  --debounce-period <period>"
  exit 0
fi
echo "$*" >> {str(mon_log)!r}
exit 0
""",
        )

        res = self._run_monitor({"WATCH_PWRGOOD": "false"}, timeout=5.0)
        self.assertEqual(res.returncode, 0)
        self.assertIn("Ignoring PWRLOSS", res.stderr)
        self.assertIn("Exiting cleanly.", res.stderr)
        self.assertFalse(mon_log.exists(), "gpiomon should not be launched when no line is watchable")
        self.assertEqual(self._systemctl_calls(), [])

    def test_pl_ok_false_only_watches_pwrgood_v2_and_v1(self) -> None:
        """When PWRLOSS is abnormal at startup but PWRGOOD is healthy and watched,
        only PWRGOOD is armed in both libgpiod v2 and v1 modes."""
        for use_v2 in (True, False):
            with self.subTest(use_v2=use_v2):
                mon_log = self.state / f"gpiomon_{use_v2}.log"
                get_count = self.state / f"gpioget_{use_v2}.count"
                sys_log = self.state / "systemctl.log"
                if sys_log.exists():
                    sys_log.unlink()

                help_out = "  -c, --chip <chip>" if use_v2 else "Usage: gpioget <chip> <offset>"
                normal_pg = '"10"=active "19"=active' if use_v2 else "1 1"
                loss_pg = '"10"=active "19"=inactive' if use_v2 else "1 0"

                _write_exe(
                    self.bindir / "gpioget",
                    f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--help" ]]; then
  echo {help_out!r}
  exit 0
fi
n=0
[[ -f {str(get_count)!r} ]] && n=$(cat {str(get_count)!r})
n=$((n + 1))
echo "$n" > {str(get_count)!r}
if [[ "$n" -le 2 ]]; then
  echo {normal_pg!r}
else
  echo {loss_pg!r}
fi
""",
                )
                _write_exe(
                    self.bindir / "gpiomon",
                    f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--help" ]]; then
  echo "  --debounce-period <period>"
  exit 0
fi
echo "$*" >> {str(mon_log)!r}
sleep 0.2
exit 0
""",
                )

                res = self._run_monitor({"WATCH_PWRGOOD": "true"}, timeout=5.0)
                expected_syntax = "v2" if use_v2 else "v1"
                self.assertIn(f"Using libgpiod {expected_syntax} tool syntax", res.stderr)
                self.assertIn("Ignoring PWRLOSS", res.stderr)
                self.assertEqual(self._systemctl_calls(), ["poweroff"])
                calls = mon_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(calls), 1)
                self.assertIn("19", calls[0])
                self.assertNotIn("10", calls[0])


if __name__ == "__main__":
    unittest.main()

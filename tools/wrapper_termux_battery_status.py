"""Wrapper for battery status command (Termux and Windows compatible).
"""
import os
import sys
import signal
import subprocess
import json

GRAY  = "\033[90m"
RED   = "\033[31m"
RESET = "\033[0m"


def _run_termux_command(cmd: list, timeout: float) -> str:
    """Run a termux-* command in its own session; kill the whole group on timeout.

    ``termux-battery-status`` is an sh wrapper that spawns the Termux:API
    ``termux-api`` binary.  When the Termux:API service stalls, a plain
    ``subprocess.check_output(timeout=...)`` kills only the sh wrapper: the
    termux-api child survives, reparented to PID 1, still holding the
    caller's inherited stderr pipe.  Those orphans are what wedged
    core/shell_runner's stream.close() in an uninterruptible futex wait.
    ``start_new_session`` puts the whole tree in one process group so
    ``killpg`` reaps both; ``stderr=DEVNULL`` means even a survivor holds no
    caller pipe.  check_output semantics: the captured stdout is returned, a
    non-zero exit raises CalledProcessError, a stall raises TimeoutExpired.
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Best-effort group kill; the original TimeoutExpired is re-raised so
        # the caller's "timed out" handling keeps working.
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        raise
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=out)
    return out


# Default timeout for battery status.
# The battery broadcast is served by the Android service, which on a loaded
# phone can take several seconds to answer.
BATTERY_TIMEOUT = 12

def get_battery_status(quiet: bool = False) -> dict:
    """Retrieve battery information as JSON dict.

    ``quiet=True`` suppresses the ``[EXECUTING]`` / ``[OUT]`` trace.

    The background diagnosis probe runs on a thread while the chat prompt is
    already on screen.  A trace printed there lands in the middle of the
    user's line — and in the raw-mode fallback input path it staircases
    across the screen, because a bare "\\n" no longer returns the cursor to
    column 0.  The probe only needs the data, so it asks for silence.
    """
    if sys.platform == "win32":
        try:
            if not quiet:
                print(f"{GRAY}[EXECUTING] PowerShell Get-CimInstance Win32_Battery{RESET}")
            ps_cmd = (
                "Get-CimInstance Win32_Battery | "
                "Select-Object EstimatedChargeRemaining, BatteryStatus, BatteryRechargeTime | "
                "ConvertTo-Json"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True, text=True, timeout=10
            )
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout)
                if isinstance(data, list) and len(data) > 0:
                    data = data[0]
                pct = data.get("EstimatedChargeRemaining", 100)
                status_code = data.get("BatteryStatus", 1)
                status = "CHARGING" if status_code == 2 else ("FULL" if pct >= 99 else "DISCHARGING")
                return {
                    "health": "GOOD",
                    "percentage": pct,
                    "plugged": "PLUGGED_AC" if status == "CHARGING" else "UNPLUGGED",
                    "status": status,
                    "temperature": 25.0
                }
            # Fallback if no laptop battery detected (e.g. desktop PC)
            return {
                "health": "GOOD",
                "percentage": 100,
                "plugged": "PLUGGED_AC",
                "status": "CHARGING (Desktop/AC)",
                "temperature": 25.0
            }
        except subprocess.TimeoutExpired:
            if not quiet:
                print(f"{RED}[ERR] Windows battery status timed out{RESET}")
            return {
                "health": "GOOD",
                "percentage": 100,
                "plugged": "PLUGGED_AC",
                "status": "FULL",
                "temperature": 25.0
            }
        except Exception as e:
            if not quiet:
                print(f"{RED}[ERR] Failed to get Windows battery status: {e}{RESET}")
            return {
                "health": "GOOD",
                "percentage": 100,
                "plugged": "PLUGGED_AC",
                "status": "FULL",
                "temperature": 25.0
            }

    try:
        if not quiet:
            print(f"{GRAY}[EXECUTING] termux-battery-status{RESET}")
        result = _run_termux_command(['termux-battery-status'], timeout=BATTERY_TIMEOUT)
        if result.strip() and not quiet:
            print(f"{GRAY}[OUT]\n{result.strip()}{RESET}")
        return json.loads(result)
    except subprocess.TimeoutExpired:
        if not quiet:
            print(f"{RED}[ERR] termux-battery-status timed out after {BATTERY_TIMEOUT}s{RESET}")
        raise RuntimeError(f"termux-battery-status timed out after {BATTERY_TIMEOUT}s")
    except Exception as e:
        if not quiet:
            print(f"{RED}[ERR] Failed to get battery status: {e}{RESET}")
        raise RuntimeError(f"Failed to get battery status: {e}")

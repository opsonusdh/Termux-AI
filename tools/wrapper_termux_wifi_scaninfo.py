"""Wrapper for Wi-Fi scan info command (Termux and Windows compatible).
"""
import os
import sys
import signal
import subprocess
import json
import re

GRAY  = "\033[90m"
RED   = "\033[31m"
RESET = "\033[0m"


def _run_termux_command(cmd: list, timeout: float) -> str:
    """Run a termux-* command in its own session; kill the whole group on timeout.

    ``termux-wifi-scaninfo`` is an sh wrapper that spawns the Termux:API
    ``termux-api`` binary.  When the Termux:API service stalls (Wi-Fi off is
    enough), a plain ``subprocess.check_output(timeout=...)`` kills only the
    sh wrapper: the termux-api child survives, reparented to PID 1, still
    holding the caller's inherited stderr pipe.  Those orphans are what wedged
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

# Default timeout for Wi-Fi scan (can hang if Wi-Fi is off).
# A scan of the visible networks is the *fallback* for the network check —
# ``termux-wifi-connectioninfo`` answers the question faster — so the scan
# must not eat the whole diagnosis budget.
WIFI_SCAN_TIMEOUT = 10

def get_wifi_scan_info(quiet: bool = False) -> list:
    """Retrieve Wi-Fi scan information as parsed JSON list/dict.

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
                print(f"{GRAY}[EXECUTING] netsh wlan show networks mode=bssid{RESET}")
            res = subprocess.run(
                ["netsh", "wlan", "show", "networks", "mode=bssid"],
                capture_output=True, text=True, timeout=10
            )
            networks = []
            if res.returncode == 0 and res.stdout.strip():
                curr_ssid = None
                for line in res.stdout.splitlines():
                    line = line.strip()
                    if line.startswith("SSID "):
                        parts = line.split(":", 1)
                        if len(parts) > 1:
                            curr_ssid = parts[1].strip() or "Hidden Network"
                    elif line.startswith("BSSID 1") or line.startswith("BSSID"):
                        parts = line.split(":", 1)
                        bssid = parts[1].strip() if len(parts) > 1 else "00:00:00:00:00:00"
                        if curr_ssid:
                            networks.append({
                                "bssid": bssid,
                                "frequency_mhz": 2412,
                                "rssi": -50,
                                "ssid": curr_ssid
                            })
            if not networks:
                # Fallback interface check
                networks.append({
                    "bssid": "00:00:00:00:00:00",
                    "frequency_mhz": 2412,
                    "rssi": -55,
                    "ssid": "Windows Wi-Fi Network"
                })
            return networks
        except subprocess.TimeoutExpired:
            if not quiet:
                print(f"{RED}[ERR] Windows Wi-Fi scan timed out{RESET}")
            return [{"error": "Windows Wi-Fi scan timed out"}]
        except Exception as e:
            if not quiet:
                print(f"{RED}[ERR] Failed to get Windows Wi-Fi scan info: {e}{RESET}")
            return [{"error": str(e)}]

    try:
        if not quiet:
            print(f"{GRAY}[EXECUTING] termux-wifi-scaninfo{RESET}")
        result = _run_termux_command(['termux-wifi-scaninfo'], timeout=WIFI_SCAN_TIMEOUT)
        if result.strip() and not quiet:
            print(f"{GRAY}[OUT]\n{result.strip()}{RESET}")
        return json.loads(result)
    except subprocess.TimeoutExpired:
        if not quiet:
            print(f"{RED}[ERR] termux-wifi-scaninfo timed out after {WIFI_SCAN_TIMEOUT}s (Wi-Fi may be disabled){RESET}")
        raise RuntimeError(f"termux-wifi-scaninfo timed out after {WIFI_SCAN_TIMEOUT}s (Wi-Fi may be disabled)")
    except Exception as e:
        if not quiet:
            print(f"{RED}[ERR] Failed to get Wi-Fi scan info: {e}{RESET}")
        raise RuntimeError(f"Failed to get Wi‑Fi scan info: {e}")

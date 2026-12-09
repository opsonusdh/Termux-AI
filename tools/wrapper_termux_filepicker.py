"""Wrapper for Termux file picker and share APIs."""
import sys
import subprocess
import json

GRAY  = "\033[90m"
RED   = "\033[31m"
RESET = "\033[0m"

def pick_file(multiple: bool = False, mime_type: str = "*/*", timeout: float = 120, quiet: bool = False) -> list:
    """Open the existing device picker and return paths, never file copies.

    Args:
        multiple: Allow multiple file selection
        mime_type: MIME type filter (e.g., "image/*", "application/pdf")
        timeout: How long the person may browse before the picker is closed
        quiet: Suppress terminal chatter when called by the web server
    """
    if sys.platform == "win32":
        # Windows file picker via PowerShell
        try:
            ps_code = """
            Add-Type -AssemblyName System.Windows.Forms
            $dialog = New-Object System.Windows.Forms.OpenFileDialog
            $dialog.Filter = "All Files (*.*)|*.*"
            $dialog.MultiSelect = $false
            if ($dialog.ShowDialog() -eq "OK") {
                $dialog.FileNames | ForEach-Object { Write-Output $_ }
            }
            """
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_code],
                capture_output=True, text=True, timeout=timeout
            )
            if result.returncode == 0 and result.stdout.strip():
                files = result.stdout.strip().splitlines()
                return [{"path": f, "name": f.split('\\')[-1]} for f in files]
            return []
        except subprocess.TimeoutExpired:
            raise RuntimeError("File picker timed out")
        except Exception as e:
            raise RuntimeError(f"Failed to open file picker: {e}")

    try:
        # termux-open only launches VIEW/SEND intents on this device; its
        # historical --pick flag is unsupported. termux-storage-get would copy
        # the file, which violates the path-only contract. The native text
        # dialog returns existing locations without reading or copying bytes.
        cmd = ['termux-dialog', 'text', '-t', 'Add file references',
               '-i', 'Absolute paths or content URIs, one per line' if multiple else 'Absolute path or content URI']
        if multiple:
            cmd.append('-m')
        if not quiet:
            print(f"{GRAY}[EXECUTING] {' '.join(cmd)}{RESET}")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            detail = result.stderr.strip() or f"exit status {result.returncode}"
            raise RuntimeError(detail)
        if result.stdout.strip() and not quiet:
            print(f"{GRAY}[OUT]\n{result.stdout.strip()}{RESET}")
        payload = json.loads(result.stdout) if result.stdout.strip() else {}
        if not isinstance(payload, dict):
            raise RuntimeError("File reference dialog returned an unexpected result")
        text = str(payload.get('text') or '').strip()
        if not text:
            return []
        paths = [line.strip() for line in text.splitlines() if line.strip()] if multiple else [text]
        return [{"path": path, "name": path.rstrip('/').rsplit('/', 1)[-1] or path} for path in paths]
    except subprocess.TimeoutExpired:
        raise RuntimeError("File reference dialog timed out")
    except (json.JSONDecodeError, OSError, RuntimeError) as e:
        if not quiet:
            print(f"{RED}[ERR] Failed to pick file: {e}{RESET}")
        raise RuntimeError(f"Failed to pick file: {e}")



def share_file(file_path: str, mime_type: str = None, subject: str = None, text: str = None) -> str:
    """Share a file using Android share sheet.
    
    Args:
        file_path: Path to the file to share
        mime_type: MIME type of the file
        subject: Subject line for the share
        text: Additional text to share
    """
    if sys.platform == "win32":
        return "Share not available on Windows"
    
    try:
        cmd = ['termux-share', '-f', file_path]
        if mime_type:
            cmd.extend(['-m', mime_type])
        if subject:
            cmd.extend(['-s', subject])
        if text:
            cmd.extend(['-t', text])
        print(f"{GRAY}[EXECUTING] {' '.join(cmd)}{RESET}")
        result = subprocess.check_output(cmd, text=True, timeout=15)
        if result.strip():
            print(f"{GRAY}[OUT]\n{result.strip()}{RESET}")
        return "File shared successfully"
    except Exception as e:
        print(f"{RED}[ERR] Failed to share file: {e}{RESET}")
        raise RuntimeError(f"Failed to share file: {e}")


def share_text(text: str, subject: str = None) -> str:
    """Share text using Android share sheet."""
    if sys.platform == "win32":
        return "Share not available on Windows"
    
    try:
        cmd = ['termux-share', '-t', text]
        if subject:
            cmd.extend(['-s', subject])
        print(f"{GRAY}[EXECUTING] {' '.join(cmd)}{RESET}")
        result = subprocess.check_output(cmd, text=True, timeout=15)
        if result.strip():
            print(f"{GRAY}[OUT]\n{result.strip()}{RESET}")
        return "Text shared successfully"
    except Exception as e:
        print(f"{RED}[ERR] Failed to share text: {e}{RESET}")
        raise RuntimeError(f"Failed to share text: {e}")
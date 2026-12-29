"""Shell write detection for plan mode.

The command-word gate sees ``echo hi > file.txt`` as a read-only command
(``echo``), because the redirect is shell syntax the token walker does not
parse. Plan mode must refuse writes anyway. These helpers look for the
redirection targets a shell would actually create or truncate — conservative
by design: a false positive refuses a command that could have been harmless,
a false negative lets a read-only run change files.

Rules (deliberately conservative, only the unambiguous forms):

* ``>`` and ``>>`` followed by a path token, not ``/dev/null`` or another
  special sink;
* ``tee <path>``, ``dd of=<path>``, ``cp/mv/rm/rmdir/touch/mkdir`` are
  already caught by the command-word gate — this module only covers what
  that gate cannot see;
* quoted targets count; ``>/dev/null`` never does.
"""
import os
import re

_SPECIAL_SINKS = {os.path.realpath(os.devnull)}


def _strip_quotes(token: str) -> str:
    return token.strip("\"'`")


def _is_sink(path: str) -> bool:
    try:
        real = os.path.realpath(_strip_quotes(path))
    except OSError:
        return False
    return real in _SPECIAL_SINKS


def _shell_writes_files(cmd: str) -> bool:
    """True when the command contains a redirection onto a real path."""
    for match in re.finditer(r">>?\s*([^\s;&|]+)", cmd):
        target = match.group(1)
        if _is_sink(target):
            continue
        if target.startswith("&"):
            continue  # fd duplication (2>&1) is not a file write
        return True
    return False


def _shell_write_target(cmd: str) -> str:
    """The first redirection target, for the refusal message."""
    for match in re.finditer(r">>?\s*([^\s;&|]+)", cmd):
        target = match.group(1)
        if _is_sink(target) or target.startswith("&"):
            continue
        return _strip_quotes(target)
    return "a file"

"""One local Codex lookup for native commands and new bus registrations."""
import os
from pathlib import Path
import shutil


def local_codex():
    # Resolve just the client. Prefixing PATH for the whole invocation can
    # also switch the Python adapter or the client's own interpreter.
    home = Path.home()
    search = [os.environ.get("COMM_CODEX_PATH", ""), os.environ.get("PATH", os.defpath),
              str(home / ".local/bin"), str(home / ".codex/packages/standalone/current/bin")]
    path = os.pathsep.join(part for part in search if part)
    binary = shutil.which("codex", path=path)
    return os.path.abspath(binary) if binary else None


if __name__ == "__main__":
    binary = local_codex()
    if not binary:
        raise SystemExit(1)
    print(binary)

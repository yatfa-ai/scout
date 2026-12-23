"""Make `scout_mail` importable: `<repo root>/mail` goes on `sys.path`, once.

`mail/` is a plain stdlib package that is deliberately not installed or packaged, so the Django
side reaches it by path. Importing this module is the whole API; every other module of `mailflow`
imports it before touching `scout_mail`.
"""

import sys
from pathlib import Path

# web-django/mailflow/pathsetup.py -> repo root
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MAIL_DIR = str(REPO_ROOT / 'mail')

if MAIL_DIR not in sys.path:
    sys.path.insert(0, MAIL_DIR)

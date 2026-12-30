"""``python tests/db/migra.py upgrade head``: Alembic over a base of the tests, that is in the
cluster of no installation. The migrations look whose cluster it is and there is no variable that
tells them not to (02 §7.11.2, KI1): only this program, that no installation runs, takes the check
away. ``KBOT_DB_ADMIN_URL`` says where the base is."""

from __future__ import annotations

import os

from alembic.config import main

try:
    from kbot.db import conexion
except ImportError:  # the code of an older head, in the tests that restore it
    pass
else:
    conexion.check_cluster = lambda conn, instance=None: None

if __name__ == "__main__":
    if "KBOT_DB_ADMIN_URL" not in os.environ:
        raise SystemExit("KBOT_DB_ADMIN_URL has to say which base of the tests it is")
    main()

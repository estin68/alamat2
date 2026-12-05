"""The local workbench's pause switch for metered Google integrations."""

import os


def google_paused():
    return os.environ.get("VITE_ALAMAT_GOOGLE_PAUSED") == "1"

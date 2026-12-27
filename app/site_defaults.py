"""Defaults for this copy of the project.

Several copies can run from the same code. This is the only file in app/ that should
differ between them. Values that are also read from the environment say so.
"""
from __future__ import annotations

UI_LANG = "en"                                              # env UI_LANG: en or zh
SITE_TITLE = "BIS Working Papers Monitor"                   # env SITE_TITLE
USER_AGENT = "bis-wpapers-monitor/1.0 (research paper monitor)"   # env USER_AGENT
GITHUB_REPO = ""                                            # env GITHUB_REPO, owner/name

# Paper pages: show the Chinese research notes above the BIS abstract
NOTES_FIRST = False
# Run history is a public page. True also shows the last line of an error there.
SHOW_RUN_ERRORS = False

# Changes to the translations, for example {"Papers": "Library"}
TRANSLATIONS: dict[str, str] = {}

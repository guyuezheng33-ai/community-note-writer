"""DELETE /2/notes/{id} wrapper - opt-in, dry-run by default.

Official API overview mentions this endpoint. Two UNVERIFIED points mean it is
NOT wired into the automated pipeline:

  1. Whether deleting a test-mode note removes it from the "most recent 50"
     admission window is not documented. Using deletion to lift admission
     metrics would be a bad-faith interpretation of the rules.
  2. Whether deletion preserves the writing quota is not documented.

It exists as a manual operator tool for genuinely invalid submissions (e.g. a
note that accidentally contains personal data), never as a metric optimiser.
"""
from typing import Any, Dict

from cnapi.xurl_util import run_xurl


def delete_note(note_id: str, dry_run: bool = True) -> Dict[str, Any]:
    if not note_id:
        raise ValueError("note_id is required")
    if dry_run:
        return {"dry_run": True, "would_delete": note_id}
    return run_xurl(["xurl", "-X", "DELETE", f"/2/notes/{note_id}"])

"""Transfer actions join paths, claim only Files drops and insert literal text.

The shared surfaces (drawer preview head, upload results) act on one
confirmed path: Copy path writes the clipboard, Insert path places the
editable literal text at the draft cursor. Without a Terminal host the
actions refuse instead of guessing, and an empty path never acts.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "termroom" / "static"
TEMPLATES = Path(__file__).resolve().parents[1] / "termroom" / "templates"

PROBE = """
const assert = require('node:assert/strict');
globalThis.window = globalThis;
globalThis.document = {
  querySelector: () => null,
  addEventListener() {},
};
__SRC__
const api = globalThis.TermroomTerminalTransfer;
assert.equal(api.joinPath('.', 'a b.txt'), 'a b.txt');
assert.equal(api.joinPath('reports', '결과 노트.txt'), 'reports/결과 노트.txt');
assert.equal(api.joinPath('a/b/', 'c.md'), 'a/b/c.md');
assert.equal(api.parentPath('reports/x'), 'reports');
assert.equal(api.parentPath('a/b/c'), 'a/b');
assert.equal(api.parentPath('x'), '.');
// An empty path never acts, and a missing Terminal host refuses insertion.
assert.equal(api.copyPath(''), false);
assert.equal(api.insertPath(''), false);
assert.equal(api.insertPath('a.txt'), false);
console.log('transfer probe ok');
"""


def test_terminal_transfer_paths_are_bounded_and_refuse_guessing() -> None:
    src = (STATIC / "terminal_transfer.js").read_text(encoding="utf-8")
    result = subprocess.run(
        ["node", "-e", PROBE.replace("__SRC__", src)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "transfer probe ok" in result.stdout


def test_terminal_transfer_wires_one_upload_flow_onto_existing_surfaces() -> None:
    terminal = (TEMPLATES / "terminal.html").read_text(encoding="utf-8")
    shell = (TEMPLATES / "workspace_base.html").read_text(encoding="utf-8")
    transfer = (STATIC / "terminal_transfer.js").read_text(encoding="utf-8")
    drawer = (STATIC / "terminal_files_drawer.js").read_text(encoding="utf-8")
    script = (STATIC / "terminal.js").read_text(encoding="utf-8")

    # One dialog owns the existing check/stream endpoints for this Workspace.
    assert "data-terminal-upload-dialog" in terminal
    assert 'data-check-url="/w/{{ workspace.id }}/files/upload-check"' in terminal
    assert 'data-stream-url="/w/{{ workspace.id }}/files/upload-stream"' in terminal
    assert 'data-max-upload-bytes="{{ max_upload_bytes }}"' in terminal
    assert "static_asset_version('terminal_transfer.js')" in terminal
    # The picker button is the touch/keyboard fallback for the same flow.
    assert 'id="terminal-upload"' in terminal
    assert 'id="terminal-upload-input" type="file" multiple hidden' in terminal
    # Conflict review, progress and cancel reuse the Files-page pieces.
    assert "data-terminal-upload-conflicts" in terminal
    assert "data-terminal-upload-cancel" in terminal
    # Shared actions live on the drawer preview head and carry the path.
    assert "data-terminal-transfer-copy" in shell
    assert "data-terminal-transfer-insert" in shell
    assert 'data-terminal-files-copy-path' in shell
    assert 'data-terminal-files-insert-path' in shell
    assert "data-terminal-transfer-path" in drawer
    # Insert lands at the draft cursor as editable text; never a PTY write.
    assert "host.termroomInsertCommandDraft" in script
    assert "setRangeText(text, start, end" in script
    # Only a Files payload is claimed; a missed drop never navigates away.
    assert "carriesFiles" in transfer
    assert 'includes("Files")' in transfer
    assert "terminal-drop-target" in transfer
    # A result row appears only for bytes that actually landed.
    assert "resultsList.append(resultRow(joinPath(dest, file.name)))" in transfer
    assert "activeRequest?.abort()" in transfer

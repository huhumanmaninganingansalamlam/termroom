"""Verified output links scan one line into bounded, non-guessing candidates.

The scanner is pure text in, candidate links out: an HTTP(S) URL, a
loopback URL that must be copied instead of opened, a workspace-relative
file path, a file:line pair, and the printed noise (clocks, versions,
bare words) that must stay inert.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "termroom" / "static"

PROBE = """
const assert = require('node:assert/strict');
__SRC__
const { scanTerminalLine: scanLine, planTerminalLink: planOf } = globalThis.TermroomTerminalLinks;

const kinds = (line) => scanLine(line).map((l) => l.text);
const plan = (line) => scanLine(line).map(planOf);

// Ordinary HTTPS URL opens in the browser.
assert.deepEqual(kinds('see https://example.com/a?b=1 done'), ['https://example.com/a?b=1']);
assert.deepEqual(plan('see https://example.com done'),
  [{ action: 'open', url: 'https://example.com' }]);

// Trailing sentence punctuation is trimmed, not part of the link.
assert.deepEqual(kinds('at https://example.dev/x.'), ['https://example.dev/x']);

// Loopback printed by a remote process is copied, never browser-navigated.
for (const host of ['localhost', '127.0.0.1', '127.0.0.53', '[::1]']) {
  assert.equal(plan(`up at http://${host}:9090/deep`)[0].action, 'copy', host);
}
assert.equal(plan('http://notes.internal:8443/x')[0].action, 'open');

// Relative file paths, Korean and spaced names, and file:line.
assert.deepEqual(kinds('echo reports/note.txt'), ['reports/note.txt']);
assert.deepEqual(plan('echo reports/note.txt'),
  [{ action: 'preview', path: 'reports/note.txt', line: null }]);
assert.deepEqual(kinds('cat src/app.py:178'), ['src/app.py:178']);
assert.deepEqual(plan('cat src/app.py:178'),
  [{ action: 'preview', path: 'src/app.py', line: 178 }]);
assert.deepEqual(kinds('open reports/결과 노트.txt now'), ['reports/결과 노트.txt']);
assert.deepEqual(kinds('ls /tmp/work/out.csv'), ['/tmp/work/out.csv']);

// Printed noise stays text: clocks, versions, bare words, prompt times.
assert.deepEqual(kinds('01:06:04 오전 19-12월-26'), []);
assert.deepEqual(kinds('termroom 0.4.25 ready'), []);
assert.deepEqual(kinds('the config 3.14 is fine'), []);
assert.deepEqual(kinds('echo PTY-GUARD'), []);
assert.deepEqual(kinds('termroom:command-draft:qa'), []);

// A URL wins over a path fragment inside it; nothing overlaps.
assert.deepEqual(kinds('https://example.com/reports/note.txt'), ['https://example.com/reports/note.txt']);

// The whole line yields several candidates in order.
assert.deepEqual(
  kinds('curl https://example.org/x and read reports/note.txt:3'),
  ['https://example.org/x', 'reports/note.txt:3'],
);

// Pure scan: no side channels leak through the module surface.
assert.equal(typeof scanLine, 'function');
assert.equal(typeof planOf, 'function');
assert.equal(typeof globalThis.TermroomTerminalLinks.installTerminalLinks, 'function');
console.log('links probe ok');
"""


def test_terminal_link_scan_is_bounded_and_non_guessing() -> None:
    src = (STATIC / "terminal_links.js").read_text(encoding="utf-8")
    result = subprocess.run(
        ["node", "-e", PROBE.replace("__SRC__", src)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "links probe ok" in result.stdout

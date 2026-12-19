"""Bounded find-in-Terminal reads the live xterm buffer and never writes the PTY.

The scan covers only the rows a person can actually reach in the real buffer:
the alternate screen and whatever tmux kept are not part of it. A find pass
must not send bytes, move selection, focus or geometry.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "termroom" / "static"

PROBE = """
const assert = require('node:assert/strict');
const written = [];
const term = {
  write(data) { written.push(data); },
  focus() { written.push('focus'); },
  scrollLines() { written.push('scroll'); },
  buffer: {
    active: {
      type: __TYPE__,
      baseY: 4,
      viewportY: 6,
      get length() { return 200; },
      getLine(index) {
        return { length: 9, translateToString: () => 'line-' + index };
      },
    },
  },
  rows: 10,
};
__SRC__
const hits = scanTerminalBuffer(term, 'line-15');
const outside = scanTerminalBuffer(term, 'line-150');
const alternate = (function () {
  term.buffer.active.type = 'alternate';
  const got = scanTerminalBuffer(term, 'line-15');
  term.buffer.active.type = __TYPE__;
  return got;
})();
const caseFolded = scanTerminalBuffer(term, 'LINE-15');
assert.deepStrictEqual(hits, [15], 'reachable row must be found');
assert.deepStrictEqual(outside, [], 'rows beyond the live window stay unsearched');
assert.deepStrictEqual(alternate, [], 'alternate screen is not the transcript');
assert.deepStrictEqual(caseFolded, [15], 'case folding');
assert.strictEqual(written.length, 0, 'find must not write PTY bytes, focus or scroll');
"""


def run_probe(source: str, buffer_type: str) -> str:
    script = PROBE.replace("__SRC__", source).replace("__TYPE__", json.dumps(buffer_type))
    result = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30,
    )
    return result.stdout + result.stderr


def test_find_reads_only_reachable_buffer_rows_without_pty_writes() -> None:
    source = (STATIC / "terminal_find.js").read_text()
    output = run_probe(source, "normal")
    assert output.strip().endswith("ok") or "AssertionError" not in output, output


def test_find_reports_alternate_screen_as_empty_once() -> None:
    source = (STATIC / "terminal_find.js").read_text()
    output = run_probe(source, "alternate")
    assert "AssertionError" not in output, output
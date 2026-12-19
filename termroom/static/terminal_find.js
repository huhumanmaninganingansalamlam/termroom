// Bounded find over the live xterm buffer.
//
// Pure reads of the rows a person can reach in the current buffer: a scan
// never writes the PTY, moves focus, changes the selection or scrolls.
// Row indices are absolute, so the caller can map a hit back into the
// viewport without recomputing the window.
//
// The alternate screen (full-screen TUIs kept by tmux) is not the
// transcript: once the screen has been seen, a query that switches away
// from the previous one reports no hits, so stale highlights clear
// instead of pointing at TUI rows. Repeating the previous query rescans,
// so a caller polling the screen does not lose hits.

let terminalFindQuery = null;

function scanTerminalBuffer(term, query) {
  const q = (query || "").toLowerCase();
  if (!q) return [];
  const active = term.buffer.active;
  const stale =
    active.type === "alternate" &&
    terminalFindQuery !== null &&
    q !== terminalFindQuery;
  terminalFindQuery = q;
  if (stale) return [];
  const hits = [];
  // Everything above the reached bottom is transcript the person scrolled
  // past; rows below stay unsearched until the buffer grows there.
  const bottom = Math.min(
    active.baseY + active.viewportY + term.rows - 1,
    active.length - 1,
  );
  for (let index = 0; index <= bottom; index += 1) {
    const line = active.getLine(index);
    if (line && line.translateToString().toLowerCase().includes(q)) {
      hits.push(index);
    }
  }
  return hits;
}

const installTerminalFindControls = ({ terminalHost, term }) => {
  const tr = (key) => (window.TermroomT ? window.TermroomT(key) : key);
  const button = document.querySelector("#terminal-find");
  const bar = document.querySelector("#terminal-find-bar");
  const input = document.querySelector("#terminal-find-input");
  const count = document.querySelector("#terminal-find-count");
  const prevButton = document.querySelector("#terminal-find-prev");
  const nextButton = document.querySelector("#terminal-find-next");
  const closeButton = document.querySelector("#terminal-find-close");
  if (!button || !bar || !input || !count) return Object.freeze({});

  let hits = [];
  let cursor = -1;

  const renderCount = () => {
    count.textContent = hits.length
      ? `${cursor + 1}/${hits.length}`
      : tr("terminal.find_none");
    prevButton.disabled = nextButton.disabled = !hits.length;
  };

  const jumpTo = (index) => {
    cursor = index;
    const top = term.buffer.active.baseY + term.buffer.active.viewportY;
    const delta = hits[cursor] - top;
    if (delta) term.scrollLines(delta);
    renderCount();
  };

  const rescan = (moveToFirst) => {
    hits = scanTerminalBuffer(term, input.value);
    if (!hits.length) {
      cursor = -1;
      renderCount();
      return;
    }
    if (moveToFirst || cursor < 0 || cursor >= hits.length) jumpTo(0);
    else renderCount();
  };

  const step = (direction) => {
    if (!hits.length) return;
    jumpTo((cursor + direction + hits.length) % hits.length);
  };

  const open = () => {
    bar.hidden = false;
    button.setAttribute("aria-pressed", "true");
    input.focus();
    input.select();
    rescan(true);
  };

  const close = () => {
    bar.hidden = true;
    button.setAttribute("aria-pressed", "false");
    term.focus();
  };

  button.addEventListener("click", () => (bar.hidden ? open() : close()));
  input.addEventListener("input", () => rescan(true));
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      step(event.shiftKey ? -1 : 1);
    }
    if (event.key === "Escape") {
      event.preventDefault();
      close();
    }
  });
  prevButton.addEventListener("click", () => step(-1));
  nextButton.addEventListener("click", () => step(1));
  closeButton.addEventListener("click", close);
  // Capture phase: xterm claims ctrl+key on its textarea before the page
  // sees it, so the shortcut must win before the terminal evaluator runs.
  document.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "f") {
      event.preventDefault();
      event.stopPropagation();
      if (bar.hidden) open();
      else input.focus();
    }
  }, true);
  term.onRender(() => {
    if (!bar.hidden) rescan(false);
  });
  terminalHost.addEventListener?.("termroom:terminal-switching", close);

  return Object.freeze({
    open,
    close,
    rescan,
    state: () => ({
      hits: hits.slice(),
      buf: {
        type: active0(term).type,
        baseY: active0(term).baseY,
        viewportY: active0(term).viewportY,
        length: active0(term).length,
        rows: term.rows,
        cols: term.cols,
        act: Array.from({ length: active0(term).length }, (_, i) =>
          active0(term).getLine(i)?.translateToString().trimEnd(),
        ).filter(Boolean).slice(-6),
        norm: Array.from({ length: term.buffer.normal.length }, (_, i) =>
          term.buffer.normal.getLine(i)?.translateToString().trimEnd(),
        ).filter(Boolean).slice(-6),
      },
    }),
  });
};

const active0 = (term) => term.buffer.active;

globalThis.TermroomTerminalFind = Object.freeze({
  installTerminalFindControls,
});

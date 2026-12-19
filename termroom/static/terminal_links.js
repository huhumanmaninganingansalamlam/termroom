// Verified output links beside the live Terminal.
//
// The person acts on visible output: an OSC 8 hyperlink or a plain
// HTTP(S) URL opens in the browser, a bounded relative file path (with an
// optional :line) opens the existing authenticated /view preview beside the
// Terminal. A loopback URL printed by a remote process is copied with an
// explanation instead of navigating to the browser's own machine. Nothing
// fetches in the background, nothing opens automatically and output is
// never treated as instructions.
//
// Validation is one GET per clicked link against the same Workspace
// identity; a Terminal switch aborts the pending resolution so a stale
// result can never open after the person moved on.

const TERMINAL_LINK_URL = /https?:\/\/[^\s<>"'`)]+/g;
// Clearly delimited workspace paths: optional leading slash, optional
// directory segments and a file name whose extension starts with letters
// (so printed numbers like 0.4.25 or 3.14 stay text), with an optional
// :line suffix. A run of spaces may sit inside the file name so Korean or
// spaced names match whole; ambiguity is settled by the existence check.
const TERMINAL_LINK_FILE =
  /(^|[\s'"(=])(\/?)((?:[\p{L}\p{N}._\-]+\/)*)((?:[\p{L}\p{N}._\-]+(?: [\p{L}\p{N}._\-][\p{L}\p{N}._\-]*)*)\.[A-Za-z]{1,4}[A-Za-z0-9]{0,4})(?::([0-9]{1,7}))?(?=$|[\s'"=).,;:!?])/u;
const TERMINAL_LINK_TRIM = /[.,;:!?\])]+$/;

function scanTerminalLine(line) {
  const text = String(line ?? "");
  const found = [];
  const claimed = [];
  const overlaps = (start, end) =>
    claimed.some(([from, to]) => start < to && from < end);
  for (const match of text.matchAll(TERMINAL_LINK_URL)) {
    let value = match[0];
    while (value.length > 9 && TERMINAL_LINK_TRIM.test(value.slice(-1))) {
      value = value.slice(0, -1);
    }
    const start = match.index;
    const end = start + value.length;
    if (overlaps(start, end)) continue;
    claimed.push([start, end]);
    found.push({ kind: "url", text: value, start, end });
  }
  for (const match of text.matchAll(
    new RegExp(TERMINAL_LINK_FILE.source, "gu"),
  )) {
    const path = match[2] + match[3] + match[4];
    const lineNo = match[5] ? Number(match[5]) : null;
    const start = match.index + match[1].length;
    const end =
      start + path.length + (lineNo === null ? 0 : (":" + match[5]).length);
    if (!path || overlaps(start, end)) continue;
    claimed.push([start, end]);
    found.push({
      kind: "file",
      text: path + (lineNo === null ? "" : ":" + lineNo),
      path,
      line: lineNo,
      start,
      end,
    });
  }
  return found;
}

function planTerminalLink(link) {
  if (link.kind === "url") {
    let host = "";
    try {
      host = new URL(link.text).hostname;
    } catch {
      return { action: "inert" };
    }
    const loopback =
      host === "localhost" || host.endsWith(".localhost")
      || /^\[?::1\]?$/.test(host)
      || /^127(\.\d{1,3}){3}(\.localhost)?$/.test(host)
      || host === "0.0.0.0";
    return loopback
      ? { action: "copy" }
      : { action: "open", url: link.text };
  }
  return { action: "preview", path: link.path, line: link.line };
}

const installTerminalLinks = ({ terminalHost, term }) => {
  const tr = (key) => (window.TermroomT ? window.TermroomT(key) : key);
  const workspaceId = terminalHost.dataset.workspaceId;
  const workspaceBase = "/w/" + encodeURIComponent(workspaceId);
  const status = document.querySelector("#command-meta");
  let pending = null;
  let switching = false;

  const say = (key) => {
    if (!status) return;
    const previous = status.textContent;
    status.textContent = tr(key);
    window.setTimeout(() => {
      if (status.textContent === tr(key)) status.textContent = previous;
    }, 4000);
  };

  const openPreviewAt = (href, name) => {
    const drawer = document.querySelector("[data-terminal-files-drawer]");
    if (drawer?.termroomOpenPreviewAt) {
      drawer.termroomOpenPreviewAt(href, name);
      return;
    }
    window.open(href, "_blank", "noopener");
  };

  const activateText = (event, text) => {
    const link = scanTerminalLine(text)[0];
    if (!link) return;
    const plan = planTerminalLink(link);
    if (plan.action === "inert") return;
    if (plan.action === "open") {
      const opened = window.open(plan.url, "_blank", "noopener");
      if (!opened) say("terminal.link_blocked");
      return;
    }
    if (plan.action === "copy") {
      navigator.clipboard?.writeText(link.text)?.then(
        () => say("terminal.link_copied"),
        () => say("terminal.link_copy_failed"),
      );
      return;
    }
    // A file path: one bounded GET against this Workspace before offering
    // anything. A Terminal switch aborts it; the result never opens late.
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    const query = new URLSearchParams();
    if (plan.line !== null) query.set("line", String(plan.line));
    const target = `${workspaceBase}/view/${plan.path
      .split("/")
      .map(encodeURIComponent)
      .join("/")}${query.size ? "?" + query : ""}`;
    (async () => {
      let response;
      try {
        response = await fetch(target, {
          signal: controller.signal,
          headers: { "X-Termroom-Link": "1" },
        });
      } catch {
        return; // aborted or offline: stay text
      }
      if (switching || controller.signal.aborted) return;
      if (response.ok) {
        openPreviewAt(target, link.path);
      } else if (response.status === 404) {
        say("terminal.link_missing");
      }
    })();
  };

  const linkHandler = {
    activate: (event, uri) => activateText(event, uri),
  };

  const provider = {
    provideLinks(rowIndex, done) {
      // The linkifier hands over the hover row one past the buffer row it
      // paints (the OSC provider reads rowIndex - 1); mirror that.
      const text = term.buffer.active.getLine(rowIndex - 1)
        ?.translateToString() || "";
      const links = scanTerminalLine(text).map((link) => ({
        text: link.text,
        range: {
          start: { x: link.start + 1, y: rowIndex },
          end: { x: link.end, y: rowIndex },
        },
        decorations: { underline: true, pointerCursor: true },
        activate: (event) => activateText(event, link.text),
      }));
      done(links.length ? links : undefined);
    },
  };

  try {
    term.options.linkHandler = linkHandler;
  } catch {
    // A vendored build without the option keeps OSC 8 defaults.
  }
  term.registerLinkProvider?.(provider);
  terminalHost.addEventListener?.("termroom:terminal-switching", () => {
    switching = true;
    pending?.abort();
    switching = false;
  });

  return Object.freeze({
    scanLine: scanTerminalLine,
    plan: planTerminalLink,
  });
};

globalThis.TermroomTerminalLinks = Object.freeze({
  scanTerminalLine,
  planTerminalLink,
  installTerminalLinks,
});

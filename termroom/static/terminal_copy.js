(() => {
  "use strict";

  // Terminal copy controls own only UI/Clipboard API; native xterm and
  // reading-mode transitions remain owned by terminal_selection.js and
  // mobile_scrollback.js. No second copy-mode state is introduced.
  const installTerminalCopyControls = ({
    terminalHost,
    selectionOwnership,
    getSelectionMode,
    applySelectionOwnership,
    mouseTrackingActive,
    atLiveBottom,
  }) => {
    const tr = (key) => window.TermroomT?.(key) || key;
    const copyModeButton = document.querySelector("#terminal-copy-mode");
    const copyControls = document.querySelector("#terminal-copy-controls");
    const copySelectionButton = document.querySelector("#terminal-copy-selection");
    const copyVisibleButton = document.querySelector("#terminal-copy-visible");
    const copyStatus = document.querySelector("#terminal-copy-status");

    const syncTerminalCopyActions = () => {
      if (!copyModeButton || !copyControls) return;
      const selecting = getSelectionMode() === selectionOwnership.COPY_XTERM;
      copyModeButton.disabled = typeof terminalHost.termroomSetCopyMode !== "function";
      copyModeButton.setAttribute("aria-pressed", String(selecting));
      copyModeButton.setAttribute("aria-label", tr(
        selecting ? "terminal.copy_mode_off" : "terminal.copy_mode_on",
      ));
      copyModeButton.title = copyModeButton.getAttribute("aria-label");
      copyModeButton.querySelector(".terminal-tool-label").textContent =
        copyModeButton.getAttribute("aria-label");
      copyModeButton.querySelector(".terminal-copy-mobile-label").textContent =
        tr(selecting ? "terminal.copy_mode_short_off" : "terminal.copy_mode_short");
      copyControls.hidden = !selecting;
      if (copySelectionButton) {
        copySelectionButton.disabled = !selecting || !terminalHost.termroomGetSelection?.();
      }
      if (copyVisibleButton) {
        copyVisibleButton.disabled = !selecting || !terminalHost.termroomGetVisibleText?.();
      }
    };

    let copyRequest = 0;
    const fallback = document.querySelector("#terminal-copy-fallback");
    const clearStatus = () => {
      copyRequest++;
      copyModeButton?.removeAttribute("data-copied");
      if (copyStatus) copyStatus.textContent = "";
      if (fallback) {
        fallback.hidden = true;
        fallback.value = "";
      }
    };
    const showError = () => {
      if (copyStatus) copyStatus.textContent = tr("terminal.copy_error");
    };
    const writeTerminalClipboard = async (text) => {
      if (!copyStatus) return;
      clearStatus();
      if (!text) {
        copyStatus.textContent = tr("terminal.copy_empty");
        return;
      }
      const request = copyRequest;
      if (window.isSecureContext && typeof navigator.clipboard?.writeText === "function") {
        try {
          await navigator.clipboard.writeText(text);
          if (request === copyRequest) {
            copyStatus.textContent = tr("terminal.copy_success");
            if (getSelectionMode() !== selectionOwnership.COPY_XTERM) {
              copyModeButton?.setAttribute("data-copied", tr("terminal.copy_success"));
              window.setTimeout(() => {
                if (request === copyRequest) copyModeButton?.removeAttribute("data-copied");
              }, 1800);
            }
          }
          return;
        } catch {
          // Keep this exact selection available to the browser's native Copy action.
        }
      }
      if (request !== copyRequest) return;
      if (getSelectionMode() !== selectionOwnership.COPY_XTERM) toggleCopy();
      showError();
      if (fallback) {
        fallback.value = text;
        fallback.hidden = false;
        fallback.focus({ preventScroll: true });
        fallback.select();
      }
    };
    const copyTerminalSelection = () =>
      writeTerminalClipboard(terminalHost.termroomGetSelection?.() || "");
    const copyVisibleTerminal = () =>
      writeTerminalClipboard(terminalHost.termroomGetVisibleText?.() || "");

    const toggleCopy = () => {
      if (typeof terminalHost.termroomSetCopyMode !== "function") return;
      const exiting = getSelectionMode() === selectionOwnership.COPY_XTERM;
      applySelectionOwnership({
        type: exiting ? "stop-copy" : "start-copy",
        mouseTracking: mouseTrackingActive(),
        away: !atLiveBottom(),
      });
      if (exiting && getSelectionMode() !== selectionOwnership.COPY_XTERM) {
        terminalHost.termroomResumeTyping?.();
      }
    };
    copyModeButton?.addEventListener("click", toggleCopy);
    document.addEventListener("keydown", (event) => {
      if (event.isComposing || event.defaultPrevented || event.altKey) return;
      const selecting = getSelectionMode() === selectionOwnership.COPY_XTERM;
      if (!terminalHost.contains(event.target) && !(selecting && (
        copyControls?.contains(event.target) || copyModeButton?.contains(event.target)
        || event.target === document.body
      ))) return;
      const escape = selecting && event.key === "Escape"
        && !event.ctrlKey && !event.metaKey && !event.shiftKey;
      const copyShortcut = (event.code === "KeyC" || event.key?.toLowerCase() === "c")
        && (event.ctrlKey || event.metaKey) && event.target !== fallback
        && getSelectionMode() !== selectionOwnership.READING_NATIVE;
      const selectedText = copyShortcut ? terminalHost.termroomGetSelection?.() : "";
      if (!escape && !selectedText) return;
      event.preventDefault();
      event.stopPropagation();
      if (event.repeat) return;
      if (escape) toggleCopy();
      else void writeTerminalClipboard(selectedText);
    }, true);
    copySelectionButton?.addEventListener("click", () => { void copyTerminalSelection(); });
    copyVisibleButton?.addEventListener("click", () => { void copyVisibleTerminal(); });
    terminalHost.addEventListener("termroom:terminal-selection-changed", () => {
      if (terminalHost.termroomGetSelection?.() && fallback?.hidden) clearStatus();
      syncTerminalCopyActions();
    });
    window.addEventListener("termroom:terminal-switching", clearStatus);
    window.addEventListener("pagehide", clearStatus);
    window.addEventListener("termroom:terminal-copy-ready", syncTerminalCopyActions);
    syncTerminalCopyActions();

    return Object.freeze({
      sync: syncTerminalCopyActions,
      showError,
      clearStatus,
    });
  };

  window.TermroomTerminalCopy = Object.freeze({ installTerminalCopyControls });
})();

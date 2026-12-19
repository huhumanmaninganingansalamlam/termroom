// Transfer a local file into the current Workspace and act on its path.
//
// One existing upload flow: drop a file onto the Terminal (or pick one),
// choose an existing folder inside this Workspace, see sizes and conflicts
// before anything is overwritten, then stream with progress and cancel.
// After the bytes land, the shared actions offer Copy path and Insert path
// into the command draft: editable literal text at the cursor, labelled
// relative to the Workspace root, never PTY input and never a Run.
//
// A drag carrying text or a selection is left alone: only a Files payload
// is claimed, and a missed Files drop never navigates the page away.

(() => {
  "use strict";
  const joinPath = (parent, name) => {
    const base = String(parent ?? ".");
    return base === "." || base === ""
      ? name
      : base.replace(/\/+$/, "") + "/" + name;
  };
  const parentPath = (path) => {
    const text = String(path ?? ".");
    const cut = text.lastIndexOf("/");
    return cut < 0 ? "." : (text.slice(0, cut) || ".");
  };

  const host = document.querySelector("#terminal");
  const status = document.querySelector("#command-meta");
  const rootLabel = host?.dataset.workspaceName || "";
  const tr = (key, params) =>
    window.TermroomT ? window.TermroomT(key, params) : key;
  const formatBytes = (bytes) => {
    if (bytes < 1024) return `${bytes} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let value = bytes / 1024;
    for (const unit of units) {
      if (value < 1024 || unit === units.at(-1)) {
        return `${value < 10 ? value.toFixed(1) : Math.round(value)} ${unit}`;
      }
      value /= 1024;
    }
    return `${bytes} B`;
  };

  let sayTimer = 0;
  const say = (key, params) => {
    if (!status) return;
    const previous = status.textContent;
    status.textContent = tr(key, params);
    window.clearTimeout(sayTimer);
    sayTimer = window.setTimeout(() => {
      if (status.textContent === tr(key, params)) status.textContent = previous;
    }, 4000);
  };

  const copyPath = (path) => {
    if (!path) return false;
    if (!window.isSecureContext || !navigator.clipboard?.writeText) {
      say("terminal.transfer_copy_failed");
      return false;
    }
    navigator.clipboard.writeText(path).then(
      () => say("terminal.transfer_copied", { path }),
      () => say("terminal.transfer_copy_failed"),
    );
    return true;
  };
  const insertPath = (path) => {
    if (!path) return false;
    const inserted = host?.termroomInsertCommandDraft?.(path) === true;
    say(
      inserted ? "terminal.transfer_inserted" : "terminal.transfer_insert_unavailable",
      { path, root: rootLabel },
    );
    return inserted;
  };

  const flashButton = (button, ok) => {
    if (!ok) return;
    const label = button.textContent;
    button.textContent = "✓";
    window.setTimeout(() => {
      button.textContent = label;
    }, 1600);
  };

  // Shared surfaces (drawer preview head, upload results) mark their buttons
  // with the confirmed path; one delegate keeps a single owner per action.
  document.addEventListener("click", (event) => {
    const button = event.target?.closest
      && event.target.closest("[data-terminal-transfer-copy], [data-terminal-transfer-insert]");
    if (!button) return;
    const path = button.getAttribute("data-terminal-transfer-path") || "";
    const ok = button.hasAttribute("data-terminal-transfer-copy")
      ? copyPath(path)
      : insertPath(path);
    flashButton(button, ok);
  });

  const dialog = document.querySelector("[data-terminal-upload-dialog]");
  if (host && dialog && typeof dialog.showModal === "function") {
    const checkUrl = dialog.getAttribute("data-check-url") || "";
    const streamUrl = dialog.getAttribute("data-stream-url") || "";
    const maxBytes = Number(dialog.getAttribute("data-max-upload-bytes") || 0);
    const csrf = dialog.getAttribute("data-csrf") || "";
    const trigger = document.querySelector("#terminal-upload");
    const picker = document.querySelector("#terminal-upload-input");
    const destSelect = dialog.querySelector("[data-terminal-upload-dest]");
    const upButton = dialog.querySelector("[data-terminal-upload-up]");
    const pathOutput = dialog.querySelector("[data-terminal-upload-path]");
    const namesList = dialog.querySelector("[data-terminal-upload-names]");
    const conflictsBox = dialog.querySelector("[data-terminal-upload-conflicts]");
    const progressPanel = dialog.querySelector("[data-terminal-upload-progress]");
    const progressBar = dialog.querySelector("[data-terminal-upload-bar]");
    const statusText = dialog.querySelector("[data-terminal-upload-status]");
    const cancelButton = dialog.querySelector("[data-terminal-upload-cancel]");
    const resultsList = dialog.querySelector("[data-terminal-upload-results]");
    const confirmButton = dialog.querySelector("[data-terminal-upload-confirm]");
    const closeButton = dialog.querySelector("[data-terminal-upload-close]");

    let dest = ".";
    let batch = null;
    let armedOverwrite = false;
    let activeRequest = null;
    let folderController = null;

    const renderDest = () => {
      pathOutput.textContent = dest === "." ? (rootLabel || ".") : dest;
      upButton.disabled = dest === ".";
    };
    const setBusy = (busy) => {
      destSelect.disabled = busy;
      upButton.disabled = busy || dest === ".";
      closeButton.disabled = busy;
    };

    const loadFolders = async () => {
      folderController?.abort();
      folderController = new AbortController();
      const url = new URL(
        "/w/" + encodeURIComponent(host.dataset.workspaceId) + "/files",
        window.location.origin,
      );
      url.searchParams.set("path", dest);
      try {
        const response = await fetch(url.href, {
          credentials: "same-origin",
          cache: "no-store",
          headers: { "x-termroom-partial": "file-results" },
          signal: folderController.signal,
        });
        if (!response.ok) throw new Error("Folder list was not available");
        const doc = new DOMParser().parseFromString(
          await response.text(), "text/html",
        );
        const folders = [];
        for (const row of doc.querySelectorAll(".file-browser-row")) {
          const source = row.matches("a.parent-row")
            ? row : row.querySelector("a.file-primary");
          if (!source) continue;
          const goingUp = row.classList.contains("parent-row");
          if (!goingUp && !source.querySelector(".file-glyph.folder")) continue;
          let target;
          try {
            target = new URL(source.getAttribute("href") || "", window.location.origin);
          } catch {
            continue;
          }
          if (target.pathname !== url.pathname) continue;
          const value = target.searchParams.get("path") || ".";
          if (value === dest) continue;
          const nameNode = source.querySelector(".file-name");
          const label = nameNode?.querySelector("span")?.textContent?.trim()
            || nameNode?.textContent?.trim() || value;
          folders.push({ value, label: goingUp ? "↑ " + label : label });
        }
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = tr("terminal.upload_pick");
        destSelect.replaceChildren(
          placeholder,
          ...folders.map(({ value, label }) => {
            const option = document.createElement("option");
            option.value = value;
            option.textContent = label;
            return option;
          }),
        );
        destSelect.value = "";
      } catch (error) {
        if (error?.name === "AbortError") return;
        const option = document.createElement("option");
        option.value = "";
        option.textContent = "—";
        destSelect.replaceChildren(option);
      }
      renderDest();
    };

    destSelect.addEventListener("change", () => {
      const value = destSelect.value;
      if (!value) return;
      dest = value;
      void loadFolders();
    });
    upButton.addEventListener("click", () => {
      dest = parentPath(dest);
      void loadFolders();
    });

    const resultRow = (path) => {
      const item = document.createElement("li");
      const code = document.createElement("code");
      code.textContent = path;
      code.title = tr("terminal.transfer_relative_note", { root: rootLabel });
      const copy = document.createElement("button");
      copy.type = "button";
      copy.setAttribute("data-terminal-transfer-copy", "");
      copy.setAttribute("data-terminal-transfer-path", path);
      copy.textContent = tr("terminal.transfer_copy_path");
      const insert = document.createElement("button");
      insert.type = "button";
      insert.setAttribute("data-terminal-transfer-insert", "");
      insert.setAttribute("data-terminal-transfer-path", path);
      insert.textContent = tr("terminal.transfer_insert_path");
      item.append(code, copy, insert);
      return item;
    };

    const streamOne = ({ file, index, total, completedBytes, totalBytes, overwrite, parent }) =>
      new Promise((resolve, reject) => {
        const query = new URLSearchParams({
          parent, filename: file.name, overwrite: overwrite ? "true" : "false",
        });
        const xhr = new XMLHttpRequest();
        activeRequest = xhr;
        xhr.open("POST", `${streamUrl}?${query}`);
        xhr.responseType = "json";
        xhr.setRequestHeader("X-Termroom-CSRF", csrf);
        xhr.upload.addEventListener("progress", (event) => {
          const loaded = completedBytes + (event.lengthComputable ? event.loaded : 0);
          const percent = totalBytes > 0
            ? Math.min(100, Math.round((loaded / totalBytes) * 100))
            : Math.round(((index - 1) / Math.max(total, 1)) * 100);
          progressBar.value = percent;
          statusText.textContent = tr("files.upload_progress", {
            current: index, total, name: file.name, percent,
          });
        });
        xhr.upload.addEventListener("load", () => {
          statusText.textContent = tr("files.upload_saving", {
            current: index, total, name: file.name,
          });
        });
        xhr.addEventListener("load", () => {
          activeRequest = null;
          if (xhr.status >= 200 && xhr.status < 300 && xhr.response?.ok) {
            resolve();
            return;
          }
          if (xhr.status === 401) {
            reject(new Error(tr("files.upload_auth_required")));
            return;
          }
          if (xhr.status === 403) {
            reject(new Error(tr("files.upload_refresh_required")));
            return;
          }
          reject(new Error(xhr.response?.error || `HTTP ${xhr.status}`));
        });
        xhr.addEventListener("error", () => {
          activeRequest = null;
          reject(new Error("Network error"));
        });
        xhr.addEventListener("abort", () => {
          activeRequest = null;
          const error = new Error("Upload cancelled");
          error.name = "AbortError";
          reject(error);
        });
        xhr.send(file);
      });

    const streamFiles = async (overwrite) => {
      if (!batch) return;
      const files = batch.files;
      const totalBytes = files.reduce((sum, file) => sum + file.size, 0);
      let completedBytes = 0;
      let completed = 0;
      setBusy(true);
      confirmButton.disabled = true;
      cancelButton.hidden = false;
      conflictsBox.hidden = true;
      try {
        for (let index = 0; index < files.length; index += 1) {
          const file = files[index];
          await streamOne({
            file,
            index: index + 1,
            total: files.length,
            completedBytes,
            totalBytes,
            overwrite,
            parent: dest,
          });
          completedBytes += file.size;
          completed += 1;
          // A result row appears only for bytes that actually landed.
          resultsList.append(resultRow(joinPath(dest, file.name)));
        }
        progressBar.value = 100;
        statusText.textContent = tr("files.uploaded", { count: completed });
        confirmButton.textContent = tr("common.close");
        confirmButton.disabled = false;
        confirmButton.setAttribute("data-done", "1");
      } catch (error) {
        statusText.textContent = error?.name === "AbortError"
          ? tr("files.upload_cancelled")
          : tr("files.upload_failed", { error: error?.message || String(error) });
        confirmButton.textContent = tr("files.upload");
        confirmButton.disabled = false;
      } finally {
        cancelButton.hidden = true;
        setBusy(false);
      }
    };

    const openDialog = (files) => {
      const selected = files.filter((file) => file?.name);
      if (!selected.length) return;
      const seen = new Set();
      const duplicate = selected.find((file) => {
        if (seen.has(file.name)) return true;
        seen.add(file.name);
        return false;
      });
      const oversized = maxBytes > 0
        ? selected.find((file) => file.size > maxBytes)
        : null;
      batch = { files: selected, fileByName: new Map(selected.map((f) => [f.name, f])) };
      armedOverwrite = false;
      namesList.replaceChildren(...selected.map((file) => {
        const item = document.createElement("li");
        const name = document.createElement("strong");
        name.textContent = file.name;
        const size = document.createElement("span");
        size.textContent = formatBytes(file.size);
        item.append(name, size);
        return item;
      }));
      conflictsBox.replaceChildren();
      conflictsBox.hidden = true;
      resultsList.replaceChildren();
      progressBar.value = 0;
      statusText.textContent = duplicate
        ? tr("files.error.duplicate_upload", { name: duplicate.name })
        : oversized
          ? tr("files.error.too_large", { size: formatBytes(maxBytes) })
          : "";
      confirmButton.textContent = tr("files.upload");
      confirmButton.disabled = Boolean(duplicate || oversized);
      confirmButton.removeAttribute("data-done");
      cancelButton.hidden = true;
      progressPanel.hidden = true;
      if (!dialog.open) dialog.showModal();
      void loadFolders();
    };

    confirmButton.addEventListener("click", () => {
      if (confirmButton.getAttribute("data-done")) {
        dialog.close();
        return;
      }
      if (armedOverwrite) {
        armedOverwrite = false;
        void streamFiles(true);
        return;
      }
      if (!batch || confirmButton.disabled) return;
      const files = batch.files;
      statusText.textContent = tr("files.upload_checking");
      confirmButton.disabled = true;
      progressPanel.hidden = false;
      fetch(checkUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-Termroom-CSRF": csrf },
        body: JSON.stringify({ parent: dest, names: files.map((file) => file.name) }),
      }).then(async (response) => {
        if (response.status === 401) throw new Error(tr("files.upload_auth_required"));
        if (response.status === 403) throw new Error(tr("files.upload_refresh_required"));
        const result = await response.json();
        if (!response.ok || !result.ok) {
          throw new Error(result.error || `HTTP ${response.status}`);
        }
        return result;
      }).then((result) => {
        const conflicts = (result.conflicts || [])
          .map((current) => ({ file: batch.fileByName.get(current.name), current }))
          .filter(({ file }) => Boolean(file));
        if (!conflicts.length) {
          void streamFiles(false);
          return;
        }
        conflictsBox.replaceChildren(...conflicts.map(({ file, current }) => {
          const article = document.createElement("article");
          const title = document.createElement("strong");
          title.textContent = file.name;
          const currentLine = document.createElement("span");
          currentLine.textContent = tr("files.current_file", {
            size: formatBytes(current.size), mtime: current.mtime,
          });
          const nextLine = document.createElement("span");
          nextLine.textContent = tr("files.new_file", { size: formatBytes(file.size) });
          article.append(title, currentLine, nextLine);
          return article;
        }));
        conflictsBox.hidden = false;
        statusText.textContent = tr("files.upload_conflict_copy");
        armedOverwrite = true;
        confirmButton.textContent = tr("files.overwrite");
        confirmButton.disabled = false;
      }).catch((error) => {
        statusText.textContent = tr("files.upload_failed", {
          error: error?.message || String(error),
        });
        confirmButton.textContent = tr("files.upload");
        confirmButton.disabled = false;
      });
    });

    cancelButton.addEventListener("click", () => {
      activeRequest?.abort();
    });
    closeButton.addEventListener("click", () => {
      activeRequest?.abort();
      dialog.close();
    });
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      activeRequest?.abort();
      dialog.close();
    });
    dialog.addEventListener("close", () => {
      // The close event can land after a reopen: only reset its own opening.
      if (dialog.open) return;
      activeRequest?.abort();
      batch = null;
      armedOverwrite = false;
      confirmButton.removeAttribute("data-done");
      confirmButton.textContent = tr("files.upload");
      confirmButton.disabled = false;
      conflictsBox.replaceChildren();
      conflictsBox.hidden = true;
      progressPanel.hidden = true;
      resultsList.replaceChildren();
      progressBar.value = 0;
      cancelButton.hidden = true;
      statusText.textContent = "";
    });

    // The picker button is the touch/keyboard fallback for the same flow.
    trigger?.addEventListener("click", () => picker?.click());
    picker?.addEventListener("change", () => {
      const files = [...(picker.files || [])];
      picker.value = "";
      openDialog(files);
    });

    // Only a Files payload is claimed: a text or selection drag keeps its
    // terminal meaning, and a missed drop never replaces the page.
    const carriesFiles = (event) =>
      [...(event.dataTransfer?.types || [])].includes("Files");
    document.addEventListener("dragover", (event) => {
      if (carriesFiles(event)) event.preventDefault();
    });
    document.addEventListener("drop", (event) => {
      if (carriesFiles(event)) event.preventDefault();
    });
    host.addEventListener("dragover", (event) => {
      if (!carriesFiles(event)) return;
      event.preventDefault();
      host.classList.add("terminal-drop-target");
    }, true);
    host.addEventListener("dragleave", (event) => {
      if (event.relatedTarget instanceof Node && host.contains(event.relatedTarget)) return;
      host.classList.remove("terminal-drop-target");
    }, true);
    host.addEventListener("drop", (event) => {
      if (!carriesFiles(event)) return;
      event.preventDefault();
      host.classList.remove("terminal-drop-target");
      openDialog([...(event.dataTransfer?.files || [])]);
    }, true);
  }

  globalThis.TermroomTerminalTransfer = Object.freeze({
    joinPath,
    parentPath,
    copyPath,
    insertPath,
  });
})();

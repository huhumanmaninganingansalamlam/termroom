"""Human browser workflow: Terminal -> Files drawer -> command draft/menu.

This is real authenticated Chrome/Core/tmux with a disposable project and
browser profile, not a synthetic prototype or DOM-only simulator.
"""
from __future__ import annotations

import contextlib
import json
import shutil
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from termroom.app import create_app
from termroom.config import Settings
from tests.support.chrome import open_chrome_page
from tests.support.core import start_isolated_core


@pytest.mark.skipif(
    not (shutil.which("google-chrome") and shutil.which("tmux")),
    reason="Real Chrome and isolated tmux required",
)
def test_real_terminal_files_search_and_run_menu_preserve_draft_and_terminal(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    project = root / "qa"
    project.mkdir(parents=True)
    (project / "README-한글.md").write_text("Korean document content\n", encoding="utf-8")
    (project / "alpha.txt").write_text("alpha\n", encoding="utf-8")
    (project / "src").mkdir()
    (project / "src" / "hello.py").write_text("print('run')\n", encoding="utf-8")
    settings = Settings.create(
        root, state_dir=tmp_path / "state",
        login_password="workflow-only-password",
        access_token="workflow-only-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("qa")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    core = start_isolated_core(app)
    try:
        with httpx.Client(base_url=core.base_url) as client:
            login = client.post("/login", data={"password": "workflow-only-password"})
            assert login.status_code == 303
            cookie = client.cookies.get("termroom_session")
            assert cookie
        with open_chrome_page(tmp_path / "chrome-profile") as browser:
            cdp = browser.cdp
            js = browser.evaluate
            cdp("Page.enable")
            cdp("Page.bringToFront")
            cdp("Runtime.enable")
            cdp("Network.enable")
            # Exercise the visible desktop Terminal rail. An 800px virtual
            # mobile viewport intentionally hides its bottom nav while the
            # software keyboard/composer is focused.
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 1440, "height": 900,
                "deviceScaleFactor": 1, "mobile": False,
            })
            assert cdp("Network.setCookie", {
                "name": "termroom_session", "value": cookie,
                "url": core.base_url + "/", "httpOnly": True,
            })["success"]
            terminal_url = (
                f"{core.base_url}/w/{workspace['id']}/terminal"
                f"?terminal={terminal['id']}"
            )

            def until(expression: str, stage: str, seconds: float = 12) -> Any:
                deadline = time.monotonic() + seconds
                last = None
                while time.monotonic() < deadline:
                    try:
                        last = js(expression)
                        if last:
                            return last
                    except AssertionError:
                        pass
                    time.sleep(0.08)
                raise AssertionError(f"Chrome workflow stage {stage}: last={last!r}")

            # Workspace modules execute before deferred app.js. The inline
            # translation bootstrap must therefore keep every early module
            # localized even when app.js is delayed or fails to load.
            cdp("Network.setBlockedURLs", {"urls": ["*static/app.js*"]})
            cdp("Page.navigate", {"url": terminal_url})
            until(
                "document.readyState === 'complete' && "
                "typeof window.TermroomT === 'function' && "
                "!!document.querySelector('.terminal-scroll-live')",
                "early translation bootstrap without app.js",
            )
            bootstrap = js("""(() => ({
              appRuntime: typeof window.TermroomTheme,
              value: window.TermroomT('terminal.font_size_value', {size: 17}),
              expected: window.TermroomI18n['terminal.font_size_value']
                .replace('{size}', '17'),
              live: document.querySelector('.terminal-scroll-live').textContent,
              liveExpected: window.TermroomI18n['terminal.live_view']
            }))()""")
            assert bootstrap == {
                "appRuntime": "undefined",
                "value": bootstrap["expected"],
                "expected": bootstrap["expected"],
                "live": bootstrap["liveExpected"],
                "liveExpected": bootstrap["liveExpected"],
            }, bootstrap
            cdp("Network.setBlockedURLs", {"urls": []})
            cdp("Page.navigate", {"url": terminal_url})

            until(
                "document.readyState === 'complete' && "
                "!document.querySelector('#terminal-copy-mode').disabled && "
                "!!document.querySelector('[data-terminal-files-trigger]')",
                "terminal DOM and copy entrypoint",
            )
            until(
                "document.querySelector('#terminal').dataset.terminalReady === 'true'",
                "view-only terminal screen ready",
            )
            activation = js("""(() => {
              const host=document.querySelector('#terminal');
              const rect=host.querySelector('.xterm-screen').getBoundingClientRect();
              return {controls:host.termroomControlsInput,
                status:document.querySelector('#terminal-status .terminal-status-label')
                  .textContent,
                expected:window.TermroomI18n['terminal.status.view_only'],
                x:rect.x+Math.min(80,rect.width/2),y:rect.y+Math.min(80,rect.height/2)};
            })()""")
            if not activation["controls"]:
                assert activation["status"] == activation["expected"]
                # A passive view needs a real Terminal gesture before it can
                # type. A reconnecting owner may already have reclaimed input.
                for kind in ("mousePressed", "mouseReleased"):
                    cdp("Input.dispatchMouseEvent", {
                        "type": kind, "x": activation["x"], "y": activation["y"],
                        "button": "left", "clickCount": 1,
                    })
            until(
                "document.querySelector('#terminal').termroomControlsInput === true",
                "real WebSocket/PTY input owner",
            )
            assert js("performance.getEntriesByType('resource').some("
                      "r => r.name.includes('/static/workspace_run_menu.js'))")
            assert js("performance.getEntriesByType('resource').some("
                      "r => r.name.includes('/static/terminal_files_drawer.js'))")
            assert js("performance.getEntriesByType('resource').some("
                      "r => r.name.includes('/static/terminal_copy.js'))")

            # Tab and Shift+Tab remain terminal input. Alt/Option+F10 is the
            # documented keyboard-only escape to the Terminal toolbar and must
            # not create a PTY input revision.
            before_escape_revision = app.state.terminals.control.presence(
                terminal["id"]
            )["input_revision"]
            assert js("""(() => {
              const trigger=document.querySelector('.terminal-new-button');
              trigger.focus();return document.activeElement===trigger;
            })()""")
            for _ in range(4):
                cdp("Input.dispatchKeyEvent", {
                    "type": "rawKeyDown", "key": "Tab", "code": "Tab",
                    "windowsVirtualKeyCode": 9,
                })
                cdp("Input.dispatchKeyEvent", {
                    "type": "keyUp", "key": "Tab", "code": "Tab",
                    "windowsVirtualKeyCode": 9,
                })
                if js("document.activeElement?.classList.contains('xterm-helper-textarea')"):
                    break
            else:
                raise AssertionError("Keyboard traversal did not reach Terminal input")
            until(
                "document.querySelector('#terminal').classList.contains("
                "'terminal-keyboard-focus') && "
                "getComputedStyle(document.querySelector('#terminal-input-help')).opacity === '1'",
                "Terminal keyboard escape hint",
            )
            escape_hint = js("""(() => {
              const input=document.querySelector('#terminal .xterm-helper-textarea');
              const hint=document.querySelector('#terminal-input-help');
              return {describedBy:input.getAttribute('aria-describedby'),
                text:hint.textContent.trim(),expected:window.TermroomI18n[
                  'terminal.input_direct_help'],
                keyboardClass:document.querySelector('#terminal').classList.contains(
                  'terminal-keyboard-focus'),opacity:getComputedStyle(hint).opacity};
            })()""")
            assert escape_hint == {
                "describedBy": "terminal-input-help",
                "text": escape_hint["expected"],
                "expected": escape_hint["expected"],
                "keyboardClass": True,
                "opacity": "1",
            }, escape_hint
            for kind in ("rawKeyDown", "keyUp"):
                cdp("Input.dispatchKeyEvent", {
                    "type": kind, "key": "F10", "code": "F10",
                    "windowsVirtualKeyCode": 121, "modifiers": 1,
                })
            until(
                "document.activeElement?.matches('.terminal-output-action')",
                "Alt+F10 Terminal focus escape",
            )
            time.sleep(0.15)
            assert app.state.terminals.control.presence(
                terminal["id"]
            )["input_revision"] == before_escape_revision
            assert not js(
                "document.querySelector('#terminal').classList.contains("
                "'terminal-keyboard-focus')"
            )

            # Escaping xterm must not strand a keyboard-only user above the
            # terminal. The focus-only skip control crosses the PTY-owned Tab
            # boundary and exposes every lower helper/editor control.
            for _ in range(8):
                for kind in ("rawKeyDown", "keyUp"):
                    cdp("Input.dispatchKeyEvent", {
                        "type": kind, "key": "Tab", "code": "Tab",
                        "windowsVirtualKeyCode": 9,
                    })
                if js("document.activeElement?.id === 'terminal-skip-input'"):
                    break
            else:
                raise AssertionError("Keyboard traversal did not reach Terminal skip input")
            skip_state = js("""(() => {
              const skip=document.querySelector('#terminal-skip-input');
              const rect=skip.getBoundingClientRect();
              return {text:skip.textContent.trim(),expected:window.TermroomI18n[
                'terminal.skip_input'],controls:skip.getAttribute('aria-controls'),
                width:rect.width,height:rect.height,focused:document.activeElement===skip};
            })()""")
            assert skip_state["text"] == skip_state["expected"]
            assert skip_state["controls"] == "terminal-composer"
            assert skip_state["focused"] is True
            assert skip_state["width"] >= 44 and skip_state["height"] >= 36
            for kind in ("keyDown", "keyUp"):
                cdp("Input.dispatchKeyEvent", {
                    "type": kind, "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "text": "\r" if kind == "keyDown" else "",
                })
            until(
                "document.activeElement?.matches('.terminal-keycap')",
                "Terminal skip input target",
            )
            for _ in range(7):
                for kind in ("rawKeyDown", "keyUp"):
                    cdp("Input.dispatchKeyEvent", {
                        "type": kind, "key": "Tab", "code": "Tab",
                        "windowsVirtualKeyCode": 9,
                    })
            until(
                "document.activeElement?.id === 'open-command-editor'",
                "keyboard traversal reaches command editor",
            )
            for kind in ("keyDown", "keyUp"):
                cdp("Input.dispatchKeyEvent", {
                    "type": kind, "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "text": "\r" if kind == "keyDown" else "",
                })
            until(
                "document.activeElement?.id === 'command-input' && "
                "!document.querySelector('#terminal-command-editor').hidden",
                "keyboard opens command editor",
            )
            assert app.state.terminals.control.presence(
                terminal["id"]
            )["input_revision"] == before_escape_revision

            initial = js("""(() => {
              document.querySelector('#open-command-editor').click();
              const input=document.querySelector('#command-input');
              input.value='unsent draft 가나다 and English';
              input.dispatchEvent(new Event('input', {bubbles:true}));
              input.focus();input.setSelectionRange(7,12);
              const host=document.querySelector('#terminal');
              return {terminal:host, id:host.dataset.terminalId,
                open:!document.querySelector('#terminal-command-editor').hidden,
                rows:host.querySelector('.xterm-rows')?.childElementCount,
                draft:input.value,start:input.selectionStart,end:input.selectionEnd};
            })()""")
            assert initial["id"] == terminal["id"]
            assert initial["open"]
            assert initial["draft"] == "unsent draft 가나다 and English"
            # xterm resizes asynchronously when the command editor first
            # opens. Compare Files against the settled baseline, not the
            # intermediate CSS layout frame.
            stable_rows = initial["rows"]
            stable_since = time.monotonic()
            deadline = stable_since + 6
            while time.monotonic() < deadline:
                current_rows = js(
                    "document.querySelector('#terminal .xterm-rows')?.childElementCount"
                )
                if current_rows != stable_rows:
                    stable_rows = current_rows
                    stable_since = time.monotonic()
                if time.monotonic() - stable_since >= 0.7:
                    break
                time.sleep(0.08)
            else:
                raise AssertionError("Command editor failed to settle xterm geometry")
            initial["rows"] = stable_rows

            trigger = js("""(() => {
              const element=document.querySelector('[data-terminal-files-trigger]');
              const rect=element.getBoundingClientRect();
              return {x:rect.x+rect.width/2,y:rect.y+rect.height/2,
                width:rect.width,height:rect.height,visible:element.getClientRects().length>0};
            })()""")
            assert trigger["visible"] and trigger["width"] >= 36, trigger
            # Real pointer click, not HTMLElement.click(): Chrome must focus
            # the opening navigation control as part of the actual gesture.
            for kind in ("mousePressed", "mouseReleased"):
                cdp("Input.dispatchMouseEvent", {
                    "type": kind, "x": trigger["x"], "y": trigger["y"],
                    "button": "left", "clickCount": 1,
                })
            until("document.querySelector('[data-terminal-files-drawer]').open",
                  "Files modal open")
            until(
                "document.querySelector('[data-terminal-files-list]')"
                ".textContent.includes('README-한글.md') && "
                "document.querySelector('[data-terminal-files-list]')"
                ".textContent.includes('alpha.txt') && "
                "document.querySelector('[data-terminal-files-list]')"
                ".getAttribute('aria-busy') !== 'true'",
                "authenticated file partial rendered",
            )
            listing = js("""(() => {
              const drawer=document.querySelector('[data-terminal-files-drawer]');
              const anchors=[...drawer.querySelectorAll('[data-terminal-files-list] a')];
              return {focus:document.activeElement?.hasAttribute('data-terminal-files-close'),
                links:anchors.map(a=>({
                  href:a.getAttribute('href'),target:a.target,rel:a.rel,
                  label:a.getAttribute('aria-label')
                }))};
            })()""")
            assert listing["focus"], "Files modal must focus its visible close control"
            file_links = [item for item in listing["links"]
                          if "/view/" in item["href"]]
            assert file_links and all(item["target"] == "_blank"
                                      and item["rel"] == "noopener"
                                      and item["label"] for item in file_links)
            # Search is read-only and keeps the Terminal attached and active.
            js("""(() => {
              const input=document.querySelector('#terminal-files-drawer-query');
              input.value='README';
              document.querySelector('[data-terminal-files-search]').requestSubmit();
            })()""")
            until(
                "document.querySelector('[data-terminal-files-list]')"
                ".textContent.includes('README-한글.md') && "
                "!document.querySelector('[data-terminal-files-list]')"
                ".textContent.includes('alpha.txt')",
                "Files live search filtering",
            )
            assert app.state.store.get_workspace(workspace["id"])["last_tab"] == "terminal"
            # Native Escape and close event must restore the opener focus.
            cdp("Input.dispatchKeyEvent", {
                "type": "keyDown", "key": "Escape", "code": "Escape",
                "windowsVirtualKeyCode": 27,
            })
            cdp("Input.dispatchKeyEvent", {
                "type": "keyUp", "key": "Escape", "code": "Escape",
                "windowsVirtualKeyCode": 27,
            })
            until("!document.querySelector('[data-terminal-files-drawer]').open",
                  "Files Escape dismissal")
            # Native dialog close dispatches its event asynchronously after
            # the open state flips; await the required focus restoration.
            until(
                "document.activeElement?.hasAttribute('data-terminal-files-trigger')",
                "Files modal restores its opening navigation focus",
            )
            after = js("""(() => {
              const host=document.querySelector('#terminal');
              const input=document.querySelector('#command-input');
              return {id:host.dataset.terminalId,
                rows:host.querySelector('.xterm-rows')?.childElementCount,
                draft:input.value,start:input.selectionStart,end:input.selectionEnd,
                open:!document.querySelector('#terminal-command-editor').hidden,
                selected:document.querySelector('.terminal-tabs a.active')?.dataset
                  .terminalActivityTab,
                focus:document.activeElement?.hasAttribute('data-terminal-files-trigger')};
            })()""")
            assert after["focus"], f"Files focus did not return: {after}"
            assert (after["id"], after["rows"], after["draft"],
                    after["start"], after["end"], after["open"], after["selected"]) == (
                initial["id"], initial["rows"], initial["draft"],
                initial["start"], initial["end"], initial["open"], initial["id"],
            ), after

            # The new menu module still owns exact state, progressive command
            # slots and unsaved edits; it cannot accidentally submit a command.
            menu_opened = js("""(() => {
              const menus=[...document.querySelectorAll('[data-workspace-run-menu]')];
              const menu=menus.find(m=>m.getClientRects().length>0);
              if(!menu)return false;
              menu.querySelector('summary').click();return menu.open;
            })()""")
            assert menu_opened, "quick-command menu was not discoverable"
            menus = js("""(() => {
              const menu=[...document.querySelectorAll('[data-workspace-run-menu]')]
                .find(m=>m.open);
              const cards=[...menu.querySelectorAll('[data-workspace-run-command-card]')];
              const card=cards.find(c=>!c.hidden);
              const command=card.querySelector('input[name="command"]');
              const name=card.querySelector('input[name="name"]');
              name.value='Local QA';command.value='printf safe-test';
              name.dispatchEvent(new Event('input',{bubbles:true}));
              command.dispatchEvent(new Event('input',{bubbles:true}));
              return {cards:cards.length,save:card.querySelector(
                '[data-workspace-run-command-save]').disabled,
                dirty:card.classList.contains('is-dirty')};
            })()""")
            assert menus["cards"] == 3 and menus["dirty"] and not menus["save"]
            js("""(() => {
              const menu=[...document.querySelectorAll('[data-workspace-run-menu]')]
                .find(m=>m.open);
              menu.querySelector('[data-workspace-run-command-cancel]').click();
              menu.querySelector('[data-workspace-run-close]').click();
            })()""")
            menu_after = js("""(() => {
              const menus=[...document.querySelectorAll('[data-workspace-run-menu]')];
              const selected=menus.find(m=>m.getClientRects().length>0);
              const card=selected.querySelector('[data-workspace-run-command-card]');
              const active=document.activeElement;
              return {closed:!selected.open,dirty:card.classList.contains('is-dirty'),
                command:card.querySelector('input[name="command"]').value,
                name:card.querySelector('input[name="name"]').value,
                focusSummary:active===selected.querySelector('summary'),
                active:{tag:active?.tagName||'',id:active?.id||'',
                  className:active?.className||'',text:(active?.textContent||'').trim()}};
            })()""")
            assert menu_after == {
                "closed": True, "dirty": False, "command": "", "name": "",
                "focusSummary": True,
                "active": menu_after["active"],
            }, menu_after
            assert not app.state.store.list_workspace_quick_commands(workspace["id"])

            # A full-document Output round trip must restore the exact editing
            # context without submitting or replaying the draft.
            roundtrip_before = js("""(() => {
              const input=document.querySelector('#command-input');
              input.focus();input.setSelectionRange(3,17,'forward');
              return {value:input.value,start:input.selectionStart,end:input.selectionEnd,
                direction:input.selectionDirection,
                open:!document.querySelector('#terminal-command-editor').hidden,
                terminal:document.querySelector('#terminal').dataset.terminalId,
                stored:[...Array(sessionStorage.length)].map((_,index)=>sessionStorage.key(index))};
            })()""")
            assert roundtrip_before["open"] is True
            assert any(key.startswith("termroom:command-draft:")
                       for key in roundtrip_before["stored"])
            assert any(key.startswith("termroom:command-editor-open:")
                       for key in roundtrip_before["stored"])
            output = js("""(() => {
              const element=document.querySelector('[data-terminal-output-link]');
              const rect=element.getBoundingClientRect();
              return {x:rect.x+rect.width/2,y:rect.y+rect.height/2,
                visible:element.getClientRects().length>0};
            })()""")
            assert output["visible"]
            for kind in ("mousePressed", "mouseReleased"):
                cdp("Input.dispatchMouseEvent", {
                    "type": kind, "x": output["x"], "y": output["y"],
                    "button": "left", "clickCount": 1,
                })
            until(
                "location.pathname.endsWith('/scrollback') && "
                "!!document.querySelector('.compact-back-link')",
                "Output full page",
            )
            history = js("""(() => {
              const back=document.querySelector('.compact-back-link');
              const rect=back.getBoundingClientRect();
              return {copy:document.querySelector('.page-copy').textContent,
                expected:window.TermroomI18n['scrollback.copy'],
                x:rect.x+rect.width/2,y:rect.y+rect.height/2,
                visible:back.getClientRects().length>0};
            })()""")
            assert history["copy"] == history["expected"]
            assert "tmux" in history["copy"] and "Codex" in history["copy"]
            assert history["visible"]
            for kind in ("mousePressed", "mouseReleased"):
                cdp("Input.dispatchMouseEvent", {
                    "type": kind, "x": history["x"], "y": history["y"],
                    "button": "left", "clickCount": 1,
                })
            until(
                "document.querySelector('#terminal')?.termroomControlsInput === true",
                "Terminal after Output round trip",
            )
            roundtrip_after = js("""(() => {
              const input=document.querySelector('#command-input');
              return {value:input.value,start:input.selectionStart,end:input.selectionEnd,
                direction:input.selectionDirection,
                open:!document.querySelector('#terminal-command-editor').hidden,
                terminal:document.querySelector('#terminal').dataset.terminalId,
                receipt:document.querySelector('#command-delivery').dataset.state};
            })()""")
            assert roundtrip_after == {
                "value": roundtrip_before["value"],
                "start": roundtrip_before["start"],
                "end": roundtrip_before["end"],
                "direction": roundtrip_before["direction"],
                "open": True,
                "terminal": roundtrip_before["terminal"],
                "receipt": "idle",
            }, roundtrip_after
            assert app.state.terminals.control.client_count(terminal["id"]) > 0

            # The complete mobile toolbar must remain operable at 320 CSS px,
            # including the emphasized New Terminal action. Copy mode reuses
            # the helper-key row and must not resize the Terminal viewport.
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 320, "height": 568,
                "deviceScaleFactor": 1, "mobile": True,
            })
            until("innerWidth === 320", "compact mobile viewport")
            js("""(() => {
              const copy=document.querySelector('#terminal-copy-mode');
              if(copy.getAttribute('aria-pressed') === 'true') copy.click();
              const editor=document.querySelector('#terminal-command-editor');
              if(!editor.hidden) document.querySelector('#close-command-editor').click();
            })()""")
            until(
                "document.querySelector('#terminal-command-editor').hidden",
                "compact command editor closed",
            )
            compact_before = js("""(() => {
              const selectors=[
                '.terminal-output-action', '#terminal-copy-mode',
                '.terminal-manage-menu > [data-popover-trigger]',
                '.terminal-new-button'
              ];
              const actions=selectors.map(selector=>{
                const element=document.querySelector(selector);
                const rect=element.getBoundingClientRect();
                return {selector,x:rect.x,right:rect.right,width:rect.width,
                  height:rect.height,visible:element.getClientRects().length>0};
              });
              const surface=document.querySelector('.terminal-scroll-surface')
                .getBoundingClientRect();
              const copy=document.querySelector('#terminal-copy-mode');
              const copyLabel=document.querySelector('.terminal-copy-mobile-label');
              return {viewport:innerWidth,actions,surfaceHeight:surface.height,
                copyWidth:copy.getBoundingClientRect().width,
                copyLabelDisplay:getComputedStyle(copyLabel).display,
                documentWidth:document.documentElement.scrollWidth};
            })()""")
            assert compact_before["documentWidth"] == compact_before["viewport"] == 320
            assert compact_before["copyWidth"] == 44
            assert compact_before["copyLabelDisplay"] == "none"
            assert all(
                action["visible"] and action["height"] >= 44
                and action["x"] >= -0.5
                and action["right"] <= compact_before["viewport"] + 0.5
                for action in compact_before["actions"]
            ), compact_before
            js("document.querySelector('#terminal-copy-mode').click()")
            until(
                "document.querySelector('#terminal-copy-mode')"
                ".getAttribute('aria-pressed') === 'true'",
                "compact copy mode",
            )
            compact_copy_height = js(
                "document.querySelector('.terminal-scroll-surface')"
                ".getBoundingClientRect().height"
            )
            assert abs(compact_copy_height - compact_before["surfaceHeight"]) < 1
            js("document.querySelector('#terminal-copy-mode').click()")

            # Failure-state actions use the same compact accessible toolbar.
            # Going offline must not push New Terminal beyond the 320 px edge.
            cdp("Network.emulateNetworkConditions", {
                "offline": True, "latency": 0,
                "downloadThroughput": 0, "uploadThroughput": 0,
                "connectionType": "none",
            })
            until(
                "!navigator.onLine && "
                "!document.querySelector('#terminal-reconnect').hidden",
                "compact offline state",
            )
            compact_offline = js("""(() => {
              const selectors=[
                '#terminal-reconnect', '.terminal-output-action',
                '#terminal-copy-mode',
                '.terminal-manage-menu > [data-popover-trigger]',
                '.terminal-new-button'
              ];
              return {viewport:innerWidth,actions:selectors.map(selector=>{
                const element=document.querySelector(selector);
                const rect=element.getBoundingClientRect();
                return {selector,x:rect.x,right:rect.right,width:rect.width,
                  height:rect.height,visible:element.getClientRects().length>0,
                  label:element.getAttribute('aria-label')};
              })};
            })()""")
            reconnect_action = compact_offline["actions"][0]
            assert reconnect_action["width"] == 44
            assert reconnect_action["label"] == js(
                "window.TermroomI18n['terminal.reconnect']"
            )
            assert all(
                action["visible"] and action["height"] >= 44
                and action["x"] >= -0.5
                and action["right"] <= compact_offline["viewport"] + 0.5
                for action in compact_offline["actions"]
            ), compact_offline
            cdp("Network.emulateNetworkConditions", {
                "offline": False, "latency": 0,
                "downloadThroughput": -1, "uploadThroughput": -1,
                "connectionType": "wifi",
            })
            until(
                "navigator.onLine && "
                "document.querySelector('#terminal')?.dataset.terminalReady === 'true'",
                "compact reconnect",
            )

            # Explicit sign-out is a privacy boundary: navigation persistence
            # must not expose Terminal drafts to the next login in this tab.
            js("document.querySelector('form[action=\"/logout\"]').requestSubmit()")
            until("location.pathname === '/login'", "explicit logout")
            remaining_command_state = js("""[...Array(sessionStorage.length)]
              .map((_,index)=>sessionStorage.key(index))
              .filter(key=>key?.startsWith('termroom:command-'))""")
            assert remaining_command_state == []
    finally:
        core.close()
        app.state.terminals._run_tmux(
            "kill-session", "-t", workspace["tmux_session"], check=False,
        )


@pytest.mark.skipif(
    not (shutil.which("google-chrome") and shutil.which("tmux")),
    reason="Real Chrome and isolated tmux required",
)
def test_real_terminal_files_preview_beside_terminal_keeps_live_screen(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    project = root / "qa"
    project.mkdir(parents=True)
    (project / "note.txt").write_text("preview body\n", encoding="utf-8")
    settings = Settings.create(
        root, state_dir=tmp_path / "state",
        login_password="workflow-only-password",
        access_token="workflow-only-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("qa")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    core = start_isolated_core(app)
    try:
        with httpx.Client(base_url=core.base_url) as client:
            login = client.post("/login", data={"password": "workflow-only-password"})
            assert login.status_code == 303
            cookie = client.cookies.get("termroom_session")
            assert cookie
        with open_chrome_page(tmp_path / "chrome-profile") as browser:
            cdp = browser.cdp
            js = browser.evaluate
            cdp("Page.enable")
            cdp("Page.bringToFront")
            cdp("Runtime.enable")
            cdp("Network.enable")
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 1440, "height": 900,
                "deviceScaleFactor": 1, "mobile": False,
            })
            assert cdp("Network.setCookie", {
                "name": "termroom_session", "value": cookie,
                "url": core.base_url + "/", "httpOnly": True,
            })["success"]
            terminal_url = (
                f"{core.base_url}/w/{workspace['id']}/terminal"
                f"?terminal={terminal['id']}"
            )

            def until(expression: str, stage: str, seconds: float = 12) -> Any:
                deadline = time.monotonic() + seconds
                last = None
                while time.monotonic() < deadline:
                    try:
                        last = js(expression)
                        if last:
                            return last
                    except AssertionError:
                        pass
                    time.sleep(0.08)
                raise AssertionError(f"Chrome preview stage {stage}: last={last!r}")

            cdp("Page.navigate", {"url": terminal_url})
            until(
                "document.readyState === 'complete' && "
                "document.querySelector('#terminal')?.dataset.terminalReady === 'true' && "
                "!!document.querySelector('[data-terminal-files-trigger]')",
                "terminal with files trigger",
            )
            surface = "document.querySelector('.terminal-scroll-surface').clientHeight"
            height0 = js(surface)
            js("document.querySelector('[data-terminal-files-trigger]').click()")
            until(
                "document.querySelector('[data-terminal-files-drawer]').open && "
                "document.querySelector('[data-terminal-files-list]').children.length > 0",
                "files drawer open with rows",
            )
            js("""(() => {
              const row = [...document.querySelectorAll('[data-terminal-files-list] li > a')]
                .find((a) => a.querySelector('small'));
              row.click();
            })()""")
            until(
                "(() => { const f = document.querySelector("
                "'[data-terminal-files-preview-frame]');"
                " return f && f.getAttribute('src')?.includes('/view/'); })()",
                "preview frame points at the bounded view",
            )
            state = js("""(() => ({
              previewing: document.querySelector('[data-terminal-files-drawer]')
                .dataset.previewing,
              frameHeight: document.querySelector(
                '[data-terminal-files-preview-frame]').getBoundingClientRect().height,
              listHidden: getComputedStyle(
                document.querySelector('[data-terminal-files-list]')).display === 'none',
              surface: document.querySelector('.terminal-scroll-surface').clientHeight,
            }))()""")
            assert state["previewing"] == "1", state
            assert state["listHidden"], state
            assert state["frameHeight"] >= 200, state
            assert state["surface"] == height0, state
            until(
                "(() => { const f = document.querySelector("
                "'[data-terminal-files-preview-frame]');"
                " return f.contentDocument && f.contentDocument.body"
                " && f.contentDocument.body.innerText.trim().length > 0; })()",
                "preview renders bounded content beside the terminal",
            )
            js("document.querySelector('[data-terminal-files-preview-back]').click()")
            until(
                "document.querySelector('[data-terminal-files-drawer]')"
                ".dataset.previewing === undefined && "
                "document.querySelector('[data-terminal-files-preview]').hidden",
                "back returns to the list without leaving the terminal",
            )
            js("document.querySelector('[data-terminal-files-close]').click()")
            until(
                "document.querySelector('[data-terminal-files-drawer]').open === false",
                "drawer closes",
            )
            assert js(surface) == height0, "drawer must restore the terminal size"
    finally:
        core.close()
        app.state.terminals._run_tmux(
            "kill-session", "-t", workspace["tmux_session"], check=False,
        )


@pytest.mark.skipif(
    not (shutil.which("google-chrome") and shutil.which("tmux")),
    reason="Real Chrome and isolated tmux required",
)
def test_real_terminal_output_links_open_verified_targets(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    project = root / "qa"
    (project / "reports").mkdir(parents=True)
    (project / "reports" / "note.txt").write_text(
        "alpha\nbeta two\n_gamma 3\n", encoding="utf-8",
    )
    settings = Settings.create(
        root, state_dir=tmp_path / "state",
        login_password="workflow-only-password",
        access_token="workflow-only-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("qa")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    core = start_isolated_core(app)
    try:
        with httpx.Client(base_url=core.base_url) as client:
            login = client.post("/login", data={"password": "workflow-only-password"})
            assert login.status_code == 303
            cookie = client.cookies.get("termroom_session")
            assert cookie
        with open_chrome_page(tmp_path / "chrome-profile") as browser:
            cdp = browser.cdp
            js = browser.evaluate
            cdp("Page.enable")
            cdp("Page.bringToFront")
            cdp("Runtime.enable")
            cdp("Network.enable")
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 1440, "height": 900,
                "deviceScaleFactor": 1, "mobile": False,
            })
            assert cdp("Network.setCookie", {
                "name": "termroom_session", "value": cookie,
                "url": core.base_url + "/", "httpOnly": True,
            })["success"]
            terminal_url = (
                f"{core.base_url}/w/{workspace['id']}/terminal"
                f"?terminal={terminal['id']}"
            )

            def until(expression: str, stage: str, seconds: float = 12) -> Any:
                deadline = time.monotonic() + seconds
                last = None
                while time.monotonic() < deadline:
                    try:
                        last = js(expression)
                        if last:
                            return last
                    except AssertionError:
                        pass
                    time.sleep(0.08)
                raise AssertionError(f"Chrome link stage {stage}: last={last!r}")

            visible = (
                "document.querySelector('#terminal').termroomGetVisibleText()"
            )

            def send_line(text: str, marker: str | None = None) -> None:
                # Plain keyboard into the focused xterm: no command frame,
                # no paste negotiation, so the live buffer keeps the lines.
                js(
                    "(() => { document.querySelector("
                    "'#terminal .xterm-helper-textarea')?.focus(); })()"
                )
                until(
                    "document.activeElement?.classList.contains("
                    "'xterm-helper-textarea')",
                    "terminal input owns keyboard focus",
                )
                time.sleep(0.2)
                landed = marker or text.split()[1]
                for attempt in range(2):
                    for char in text:
                        upper = char.upper()
                        code = f"Key{upper}" if upper.isalpha() else (
                            "Digit" + upper if upper.isdigit() else upper
                        )
                        cdp("Input.dispatchKeyEvent", {
                            "type": "char", "key": char, "code": code,
                            "text": char, "windowsVirtualKeyCode": ord(upper),
                        })
                    for kind in ("rawKeyDown", "keyUp"):
                        cdp("Input.dispatchKeyEvent", {
                            "type": kind, "key": "Enter", "code": "Enter",
                            "windowsVirtualKeyCode": 13,
                        })
                    try:
                        until(
                            f"({visible}).includes({json.dumps(landed)})",
                            f"line {text!r} landed (attempt {attempt})",
                            seconds=6,
                        )
                        return
                    except AssertionError:
                        continue
                raise AssertionError(f"line {text!r} never landed")

            def click_text(target: str) -> dict[str, float]:
                point = js("""(() => {
                  const target = """ + json.dumps(target) + """;
                  const host = document.querySelector('#terminal');
                  const buf = host.termroomFindControls.state().buf;
                  // Screen rows and the span that paints the target: the
                  // pointer must land on the cells the renderer drew.
                  const rows = [...document.querySelectorAll('.xterm-rows > div')];
                  for (let index = rows.length - 1; index >= 0; index -= 1) {
                    const row = rows[index];
                    const text = row.textContent || '';
                    const at = text.lastIndexOf(target);
                    if (at < 0) continue;
                    const spans = [...row.querySelectorAll('span')];
                    const span = spans.find((node) =>
                      (node.textContent || '').includes(target));
                    const rowRect = row.getBoundingClientRect();
                    const cellHeight = rowRect.height ||
                      (document.querySelector('.xterm-rows').getBoundingClientRect()
                        .height / buf.rows);
                    const anchor = span || row;
                    const anchorRect = anchor.getBoundingClientRect();
                    return {
                      x: anchorRect.left + anchorRect.width / 2,
                      y: rowRect.top + rowRect.height / 2,
                      left: anchorRect.left,
                      right: anchorRect.left + anchorRect.width,
                      top: rowRect.top,
                      cellWidth: anchorRect.width / target.length || 8,
                      cellHeight,
                      column: 0,
                    };
                  }
                  return null;
                })()""")
                assert point, f"visible line lacks {target!r}"
                # A real pointer arrives from elsewhere: the hover layer
                # skips a move that lands on the cell it already saw.
                cdp("Input.dispatchMouseEvent", {
                    "type": "mouseMoved", "x": point["x"], "y": point["y"] - 40,
                })
                time.sleep(0.05)
                cdp("Input.dispatchMouseEvent", {
                    "type": "mouseMoved", "x": point["x"], "y": point["y"],
                })
                time.sleep(0.05)
                cdp("Input.dispatchMouseEvent", {
                    "type": "mouseMoved", "x": point["x"], "y": point["y"],
                })
                time.sleep(0.05)
                for kind, buttons in (
                    ("mousePressed", 1), ("mouseReleased", 0),
                ):
                    cdp("Input.dispatchMouseEvent", {
                        "type": kind, "x": point["x"], "y": point["y"],
                        "button": "left", "buttons": buttons, "clickCount": 1,
                    })
                return point

            def drag_text(target: str, first: int, last: int) -> str:
                point = click_text(target)
                y = point["y"]
                start = point["left"] + 2
                end = point["right"] - 2
                # tmux keeps mouse mode on, so xterm forwards plain drags
                # to the pane; the shifted drag is the person's selection.
                cdp("Input.dispatchMouseEvent", {
                    "modifiers": 8, "type": "mousePressed", "x": start, "y": y,
                    "button": "left", "buttons": 1, "clickCount": 1,
                })
                steps = 7
                for step in range(1, steps + 1):
                    x = start + (end - start) * step / steps
                    cdp("Input.dispatchMouseEvent", {
                        "modifiers": 8, "type": "mouseMoved", "x": x, "y": y,
                        "button": "left", "buttons": 1,
                    })
                    time.sleep(0.025)
                cdp("Input.dispatchMouseEvent", {
                    "modifiers": 8, "type": "mouseReleased", "x": end, "y": y,
                    "button": "left", "buttons": 0, "clickCount": 1,
                })
                return js(
                    "document.querySelector('#terminal').termroomGetSelection()"
                )

            def pane_history() -> str:
                cp = app.state.terminals._run_tmux(
                    "capture-pane", "-t", workspace["tmux_session"], "-p",
                )
                text = cp if isinstance(cp, str) else (cp.stdout or "")
                return "\n".join(text.splitlines()[:-1])

            cdp("Page.navigate", {"url": terminal_url})
            until(
                "document.readyState === 'complete' && "
                "document.querySelector('#terminal')?.dataset.terminalReady === 'true' && "
                "!!document.querySelector('#terminal-find')",
                "terminal with links wired",
            )
            js("document.querySelector('#terminal .xterm-helper-textarea')?.focus()")
            until(
                "document.activeElement?.classList.contains('xterm-helper-textarea')",
                "terminal input owns keyboard focus",
            )
            # Capture the browser side effects instead of trusting them:
            # window.open records the URL, clipboard records the text.
            js("""(() => {
              window.__opened = [];
              window.open = (url) => { window.__opened.push(url); return { focus() {} }; };
              Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: { writeText: (text) => {
                  window.__copied.push(text);
                  return Promise.resolve();
                } },
              });
              window.__copied = [];
            })()""")
            send_line("echo reports/note.txt")
            send_line("echo reports/note.txt:2")
            send_line("echo reports/gone.txt")
            send_line("echo http://localhost:9/deep")
            send_line("echo https://example.invalid/open")
            send_line(
                "printf '\\033]8;;https://example.invalid/osc\\007osc-label\\033]8;;\\007\\n'",
                marker="osc-label",
            )
            hist0 = pane_history()

            # Ordinary selection still works across a link row.
            selection = drag_text("osc-label", 0, 9)
            plain = drag_text("echo", 0, 4)
            assert "osc" in selection, (
                f"drag selection must survive the link row, got {selection!r}"
                f" plain={plain!r}"
            )
            js("document.querySelector('#terminal').termroomResumeTyping()")

            # The printed URL opens through the browser on click.
            click_text("https://example.invalid/open")
            until(
                "window.__opened.includes('https://example.invalid/open')",
                "printed URL opened on click",
            )
            # OSC 8 hyperlink opens through the browser, never on its own.
            click_text("osc-label")
            until(
                "window.__opened.includes('https://example.invalid/osc')",
                "OSC 8 link opened on click",
            )
            # Loopback printed by the pane is copied, not browser-navigated.
            click_text("http://localhost:9/deep")
            until(
                "window.__copied.includes('http://localhost:9/deep')",
                "loopback link copied with explanation",
            )
            assert not js(
                "window.__opened.includes('http://localhost:9/deep')",
            ), "loopback must not navigate the browser"

            # A missing path stays text: status explains, drawer untouched.
            click_text("reports/gone.txt")
            until(
                "document.querySelector('#command-meta').textContent"
                ".includes('No such file')",
                "missing path reported",
            )
            assert js(
                "document.querySelector('[data-terminal-files-drawer]')"
                ".dataset.previewing === undefined",
            ), "missing path must not open a preview"

            # The verified file opens the existing preview beside the pane.
            click_text("reports/note.txt:2")
            until(
                "(() => { const f = document.querySelector("
                "'[data-terminal-files-preview-frame]');"
                " return document.querySelector('[data-terminal-files-drawer]')"
                ".dataset.previewing === '1'"
                " && f.getAttribute('src')?.includes('line=2'); })()",
                "file:line opens the bounded view at the line",
            )
            until(
                "(() => { const f = document.querySelector("
                "'[data-terminal-files-preview-frame]');"
                " return f.contentDocument?.querySelector("
                "'.file-text-preview-line')?.textContent?.trim() === 'beta two'; })()",
                "the validated line is highlighted, not fabricated",
            )
            js("document.querySelector('[data-terminal-files-preview-back]').click()")
            until(
                "document.querySelector('[data-terminal-files-drawer]')"
                ".dataset.previewing === undefined",
                "preview returns to the list",
            )
            js("document.querySelector('[data-terminal-files-close]').click()")
            until(
                "document.querySelector('[data-terminal-files-drawer]').open === false",
                "drawer closes before the next link",
            )
            click_text("reports/note.txt")
            until(
                "(() => { const f = document.querySelector("
                "'[data-terminal-files-preview-frame]');"
                " return f.contentDocument?.body?.innerText"
                ".includes('alpha'); })()",
                "plain file path previews the file",
            )

            # A delayed resolution must not open after a Terminal switch.
            js("""(() => {
              const original = window.fetch;
              window.__slowFetch = true;
              window.fetch = (input, init) => new Promise((resolve) => {
                original(input, init).then(
                  (value) => window.__slowFetch
                    ? setTimeout(() => resolve(value), 700)
                    : resolve(value),
                );
              });
            })()""")
            js("document.querySelector('[data-terminal-files-preview-back]').click()")
            js("document.querySelector('[data-terminal-files-close]').click()")
            until(
                "document.querySelector('[data-terminal-files-drawer]').open === false",
                "drawer closes before the stale switch",
            )
            click_text("reports/note.txt:2")
            time.sleep(0.15)
            js("""(() => {
              window.__sw = 0;
              window.addEventListener('termroom:terminal-switching',
                () => { window.__sw += 1; });
            })()""")
            js("document.querySelector('.terminal-new-button').click()")
            time.sleep(0.2)
            js("document.querySelector('#terminal-new-popover')?.requestSubmit()")
            time.sleep(0.6)
            until(
                "document.querySelector('#terminal')?.dataset.terminalId"
                " !== " + json.dumps(terminal["id"]),
                "second terminal becomes active",
            )
            time.sleep(1.0)
            assert js(
                "document.querySelector('[data-terminal-files-drawer]')"
                ".dataset.previewing === undefined",
            ), "stale resolution opened after the Terminal switch"
            js("window.__slowFetch = false")

            # No click ever wrote the pane.
            assert pane_history() == hist0, "link activation wrote the PTY"
    finally:
        core.close()
        app.state.terminals._run_tmux(
            "kill-session", "-t", workspace["tmux_session"], check=False,
        )


@pytest.mark.skipif(
    not (shutil.which("google-chrome") and shutil.which("tmux")),
    reason="Real Chrome and isolated tmux required",
)
def test_real_terminal_find_scans_buffer_without_touching_pty(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    project = root / "qa"
    project.mkdir(parents=True)
    settings = Settings.create(
        root, state_dir=tmp_path / "state",
        login_password="workflow-only-password",
        access_token="workflow-only-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("qa")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    core = start_isolated_core(app)
    try:
        with httpx.Client(base_url=core.base_url) as client:
            login = client.post("/login", data={"password": "workflow-only-password"})
            assert login.status_code == 303
            cookie = client.cookies.get("termroom_session")
            assert cookie
        with open_chrome_page(tmp_path / "chrome-profile") as browser:
            cdp = browser.cdp
            js = browser.evaluate
            cdp("Page.enable")
            cdp("Page.bringToFront")
            cdp("Runtime.enable")
            cdp("Network.enable")
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 1440, "height": 900,
                "deviceScaleFactor": 1, "mobile": False,
            })
            assert cdp("Network.setCookie", {
                "name": "termroom_session", "value": cookie,
                "url": core.base_url + "/", "httpOnly": True,
            })["success"]
            terminal_url = (
                f"{core.base_url}/w/{workspace['id']}/terminal"
                f"?terminal={terminal['id']}"
            )

            def until(expression: str, stage: str, seconds: float = 12) -> Any:
                deadline = time.monotonic() + seconds
                last = None
                while time.monotonic() < deadline:
                    try:
                        last = js(expression)
                        if last:
                            return last
                    except AssertionError:
                        pass
                    time.sleep(0.08)
                raise AssertionError(f"Chrome find stage {stage}: last={last!r}")

            def send_line(text: str) -> None:
                # Plain keyboard into the focused xterm: no command frame,
                # no paste negotiation, so the live buffer keeps the lines.
                js(
                    "(() => { document.querySelector("
                    "'#terminal .xterm-helper-textarea')?.focus(); })()"
                )
                until(
                    "document.activeElement?.classList.contains("
                    "'xterm-helper-textarea')",
                    "terminal input owns keyboard focus",
                )
                time.sleep(0.3)
                key = text.split()[1]
                for attempt in range(2):
                    for char in text:
                        upper = char.upper()
                        code = f"Key{upper}" if upper.isalpha() else (
                            "Digit" + upper if upper.isdigit() else upper
                        )
                        cdp("Input.dispatchKeyEvent", {
                            "type": "char", "key": char, "code": code,
                            "text": char, "windowsVirtualKeyCode": ord(upper),
                        })
                    for kind in ("rawKeyDown", "keyUp"):
                        cdp("Input.dispatchKeyEvent", {
                            "type": kind, "key": "Enter", "code": "Enter",
                            "windowsVirtualKeyCode": 13,
                        })
                    try:
                        until(
                            f"({visible}).includes({json.dumps(key)})",
                            f"line {text!r} landed (attempt {attempt})",
                            seconds=6,
                        )
                        return
                    except AssertionError:
                        continue
                raise AssertionError(f"line {text!r} never landed")

            def type_query(text: str) -> None:
                js(
                    "((value) => {"
                    " const input = document.querySelector('#terminal-find-input');"
                    " input.value = value;"
                    " input.dispatchEvent(new Event('input', { bubbles: true }));"
                    " })(" + json.dumps(text) + ")"
                )

            def pane_history() -> str:
                cp = app.state.terminals._run_tmux(
                    "capture-pane", "-t", workspace["tmux_session"], "-p",
                )
                text = cp if isinstance(cp, str) else (cp.stdout or "")
                # The tmux status line carries a ticking clock; compare
                # everything above it.
                return "\n".join(text.splitlines()[:-1])

            visible = (
                "document.querySelector('#terminal').termroomGetVisibleText()"
            )

            cdp("Page.navigate", {"url": terminal_url})
            until(
                "document.readyState === 'complete' && "
                "document.querySelector('#terminal')?.dataset.terminalReady === 'true' && "
                "!!document.querySelector('#terminal-find')",
                "terminal with find entrypoint",
            )
            js("document.querySelector('#terminal .xterm-helper-textarea')?.focus()")
            until(
                "document.activeElement?.classList.contains('xterm-helper-textarea')",
                "terminal input owns keyboard focus",
            )
            send_line("echo FINDME-7 > /dev/null")
            until(
                f"({visible}).includes('FINDME-7')", "marker on screen",
            )
            pane = app.state.terminals._run_tmux(
                "capture-pane", "-t", workspace["tmux_session"], "-p",
            )
            pane_text = pane if isinstance(pane, str) else (
                getattr(pane, "stdout", "") or ""
            )
            assert "FINDME-7" in pane_text, (
                f"pane lacks marker: {pane_text[-200:]!r}"
            )
            hist0 = pane_history()
            for kind in ("rawKeyDown", "keyUp"):
                cdp("Input.dispatchKeyEvent", {
                    "type": kind, "key": "f", "code": "KeyF",
                    "windowsVirtualKeyCode": 70, "modifiers": 2,
                })
            until(
                "!document.querySelector('#terminal-find-bar').hidden && "
                "document.querySelector('#terminal-find')?.getAttribute("
                "'aria-pressed') === 'true'",
                "find bar open via Ctrl+F",
            )
            assert js(
                "document.activeElement?.id === 'terminal-find-input'",
            ), "find bar must own focus for the person typing"
            type_query("FINDME-7")
            probe = js("""(() => ({
              count: document.querySelector('#terminal-find-count').textContent,
              delivery: document.querySelector('#command-delivery')
                ?.dataset.state,
              state: document.querySelector('#terminal')
                .termroomFindControls?.state(),
            }))()""")
            # The command line may wrap into one or two hit rows; the count
            # names the position first and next/prev must cycle over them.
            until(
                "document.querySelector('#terminal-find-count').textContent"
                ".startsWith('1/')",
                f"hits counted, state at query={probe!r}",
            )
            assert js(f"({visible}).includes('FINDME-7')"), (
                "viewport must jump to the hit without PTY writes"
            )
            counted = js(
                "document.querySelector('#terminal-find-count').textContent"
            )
            js("document.querySelector('#terminal-find-next').click()")
            js("document.querySelector('#terminal-find-prev').click()")
            assert js(
                "document.querySelector('#terminal-find-count').textContent"
            ) == counted
            js(
                "(() => { const input = document.querySelector("
                "'#terminal-find-input');"
                " input.dispatchEvent(new KeyboardEvent('keydown',"
                " { key: 'Escape', code: 'Escape', bubbles: true,"
                " cancelable: true })); })()"
            )
            until(
                "document.querySelector('#terminal-find-bar').hidden && "
                "document.activeElement?.classList.contains('xterm-helper-textarea')",
                "find closes back into the terminal",
            )
            # The pane capture grew only when the shell ran something: find
            # scrolled, counted and closed without leaking bytes to the PTY.
            assert pane_history() == hist0, "find wrote the pane"
            send_line("echo PTY-GUARD")
            until(
                f"({visible}).includes('PTY-GUARD')", "guard line runs",
            )
            lines = js(f"({visible}).split('\\n').map(line=>line.trim())")
            assert any(
                ln.split("✔")[0].strip().endswith("echo PTY-GUARD")
                for ln in lines
            ), lines[:4]
            assert "PTY-GUARD" in pane_history(), "guard never reached the pane"
            assert js(
                "document.querySelector('#terminal-find-bar').hidden",
            )
    finally:
        core.close()
        app.state.terminals._run_tmux(
            "kill-session", "-t", workspace["tmux_session"], check=False,
        )


@pytest.mark.skipif(
    not (shutil.which("google-chrome") and shutil.which("tmux")),
    reason="Real Chrome and isolated tmux required",
)
def test_real_terminal_transfer_uploads_and_inserts_path(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    project = root / "qa"
    (project / "reports").mkdir(parents=True)
    (project / "reports" / "note.txt").write_text("alpha\n", encoding="utf-8")
    picked = tmp_path / "픽업 노트.txt"
    picked.write_text("PICKED\n", encoding="utf-8")
    settings = Settings.create(
        root, state_dir=tmp_path / "state",
        login_password="workflow-only-password",
        access_token="workflow-only-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("qa")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    core = start_isolated_core(app)
    dropped_path = project / "reports" / "결과 노트.txt"
    picked_path = project / "픽업 노트.txt"
    cancelled_path = project / "reports" / "취소 노트.txt"
    try:
        with httpx.Client(base_url=core.base_url) as client:
            login = client.post("/login", data={"password": "workflow-only-password"})
            assert login.status_code == 303
            cookie = client.cookies.get("termroom_session")
            assert cookie
        with open_chrome_page(tmp_path / "chrome-profile") as browser:
            cdp = browser.cdp
            js = browser.evaluate
            cdp("Page.enable")
            cdp("Page.bringToFront")
            cdp("Runtime.enable")
            cdp("Network.enable")
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 1440, "height": 900,
                "deviceScaleFactor": 1, "mobile": False,
            })
            assert cdp("Network.setCookie", {
                "name": "termroom_session", "value": cookie,
                "url": core.base_url + "/", "httpOnly": True,
            })["success"]
            terminal_url = (
                f"{core.base_url}/w/{workspace['id']}/terminal"
                f"?terminal={terminal['id']}"
            )

            def until(expression: str, stage: str, seconds: float = 12) -> Any:
                deadline = time.monotonic() + seconds
                last = None
                while time.monotonic() < deadline:
                    try:
                        last = js(expression)
                        if last:
                            return last
                    except AssertionError:
                        pass
                    time.sleep(0.08)
                raise AssertionError(f"Chrome transfer stage {stage}: last={last!r}")

            def pane_history() -> str:
                cp = app.state.terminals._run_tmux(
                    "capture-pane", "-t", workspace["tmux_session"], "-p",
                )
                text = cp if isinstance(cp, str) else (cp.stdout or "")
                lines = text.splitlines()[:-1]  # tmux status line carries a clock
                # The shell right prompt repaints its clock on any refit;
                # typed text would sit between the path and the padding.
                if lines:
                    lines[-1] = lines[-1].split("  ")[0]
                return "\n".join(lines)

            def pane_settled() -> str:
                # The shell right prompt repaints during a refit: compare
                # only after two consecutive captures agree.
                history = pane_history()
                for _ in range(10):
                    time.sleep(0.4)
                    again = pane_history()
                    if again == history:
                        return history
                    history = again
                return history

            def drop_files(name: str, content: str) -> dict[str, Any]:
                return js(
                    """(() => {
                      const dt = new DataTransfer();
                      dt.items.add(new File([CONTENT], NAME, { type: 'text/plain' }));
                      const host = document.querySelector('#terminal');
                      const over = new DragEvent('dragover',
                        { bubbles: true, cancelable: true });
                      Object.defineProperty(over, 'dataTransfer', { value: dt });
                      host.dispatchEvent(over);
                      const highlighted =
                        host.classList.contains('terminal-drop-target');
                      const drop = new DragEvent('drop',
                        { bubbles: true, cancelable: true });
                      Object.defineProperty(drop, 'dataTransfer', { value: dt });
                      host.dispatchEvent(drop);
                      return {
                        open: document.querySelector('#terminal-upload-dialog').open,
                        prevented: drop.defaultPrevented,
                        highlighted,
                        cleared: !host.classList.contains('terminal-drop-target'),
                      };
                    })()"""
                    .replace("CONTENT", json.dumps(content))
                    .replace("NAME", json.dumps(name))
                )

            def type_draft(text: str) -> None:
                js("document.querySelector('#open-command-editor').click()")
                until(
                    "document.querySelector('#terminal-command-editor')?.hidden === false",
                    "command editor opens",
                )
                js("document.querySelector('#command-input').focus()")
                until(
                    "document.activeElement?.id === 'command-input'",
                    "draft owns keyboard focus",
                )
                for char in text:
                    upper = char.upper()
                    code = f"Key{upper}" if upper.isalpha() else upper
                    cdp("Input.dispatchKeyEvent", {
                        "type": "char", "key": char, "code": code,
                        "text": char, "windowsVirtualKeyCode": ord(upper),
                    })

            cdp("Page.navigate", {"url": terminal_url})
            until(
                "document.querySelector('#terminal')?.dataset.terminalReady === 'true'",
                "terminal with transfer wired",
            )
            type_draft("cat ")
            js("""(() => {
              window.__copied = [];
              Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: { writeText: (text) => {
                  window.__copied.push(text);
                  return Promise.resolve();
                } },
              });
            })()""")
            hist0 = pane_settled()

            # A dropped file claims the dialog: sizes visible, root shown.
            state = drop_files("결과 노트.txt", "BODY\n")
            assert state == {
                "open": True, "prevented": True,
                "highlighted": True, "cleared": True,
            }, state
            until(
                "document.querySelector('[data-terminal-upload-names]')"
                ".textContent.includes('결과 노트.txt')",
                "dropped name is listed",
            )
            until(
                "document.querySelector('[data-terminal-upload-path]')"
                ".textContent === 'qa'",
                "workspace root is the shown default",
            )
            # The destination is an existing folder inside this Workspace.
            until(
                "[...document.querySelector('[data-terminal-upload-dest]').options]"
                ".some((option) => option.value === 'reports')",
                "existing folders are offered",
            )
            js("""(() => {
              const select = document.querySelector('[data-terminal-upload-dest]');
              select.value = 'reports';
              select.dispatchEvent(new Event('change'));
            })()""")
            until(
                "document.querySelector('[data-terminal-upload-path]')"
                ".textContent === 'reports'",
                "chosen folder becomes the destination",
            )

            # Confirm uploads; the result row offers the confirmed path.
            js("document.querySelector('[data-terminal-upload-confirm]').click()")
            until(
                "document.querySelector('[data-terminal-upload-results] code')"
                "?.textContent === 'reports/결과 노트.txt'",
                "bytes land and the path appears",
            )
            assert dropped_path.read_text(encoding="utf-8") == "BODY\n"

            # Insert places the literal path at the draft cursor; never runs.
            js("document.querySelector('[data-terminal-upload-results]"
               " [data-terminal-transfer-insert]').click()")
            until(
                "document.querySelector('#command-input').value"
                " === 'cat reports/결과 노트.txt'",
                "path inserts at the draft cursor",
            )
            state = js("""(() => ({
              caret: document.querySelector('#command-input').selectionStart,
              meta: document.querySelector('#command-meta').textContent,
              delivery: document.querySelector('#command-delivery').hidden,
            }))()""")
            assert state["caret"] == len("cat reports/결과 노트.txt"), state
            assert "reports/결과 노트.txt" in state["meta"], state
            assert state["delivery"] is True, state
            assert pane_settled() == hist0, "insertion wrote the PTY"

            # Copy path writes the exact path to the real clipboard surface.
            js("document.querySelector('[data-terminal-upload-results]"
               " [data-terminal-transfer-copy]').click()")
            until(
                "window.__copied.includes('reports/결과 노트.txt')",
                "path copies to the clipboard",
            )
            js("document.querySelector('[data-terminal-upload-close]').click()")
            until(
                "document.querySelector('#terminal-upload-dialog').open === false",
                "dialog closes",
            )

            # The same name conflicts: sizes shown, explicit overwrite only.
            drop_files("결과 노트.txt", "SECOND\n")
            until(
                "document.querySelector('[data-terminal-upload-path]')"
                ".textContent === 'reports'",
                "destination persists for the next drop",
            )
            js("document.querySelector('[data-terminal-upload-confirm]').click()")
            until(
                "document.querySelector('[data-terminal-upload-confirm]')"
                ".textContent === 'Overwrite'"
                " && !document.querySelector('[data-terminal-upload-conflicts]')"
                ".hidden",
                "conflict review replaces the confirm action",
            )
            conflicts = js(
                "document.querySelector('[data-terminal-upload-conflicts]')"
                ".textContent"
            )
            assert "5 B" in conflicts, conflicts
            js("document.querySelector('[data-terminal-upload-confirm]').click()")
            until(
                "document.querySelector('[data-terminal-upload-results] code')"
                "?.textContent === 'reports/결과 노트.txt'",
                "overwrite uploads the new bytes",
            )
            assert dropped_path.read_text(encoding="utf-8") == "SECOND\n"

            # Declining the conflict leaves the existing file untouched.
            drop_files("결과 노트.txt", "THIRD\n")
            js("document.querySelector('[data-terminal-upload-confirm]').click()")
            until(
                "document.querySelector('[data-terminal-upload-confirm]')"
                ".textContent === 'Overwrite'",
                "second conflict is reviewed",
            )
            js("document.querySelector('[data-terminal-upload-close]').click()")
            until(
                "document.querySelector('#terminal-upload-dialog').open === false",
                "declined dialog closes",
            )
            assert dropped_path.read_text(encoding="utf-8") == "SECOND\n"
            assert not cancelled_path.exists()

            # Cancelling mid-upload reports the truth, partial or none.
            drop_files("취소 노트.txt", "X" * 2_000_000)
            js("document.querySelector('[data-terminal-upload-confirm]').click()")
            time.sleep(0.15)
            js("document.querySelector('[data-terminal-upload-cancel]').click()")
            until(
                "document.querySelector('[data-terminal-upload-status]')"
                ".textContent.includes('ancel')"
                " || document.querySelector('[data-terminal-upload-results]')"
                ".children.length > 0",
                "cancelled or landed state becomes visible",
            )
            state = js("""(() => ({
              status: document.querySelector('[data-terminal-upload-status]')
                .textContent,
              results: document.querySelector('[data-terminal-upload-results]')
                .children.length,
            }))()""")
            if state["results"]:
                assert cancelled_path.read_text(encoding="utf-8") == "X" * 2_000_000
            else:
                assert "ancel" in state["status"], state
                assert not cancelled_path.exists()
            js("document.querySelector('[data-terminal-upload-close]').click()")
            until(
                "document.querySelector('#terminal-upload-dialog').open === false",
                "cancelled dialog closes",
            )

            # The picker button is the same flow without a drag.
            doc = cdp("DOM.getDocument")
            node = cdp("DOM.querySelector", {
                "nodeId": doc["root"]["nodeId"],
                "selector": "#terminal-upload-input",
            })
            cdp("DOM.setFileInputFiles", {
                "files": [str(picked)], "nodeId": node["nodeId"],
            })
            js("document.querySelector('#terminal-upload-input')"
               ".dispatchEvent(new Event('change'))")
            until(
                "document.querySelector('#terminal-upload-dialog').open"
                " && document.querySelector('[data-terminal-upload-names]')"
                ".textContent.includes('픽업 노트.txt')",
                "picked file opens the same dialog",
            )
            js("document.querySelector('[data-terminal-upload-up]').click()")
            until(
                "document.querySelector('[data-terminal-upload-path]')"
                ".textContent === 'qa'",
                "up returns to the workspace root",
            )
            js("document.querySelector('[data-terminal-upload-confirm]').click()")
            until(
                "document.querySelector('[data-terminal-upload-results] code')"
                "?.textContent === '픽업 노트.txt'",
                "picked file uploads to the chosen folder",
            )
            assert picked_path.read_text(encoding="utf-8") == "PICKED\n"
            js("document.querySelector('[data-terminal-upload-close]').click()")
            until(
                "document.querySelector('#terminal-upload-dialog').open === false",
                "picked dialog closes",
            )

            # A text or selection drop keeps its Terminal meaning.
            state = js("""(() => {
              const dt = new DataTransfer();
              dt.setData('text/plain', 'echo hi');
              const host = document.querySelector('#terminal');
              const drop = new DragEvent('drop',
                { bubbles: true, cancelable: true });
              Object.defineProperty(drop, 'dataTransfer', { value: dt });
              host.dispatchEvent(drop);
              return {
                open: document.querySelector('#terminal-upload-dialog').open,
                draft: document.querySelector('#command-input').value,
              };
            })()""")
            assert state == {
                "open": False, "draft": "cat reports/결과 노트.txt",
            }, state

            # The drawer preview head acts on the verified path only.
            js("document.querySelector('[data-terminal-files-trigger]').click()")
            until(
                "document.querySelector('[data-terminal-files-drawer]').open === true",
                "drawer opens",
            )
            until(
                "[...document.querySelectorAll('[data-terminal-files-list] a')]"
                ".some((link) => (link.textContent || '')"
                ".includes('픽업 노트.txt'))",
                "drawer lists the picked file",
            )
            js("""(() => {
              const rows = [...document.querySelectorAll(
                '[data-terminal-files-list] a')];
              const row = rows.find((link) =>
                (link.textContent || '').includes('픽업 노트.txt'));
              row.click();
            })()""")
            until(
                "document.querySelector('[data-terminal-files-drawer]')"
                ".dataset.previewing === '1'",
                "preview opens beside the terminal",
            )
            state = js("""(() => ({
              copy: document.querySelector('[data-terminal-files-copy-path]')
                .getAttribute('data-terminal-transfer-path'),
              insert: document.querySelector('[data-terminal-files-insert-path]')
                .getAttribute('data-terminal-transfer-path'),
            }))()""")
            assert state == {
                "copy": "픽업 노트.txt",
                "insert": "픽업 노트.txt",
            }, state
            js("document.querySelector('[data-terminal-files-insert-path]').click()")
            until(
                "document.querySelector('#command-input').value"
                ".endsWith('픽업 노트.txt')"
                " && document.querySelector('#command-input').value"
                ".includes('cat reports/결과 노트.txt')"
                " && document.querySelector('#command-input').value"
                ".length > 'cat reports/결과 노트.txt'.length",
                "preview inserts the path again",
            )
            js("document.querySelector('[data-terminal-files-copy-path]').click()")
            until(
                "window.__copied.includes('픽업 노트.txt')",
                "preview copies the path again",
            )
            js("document.querySelector('[data-terminal-files-close]').click()")
            until(
                "document.querySelector('[data-terminal-files-drawer]')"
                ".open === false",
                "drawer closes",
            )

            # Nothing ever wrote the pane and nothing ran by itself.
            assert pane_settled() == hist0, "transfer wrote the PTY"
            state = js("""(() => ({
              draft: document.querySelector('#command-input').value,
              delivery: document.querySelector('#command-delivery').hidden,
            }))()""")
            assert state["delivery"] is True, state
            assert state["draft"].endswith("픽업 노트.txt"), state
    finally:
        core.close()
        app.state.terminals._run_tmux(
            "kill-session", "-t", workspace["tmux_session"], check=False,
        )


@pytest.mark.skipif(
    not (shutil.which("google-chrome") and shutil.which("tmux")),
    reason="Real Chrome and isolated tmux required",
)
def test_real_terminal_navigation_finds_output_and_runs_saved_command(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    project = root / "qa"
    project.mkdir(parents=True)
    (project / "README.md").write_text("hello\n", encoding="utf-8")
    settings = Settings.create(
        root, state_dir=tmp_path / "state",
        login_password="workflow-only-password",
        access_token="workflow-only-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("qa")
    first = app.state.terminals.ensure_workspace(workspace)[0]
    core = start_isolated_core(app)
    try:
        with httpx.Client(base_url=core.base_url) as client:
            login = client.post("/login", data={"password": "workflow-only-password"})
            assert login.status_code == 303
            cookie = client.cookies.get("termroom_session")
            assert cookie
        with open_chrome_page(tmp_path / "chrome-profile") as browser:
            cdp = browser.cdp
            js = browser.evaluate
            cdp("Page.enable")
            cdp("Page.bringToFront")
            cdp("Runtime.enable")
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 1440, "height": 900,
                "deviceScaleFactor": 1, "mobile": False,
            })
            assert cdp("Network.setCookie", {
                "name": "termroom_session", "value": cookie,
                "url": core.base_url + "/", "httpOnly": True,
            })["success"]
            terminal_url = (
                f"{core.base_url}/w/{workspace['id']}/terminal"
                f"?terminal={first['id']}"
            )

            def until(expression: str, stage: str, seconds: float = 12) -> Any:
                deadline = time.monotonic() + seconds
                last = None
                while time.monotonic() < deadline:
                    try:
                        last = js(expression)
                        if last:
                            return last
                    except AssertionError:
                        pass
                    time.sleep(0.08)
                raise AssertionError(f"Chrome nav stage {stage}: last={last!r}")

            def open_terminal_ready(url: str, stage: str) -> None:
                # A wedged load leaves the page half-composed; one retry with
                # a fresh navigation covers it without weakening the stages.
                expression = (
                    "document.querySelector('#terminal')"
                    "?.dataset.terminalReady === 'true'"
                )
                for attempt in range(2):
                    cdp("Page.navigate", {"url": url})
                    try:
                        until(expression, stage, seconds=15)
                        return
                    except AssertionError:
                        if attempt == 1:
                            raise
                        time.sleep(0.5)

            def press_enter() -> None:
                # Chrome activates summary/button on the Enter keyDown once
                # the event carries its text; a bare rawKeyDown does not.
                for kind in ("keyDown", "keyUp"):
                    event = {
                        "type": kind, "key": "Enter", "code": "Enter",
                        "windowsVirtualKeyCode": 13,
                    }
                    if kind == "keyDown":
                        event["text"] = "\r"
                        event["unmodifiedText"] = "\r"
                    cdp("Input.dispatchKeyEvent", event)

            def window_history(terminal_id: str) -> str:
                term = app.state.store.get_terminal(terminal_id)
                cp = app.state.terminals._run_tmux(
                    "capture-pane", "-p", "-S", "-100",
                    "-t", str(term["tmux_window"]),
                )
                text = cp if isinstance(cp, str) else (cp.stdout or "")
                lines = text.splitlines()
                # The shell right prompt repaints its clock on any refit;
                # typed output would sit before the first double space.
                if lines:
                    lines[-1] = lines[-1].split("  ")[0]
                return "\n".join(lines)

            def settled_history(terminal_id: str) -> str:
                history = window_history(terminal_id)
                for _ in range(10):
                    time.sleep(0.4)
                    again = window_history(terminal_id)
                    if again == history:
                        return history
                    history = again
                return history

            def tabs() -> list[dict[str, str]]:
                return js(
                    "[...document.querySelectorAll('[data-terminal-switch]')]"
                    ".map((tab) => ({ id: tab.dataset.terminalSwitch,"
                    " name: tab.dataset.terminalName }))"
                )

            def open_composer() -> None:
                if js("document.querySelector('#terminal-command-editor')?.hidden !== false"):
                    js("document.querySelector('#open-command-editor').click()")
                until(
                    "document.querySelector('#terminal-command-editor')?.hidden === false",
                    "command composer opens",
                )

            def type_draft(text: str) -> None:
                open_composer()
                js("document.querySelector('#command-input').focus()")
                until(
                    "document.activeElement?.id === 'command-input'",
                    "draft owns keyboard focus",
                )
                for char in text:
                    upper = char.upper()
                    code = f"Key{upper}" if upper.isalpha() else upper
                    cdp("Input.dispatchKeyEvent", {
                        "type": "char", "key": char, "code": code,
                        "text": char, "windowsVirtualKeyCode": ord(upper),
                    })

            def create_terminal(name: str) -> dict[str, str]:
                known = {tab["id"] for tab in tabs()}
                js("document.querySelector('.terminal-new-button').click()")
                until(
                    "document.querySelector('#terminal-new-popover')?.hidden === false",
                    "new terminal popover opens",
                )
                js("((value) => {"
                   " document.querySelector('#terminal-new-popover')"
                   ".querySelector('input[name=\"name\"]').value = value;"
                   " })( " + json.dumps(name) + " )")
                js("document.querySelector('#terminal-new-popover')?.requestSubmit()")
                until(
                    "[...document.querySelectorAll('[data-terminal-switch]')]"
                    ".some((tab) => tab.dataset.terminalName === " + json.dumps(name)
                    + " && ![" + ",".join(json.dumps(i) for i in known) + "]"
                    ".includes(tab.dataset.terminalSwitch))"
                    " && document.querySelector('#terminal').dataset.terminalReady === 'true'",
                    "created terminal appears as a tab",
                )
                return next(
                    tab for tab in tabs()
                    if tab["name"] == name and tab["id"] not in known
                )

            def switch_to(terminal_id: str, stage: str) -> None:
                js("document.querySelector("
                   "'[data-terminal-switch=\"" + terminal_id + "\"]').click()")
                until(
                    "document.querySelector('#terminal').dataset.terminalId === "
                    + json.dumps(terminal_id)
                    + " && document.querySelector('#terminal').dataset.terminalReady === 'true'",
                    stage,
                )

            open_terminal_ready(terminal_url, "terminal ready")
            type_draft("cat ")
            hist1 = settled_history(first["id"])

            second = create_terminal("second")
            third = create_terminal("third")
            assert len(tabs()) == 3, tabs()

            switch_to(second["id"], "second terminal connected")
            switch_to(third["id"], "third terminal connected")
            hist3 = settled_history(third["id"])
            switch_to(first["id"], "first terminal connected")

            # The draft survives the switch and the menu navigation.
            open_composer()
            state = js("""(() => ({
              value: document.querySelector('#command-input').value,
              caret: document.querySelector('#command-input').selectionStart,
              delivery: document.querySelector('#command-delivery').hidden,
            }))()""")
            assert state == {"value": "cat ", "caret": 4, "delivery": True}, state

            summary = "[data-workspace-run-menu] > summary"
            js("document.querySelector(" + json.dumps(summary) + ").focus()")
            until(
                "document.activeElement?.matches(" + json.dumps(summary) + ")",
                "run menu summary owns keyboard focus",
            )
            press_enter()
            until(
                "document.querySelector('[data-workspace-run-menu]').open === true",
                "run menu opens from the keyboard",
            )
            js("document.dispatchEvent(new KeyboardEvent('keydown',"
               "{ key: 'Escape', bubbles: true }))")
            until(
                "document.querySelector('[data-workspace-run-menu]').open === false",
                "run menu closes from the keyboard",
            )
            state = js("""(() => ({
              id: document.querySelector('#terminal').dataset.terminalId,
              open: document.querySelector('#terminal-command-editor').hidden === false,
              value: document.querySelector('#command-input').value,
            }))()""")
            assert state == {"id": first["id"], "open": True, "value": "cat "}, state

            # New output on another tab is marked, then read and acknowledged.
            window2 = app.state.store.get_terminal(second["id"])["tmux_window"]
            app.state.terminals._run_tmux(
                "send-keys", "-t", str(window2), "echo NAVMARK42", "Enter",
            )
            hist2 = settled_history(second["id"])
            dot = (f"[data-terminal-activity-tab=\"{second['id']}\"]"
                   " [data-terminal-activity-tab-unread]")
            until(
                "document.querySelector(" + json.dumps(dot) + ")?.hidden === false",
                "the busy tab shows its unread marker",
                seconds=25,
            )
            switch_to(second["id"], "busy tab connected again")
            until(
                "(document.querySelector('#terminal').termroomGetVisibleText()"
                ").includes('NAVMARK42')",
                "the exact new output is visible on its own tab",
            )
            until(
                "document.querySelector(" + json.dumps(dot) + ")?.hidden === true",
                "reading the tab acknowledges its unread marker",
                seconds=25,
            )
            switch_to(first["id"], "first terminal connected after reading")

            # Save one command with keyboard focus and pointer actions.
            js("document.querySelector(" + json.dumps(summary) + ").click()")
            until(
                "document.querySelector('[data-workspace-run-menu]').open === true",
                "run menu opens",
            )
            card = "[data-workspace-run-command-card]"
            js("(() => {"
               " const card = document.querySelector(" + json.dumps(card) + ");"
               " card.querySelector('.workspace-run-command-editor > summary')"
               ".click();"
               " })()")
            until(
                "document.querySelector(" + json.dumps(card) + ")"
                ".querySelector('.workspace-run-command-editor').open === true",
                "the first command slot expands",
            )
            filled = js(
                "(() => {"
                " const card = document.querySelector(" + json.dumps(card) + ");"
                " const name = card.querySelector('input[name=\"name\"]');"
                " const command = card.querySelector('input[name=\"command\"]');"
                " const save = card.querySelector('[data-workspace-run-command-save]');"
                " const cancel = card.querySelector("
                "'[data-workspace-run-command-cancel]');"
                " name.value = 'Deploy check';"
                " name.dispatchEvent(new Event('input', { bubbles: true }));"
                " command.value = 'echo CMDMARK42';"
                " command.dispatchEvent(new Event('input', { bubbles: true }));"
                " return { save: save.disabled, cancel: cancel.tabIndex };"
                " })()"
            )
            assert filled == {"save": False, "cancel": 0}, filled
            def quiet(expression: str) -> Any:
                try:
                    return js(expression)
                except Exception:
                    return None

            focus_expression = (
                "(() => {"
                " const card = document.querySelector('[data-workspace-run-command-card]');"
                " if (!card) {"
                "   document.querySelector('[data-workspace-run-menu] > summary')?.click();"
                "   return 'nocard';"
                " }"
                " const editor = card.querySelector('.workspace-run-command-editor');"
                " if (editor && !editor.open) {"
                "   editor.querySelector('summary').click();"
                "   return 'expanding';"
                " }"
                " const b = card.querySelector('[data-workspace-run-command-cancel]');"
                " if (!b) return 'nobtn';"
                " b.focus();"
                " return document.activeElement === b ? 'focused' : 'lost';"
                " })()"
            )
            reset_expression = (
                "(() => {"
                " const card = document.querySelector('[data-workspace-run-command-card]');"
                " if (!card) return false;"
                " return card.querySelector('input[name=\"command\"]').value === ''"
                " && card.querySelector('[data-workspace-run-command-save]').disabled === true;"
                " })()"
            )
            # The menu can re-render or swap its cards mid-stage, so re-find
            # the live cancel button and press Enter until the reset lands.
            reset = False
            deadline = time.monotonic() + 20
            js("(() => { window.__trace = []; window.__t0 = location.href; return 1; })()")
            while not reset and time.monotonic() < deadline:
                state = quiet(focus_expression)
                if state == "focused":
                    # The editor's open-then-focus rAF can steal focus a
                    # frame late; press only while the button still owns it.
                    time.sleep(0.05)
                    if quiet(
                        "(() => { const b = document.querySelector("
                        "'[data-workspace-run-command-cancel]');"
                        " return b === document.activeElement; })()"
                    ):
                        press_enter()
                quiet("(() => {"
                      " const card = document.querySelector("
                      "'[data-workspace-run-command-card]');"
                      " const b = card && card.querySelector("
                      "'[data-workspace-run-command-cancel]');"
                      " const input = card && card.querySelector("
                      "'input[name=\"command\"]');"
                      " window.__trace.push([Date.now() % 100000,"
                      " " + json.dumps(state) + ","
                      " document.activeElement && (document.activeElement"
                      ".className || document.activeElement.tagName).slice(0,22),"
                      " b === document.activeElement,"
                      " input && input.value.slice(0,12)]);"
                      " })()")
                time.sleep(0.1)
                reset = quiet(reset_expression)
            assert reset, (
                "cancel resets the dirty slot from the keyboard trace="
                + repr(quiet(
                    "[location.href.slice(-40), window.__t0 || null,"
                    " (window.__trace || []).slice(-8)]"
                ))
            )
            js(
                "(() => {"
                " const card = document.querySelector(" + json.dumps(card) + ");"
                " const name = card.querySelector('input[name=\"name\"]');"
                " const command = card.querySelector('input[name=\"command\"]');"
                " name.value = 'Deploy check';"
                " name.dispatchEvent(new Event('input', { bubbles: true }));"
                " command.value = 'echo CMDMARK42';"
                " command.dispatchEvent(new Event('input', { bubbles: true }));"
                " })()"
            )
            js("document.querySelector(" + json.dumps(card) + ")"
               ".querySelector('[data-workspace-run-command-save]').click()")
            until(
                "document.querySelector('[data-workspace-run-menu] > summary span')"
                ".textContent === 'Run · 1'"
                " && document.querySelector('#terminal').dataset.terminalReady === 'true'",
                "the saved command is summarized on the closed menu",
            )
            state = js(
                "(() => {"
                " const card = document.querySelector(" + json.dumps(card) + ");"
                " return {"
                " name: card.querySelector('[data-workspace-command-summary]')"
                ".textContent,"
                " command: card.querySelector('code').textContent,"
                " run: card.querySelector('[data-workspace-command-run-button]')"
                ".disabled,"
                " };"
                " })()"
            )
            assert state == {
                "name": "Deploy check", "command": "echo CMDMARK42", "run": False,
            }, state

            # Run it from the keyboard and watch the confirmed outcome.
            js("document.querySelector(" + json.dumps(summary) + ").click()")
            until(
                "document.querySelector('[data-workspace-run-menu]').open === true",
                "run menu reopens for the launch",
            )
            run_button = card + " [data-workspace-command-run-button]"
            js("document.querySelector(" + json.dumps(run_button) + ").focus()")
            until(
                "document.activeElement?.matches(" + json.dumps(run_button) + ")",
                "the run button owns keyboard focus",
            )
            press_enter()
            until(
                "document.querySelectorAll('[data-terminal-switch]').length === 4"
                " && document.querySelector('#terminal').dataset.terminalReady === 'true'",
                "the launched command terminal opens and connects",
                seconds=20,
            )
            active_id = js("document.querySelector('#terminal').dataset.terminalId")
            window = app.state.store.get_terminal(active_id)["tmux_window"]
            output = ""
            for _ in range(80):
                cp = app.state.terminals._run_tmux(
                    "capture-pane", "-p", "-S", "-100", "-t", str(window),
                )
                output = cp if isinstance(cp, str) else (cp.stdout or "")
                if "CMDMARK42" in output and "✓" in output:
                    break
                time.sleep(0.25)
            # The existing confirmation path: the command's own output and the
            # wrapper's success mark in the same pane, not a second Run UI.
            assert "CMDMARK42" in output, output
            assert "✓" in output, output

            # Navigation never wrote a pane and never ran the draft.
            assert settled_history(first["id"]) == hist1, "first pane changed"
            assert settled_history(second["id"]) == hist2, "second pane changed"
            assert settled_history(third["id"]) == hist3, "third pane changed"
            switch_to(first["id"], "first terminal connected last")
            open_composer()
            state = js("""(() => ({
              value: document.querySelector('#command-input').value,
              delivery: document.querySelector('#command-delivery').hidden,
            }))()""")
            assert state == {"value": "cat ", "delivery": True}, state
    finally:
        core.close()
        app.state.terminals._run_tmux(
            "kill-session", "-t", workspace["tmux_session"], check=False,
        )


@pytest.mark.skipif(
    not (shutil.which("google-chrome") and shutil.which("tmux")),
    reason="Real Chrome and isolated tmux required",
)
def test_real_terminal_mobile_touch_row_keeps_controls_and_reading(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    project = root / "qa"
    project.mkdir(parents=True)
    (project / "README.md").write_text("hello mobile\n", encoding="utf-8")
    settings = Settings.create(
        root, state_dir=tmp_path / "state",
        login_password="workflow-only-password",
        access_token="workflow-only-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("qa")
    first = app.state.terminals.ensure_workspace(workspace)[0]
    core = start_isolated_core(app)
    try:
        with httpx.Client(base_url=core.base_url) as client:
            login = client.post("/login", data={"password": "workflow-only-password"})
            assert login.status_code == 303
            cookie = client.cookies.get("termroom_session")
            assert cookie
        with open_chrome_page(tmp_path / "chrome-profile") as browser:
            cdp = browser.cdp
            js = browser.evaluate
            cdp("Page.enable")
            cdp("Page.bringToFront")
            cdp("Runtime.enable")
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 390, "height": 844,
                "deviceScaleFactor": 2, "mobile": True,
            })
            cdp("Emulation.setTouchEmulationEnabled", {
                "enabled": True, "maxTouchPoints": 5,
            })
            assert cdp("Network.setCookie", {
                "name": "termroom_session", "value": cookie,
                "url": core.base_url + "/", "httpOnly": True,
            })["success"]
            terminal_url = (
                f"{core.base_url}/w/{workspace['id']}/terminal"
                f"?terminal={first['id']}"
            )

            def until(expression: str, stage: str, seconds: float = 12) -> Any:
                deadline = time.monotonic() + seconds
                last = None
                while time.monotonic() < deadline:
                    try:
                        last = js(expression)
                        if last:
                            return last
                    except AssertionError:
                        pass
                    time.sleep(0.08)
                raise AssertionError(f"Chrome mobile stage {stage}: last={last!r}")

            def open_terminal_ready(url: str, stage: str) -> None:
                expression = (
                    "document.querySelector('#terminal')"
                    "?.dataset.terminalReady === 'true'"
                )
                for attempt in range(2):
                    cdp("Page.navigate", {"url": url})
                    try:
                        until(expression, stage, seconds=15)
                        return
                    except AssertionError:
                        if attempt == 1:
                            raise
                        time.sleep(0.5)

            def center_of(selector: str) -> dict[str, float]:
                rect = js(
                    "(() => { const el = document.querySelector("
                    + json.dumps(selector) + ");"
                    " const r = el?.getBoundingClientRect();"
                    " return r && r.width && r.height"
                    " ? { x: r.x + r.width / 2, y: r.y + r.height / 2 } : null; })()"
                )
                assert rect, f"touch target missing: {selector}"
                return rect

            def tap(selector: str) -> None:
                point = center_of(selector)
                touch_id = int(time.monotonic() * 1000)
                try:
                    for kind in ("touchStart", "touchEnd"):
                        cdp("Input.dispatchTouchEvent", {
                            "type": kind, "touchPoints": [{**point, "id": touch_id}],
                        })
                    return
                except AssertionError as exc:
                    if "timeout" not in str(exc):
                        raise
                    # The CDP touch stream can wedge at one point; release
                    # the same finger id, then click with the mouse stream
                    # and record that the tap fell back.
                    with contextlib.suppress(AssertionError):
                        cdp("Input.dispatchTouchEvent", {
                            "type": "touchEnd", "touchPoints": [{**point, "id": touch_id}],
                        })
                    cdp("Input.dispatchMouseEvent", {
                        "type": "mousePressed", "x": point["x"], "y": point["y"],
                        "button": "left", "clickCount": 1,
                    })
                    cdp("Input.dispatchMouseEvent", {
                        "type": "mouseReleased", "x": point["x"], "y": point["y"],
                        "button": "left", "clickCount": 1,
                    })
                    print("TAP-FALLBACK-MOUSE", selector)

            def window_history(terminal_id: str) -> str:
                term = app.state.store.get_terminal(terminal_id)
                cp = app.state.terminals._run_tmux(
                    "capture-pane", "-p", "-S", "-100",
                    "-t", str(term["tmux_window"]),
                )
                text = cp if isinstance(cp, str) else (cp.stdout or "")
                lines = text.splitlines()
                if lines:
                    lines[-1] = lines[-1].split("  ")[0]
                return "\n".join(lines)

            def settled_history(terminal_id: str) -> str:
                history = window_history(terminal_id)
                for _ in range(10):
                    time.sleep(0.4)
                    again = window_history(terminal_id)
                    if again == history:
                        return history
                    history = again
                return history

            open_terminal_ready(terminal_url, "mobile terminal ready")
            js("""(() => {
              window.__copied = [];
              Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: { writeText: (text) => {
                  window.__copied.push(text);
                  return Promise.resolve();
                } },
              });
            })()""")

            # The narrow pill keeps its words for screen readers.
            state = js("""(() => {
              const label = document.querySelector('.terminal-status-label');
              const style = getComputedStyle(label);
              return {
                display: style.display,
                words: label.textContent,
                pill: document.querySelector('.terminal-status').getClientRects().length,
              };
            })()""")
            assert state["display"] != "none", state
            assert state["words"], state
            assert state["pill"] == 1, state

            # Select/copy controls enter by touch and stay on one row. The
            # row can settle after the first load, so tap only while the
            # pill is still unpressed and wait for the controls to appear.
            pressed_expr = (
                "document.querySelector('#terminal-copy-mode')"
                "?.getAttribute('aria-pressed') === 'true'"
            )
            controls_expr = (
                "document.querySelector('#terminal-copy-controls')?.hidden === false"
            )
            def mtrace(expression: str) -> Any:
                try:
                    return js(expression)
                except Exception as exc:
                    return str(exc)[:120]

            probe = (
                "(() => {"
                " const b = document.querySelector('#terminal-copy-mode');"
                " const c = document.querySelector('#terminal-copy-controls');"
                " const r = b.getBoundingClientRect();"
                " const hit = document.elementFromPoint("
                " r.x + r.width / 2, r.y + r.height / 2);"
                " return [Date.now() % 100000,"
                " b.getAttribute('aria-pressed'),"
                " b.disabled, c.hidden,"
                " (document.querySelector('#terminal-copy-status')||{}).textContent,"
                " (document.querySelector('#terminal-copy-selection')||{})"
                ".disabled,"
                " hit && (hit.id || hit.className).toString().slice(0,24),"
                " !!document.querySelector('#terminal').termroomSetCopyMode,"
                " [r.x, r.y, r.width, r.height].map(Math.round),"
                " [...document.querySelectorAll('.user-menu-trigger')]"
                ".map((e) => { const g = e.getBoundingClientRect();"
                " return [Math.round(g.x), Math.round(g.y)]; }),"
                " innerWidth, innerHeight];"
                " })()"
            )
            def tap_point(point: dict[str, float]) -> None:
                touch_id = int(time.monotonic() * 1000)
                for kind in ("touchStart", "touchEnd"):
                    cdp("Input.dispatchTouchEvent", {
                        "type": kind,
                        "touchPoints": [{**point, "id": touch_id}],
                    })

            def uncovered_point(selector: str) -> dict[str, float] | None:
                return js(
                    "(() => {"
                    " const b = document.querySelector(" + json.dumps(selector) + ");"
                    " if (!b) return null;"
                    " const r = b.getBoundingClientRect();"
                    " const pts = [[r.x + r.width / 2, r.y + r.height / 2],"
                    " [r.x + r.width * 0.25, r.y + r.height / 2],"
                    " [r.x + r.width * 0.75, r.y + r.height / 2],"
                    " [r.x + r.width / 2, r.y + r.height * 0.3],"
                    " [r.x + r.width / 2, r.y + r.height * 0.7]];"
                    " for (const [x, y] of pts) {"
                    "   const hit = document.elementFromPoint(x, y);"
                    "   if (hit && (b === hit || b.contains(hit)))"
                    "     return { x, y };"
                    " }"
                    " return null; })()"
                )

            def tap_uncovered(selector: str) -> None:
                point = uncovered_point(selector)
                if point:
                    tap_point(point)
                else:
                    tap(selector)

            deadline = time.monotonic() + 12
            js("(() => { window.__m = []; return 1; })()")
            while not js(pressed_expr) and time.monotonic() < deadline:
                point = uncovered_point("#terminal-copy-mode")
                if point:
                    tap_point(point)
                mtrace("(() => { window.__m.push(" + probe + "); })()")
                time.sleep(0.15)
            entered = False
            sel_deadline = time.monotonic() + 12
            while not entered and time.monotonic() < sel_deadline:
                entered = bool(js(pressed_expr + " && " + controls_expr))
                time.sleep(0.08)
            assert entered, (
                "touch enters selection with its controls trace="
                + repr(mtrace("window.__m && window.__m.slice(-6)"))
                + " now=" + repr(mtrace(probe))
            )

            # Copy the visible screen by touch, without a drag.
            tap_uncovered("#terminal-copy-visible")
            until(
                "window.__copied.length === 1",
                "the visible screen copies by touch",
            )
            visible_text = js(
                "document.querySelector('#terminal').termroomGetVisibleText()"
            )
            copied = js("window.__copied[0]")
            assert copied == visible_text and visible_text.strip(), (copied, visible_text)
            js("(() => {"
               " const b = document.querySelector('#terminal-copy-mode');"
               " window.__x = [];"
               " b.addEventListener('click', () => window.__x.push(["
               " b.getAttribute('aria-pressed'),"
               " (document.querySelector('#terminal-copy-status')||{}).textContent"
               " ]));"
               " const tag = (e) => (e.target.id || e.target.className"
               " + '').toString().slice(0, 24);"
               " document.addEventListener('touchstart', (e) => {"
               "   const t = e.touches[0] || e.changedTouches[0];"
               "   window.__x.push(['touch', Math.round(t.x), Math.round(t.y),"
               " tag(e)]);"
               " }, true);"
               " document.addEventListener('click', (e) => {"
               "   window.__x.push(['click', tag(e)]);"
               " }, true);"
               " })()")
            tap_uncovered("#terminal-copy-mode")
            exited_expr = (
                "document.querySelector('#terminal-copy-mode')"
                "?.getAttribute('aria-pressed') === 'false'"
                " && document.querySelector('#terminal-copy-controls')?.hidden === true"
            )
            exited = False
            ex_deadline = time.monotonic() + 12
            while not exited and time.monotonic() < ex_deadline:
                exited = bool(js(exited_expr))
                if not exited and js(pressed_expr):
                    tap_uncovered("#terminal-copy-mode")
                mtrace("(() => {"
                       " window.__x.push([Date.now() % 100000,"
                       " document.querySelector('#terminal-copy-mode')"
                       ".getAttribute('aria-pressed'),"
                       " document.querySelector('#terminal-copy-controls').hidden,"
                       " (document.querySelector('#terminal-copy-status')||{})"
                       ".textContent]); })()")
                time.sleep(0.25)
            assert exited, (
                "touch exits selection back into typing trace="
                + repr(mtrace("window.__x && window.__x.slice(-8)"))
                + " now=" + repr(mtrace(probe))
            )

            # Helper keys stay one tap away without crowding the toolbar.
            tap(".more-keys [data-popover-trigger]")
            until(
                "document.querySelector('#terminal-more-keys-popover')?.hidden === false",
                "the helper-key panel opens",
            )
            tap("#ctrl-key")
            until(
                "document.querySelector('#ctrl-key')?.getAttribute('aria-pressed') === 'true'",
                "the Ctrl helper key arms",
            )
            # The quick row sits beside the ••• panel: tapping it closes the
            # panel and keeps the armed Ctrl on the row.
            until(
                "document.querySelector('#terminal-more-keys-popover')?.hidden === true",
                "the helper-key panel closes for the quick row",
            )
            tap(".more-keys [data-popover-trigger]")
            until(
                "document.querySelector('#terminal-more-keys-popover')?.hidden === false",
                "the helper-key panel reopens",
            )
            tap("#close-more-keys")
            until(
                "document.querySelector('#terminal-more-keys-popover')?.hidden === true",
                "the helper-key panel closes",
            )

            # Paste without HTTPS states its fallback instead of claiming
            # a physical clipboard success.
            tap(".more-keys [data-popover-trigger]")
            until(
                "document.querySelector('#terminal-more-keys-popover')?.hidden === false",
                "the helper-key panel reopens",
            )
            tap("#paste-terminal")
            until(
                "document.querySelector('#terminal-input-error')?.hidden === false",
                "the insecure paste explains itself",
            )
            error_text = js(
                "document.querySelector('#terminal-input-error').textContent"
            )
            assert "HTTPS" in error_text, error_text

            # The picker round trip fits a narrow viewport.
            picked = project / "모바일 노트.txt"
            picked.write_text("MOBILE\n", encoding="utf-8")
            doc = cdp("DOM.getDocument")
            node = cdp("DOM.querySelector", {
                "nodeId": doc["root"]["nodeId"],
                "selector": "#terminal-upload-input",
            })
            cdp("DOM.setFileInputFiles", {
                "files": [str(picked)], "nodeId": node["nodeId"],
            })
            js("document.querySelector('#terminal-upload-input')"
               ".dispatchEvent(new Event('change'))")
            until(
                "document.querySelector('#terminal-upload-dialog')?.open === true",
                "the upload sheet opens on a phone",
            )
            state = js("""(() => {
              const dialog = document.querySelector('#terminal-upload-dialog');
              const r = dialog.getBoundingClientRect();
              const select = dialog.querySelector('[data-terminal-upload-dest]')
                .getBoundingClientRect();
              return { width: r.width, height: r.height, select: select.height };
            })()""")
            assert state["width"] <= 391, state
            assert state["select"] >= 34, state
            tap("[data-terminal-upload-close]")
            until(
                "document.querySelector('#terminal-upload-dialog')?.open === false",
                "the upload sheet closes",
            )

            # The draft opens with the keyboard and keeps its value.
            tap("#open-command-editor")
            until(
                "document.querySelector('#terminal-command-editor')?.hidden === false",
                "the composer opens",
            )
            js("document.querySelector('#command-input').focus()")
            for char in "echo MOBILE42 ":
                upper = char.upper()
                code = f"Key{upper}" if upper.isalpha() else (
                    "Digit" + upper if upper.isdigit() else " "
                )
                cdp("Input.dispatchKeyEvent", {
                    "type": "char", "key": char, "code": code,
                    "text": char, "windowsVirtualKeyCode": ord(upper) if upper else 32,
                })
            assert js("document.querySelector('#command-input').value") == "echo MOBILE42 "

            snapshot = settled_history(first["id"])

            # The Files sheet previews beside the Terminal and offers the
            # confirmed path at touch size.
            tap("[data-terminal-files-trigger]")
            until(
                "document.querySelector('[data-terminal-files-drawer]')?.open === true",
                "the Files sheet opens",
            )
            until(
                "[...document.querySelectorAll('[data-terminal-files-list] a')]"
                ".some((link) => (link.textContent || '').includes('README.md'))",
                "the Files sheet lists the project",
            )
            js("""(() => {
              const rows = [...document.querySelectorAll(
                '[data-terminal-files-list] a')];
              const row = rows.find((link) =>
                (link.textContent || '').includes('README.md'));
              row.click();
            })()""")
            until(
                "document.querySelector('[data-terminal-files-drawer]')"
                ".dataset.previewing === '1'",
                "the preview sheet opens",
            )
            state = js("""(() => {
              const copy = document.querySelector('[data-terminal-files-copy-path]');
              const insert = document.querySelector('[data-terminal-files-insert-path]');
              return {
                copy: copy.getBoundingClientRect().height,
                insert: insert.getBoundingClientRect().height,
              };
            })()""")
            assert state["copy"] >= 44 and state["insert"] >= 44, state
            tap("[data-terminal-files-insert-path]")
            until(
                "document.querySelector('#command-input').value"
                " === 'echo MOBILE42 README.md'",
                "the path inserts into the draft by touch",
            )
            tap("[data-terminal-files-copy-path]")
            until(
                "window.__copied.includes('README.md')",
                "the path copies by touch",
            )
            tap("[data-terminal-files-close]")
            until(
                "document.querySelector('[data-terminal-files-drawer]')?.open === false",
                "the Files sheet closes",
            )

            # One deliberate follow-up runs; nothing before it wrote the pane.
            assert settled_history(first["id"]) == snapshot, "touch nav wrote the pane"
            # A multiline draft keeps Enter as a newline; the deliberate
            # follow-up leaves by its Run button.
            tap("#command-form button[type='submit']")
            until(
                "document.querySelector('#command-delivery')?.hidden === false",
                "the follow-up is accepted once",
            )
            state = js("""(() => {
              const label = document.querySelector(
                '#command-delivery .terminal-status-label');
              return { words: label?.textContent, rects: label?.getClientRects().length };
            })()""")
            assert state["words"] and state["rects"] == 1, state
            window = app.state.store.get_terminal(first["id"])["tmux_window"]
            output = ""
            for _ in range(60):
                cp = app.state.terminals._run_tmux(
                    "capture-pane", "-p", "-S", "-100", "-t", str(window),
                )
                output = cp if isinstance(cp, str) else (cp.stdout or "")
                if "MOBILE42" in output:
                    break
                time.sleep(0.25)
            assert "MOBILE42" in output, output

            # Rotate; the soft keyboard's text path carries the copied bytes
            # into the draft without submitting, then a fresh draft rides
            # storage through background/foreground.
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 844, "height": 390,
                "deviceScaleFactor": 2, "mobile": True,
            })
            until(
                "document.querySelector('#terminal-copy-mode')?.getClientRects().length === 1",
                "the row survives rotation",
            )
            # The rotation re-wraps the pane; settle there before comparing.
            history_after_run = settled_history(first["id"])
            tap("#open-command-editor")
            until(
                "document.querySelector('#terminal-command-editor')?.hidden === false",
                "the composer reopens after the run",
            )
            js("document.querySelector('#command-input').focus()")
            copied_text = js("window.__copied[0]")
            cdp("Input.insertText", {"text": copied_text})
            assert js("document.querySelector('#command-input').value") == copied_text
            js("document.querySelector('#command-input').value = ''")
            js("document.querySelector('#command-input').focus()")
            for char in "keep ME":
                upper = char.upper()
                code = f"Key{upper}" if upper.isalpha() else " "
                cdp("Input.dispatchKeyEvent", {
                    "type": "char", "key": char, "code": code,
                    "text": char, "windowsVirtualKeyCode": ord(upper) if upper.isalpha() else 32,
                })
            assert js("document.querySelector('#command-input').value") == "keep ME"
            cdp("Page.setWebLifecycleState", {"state": "frozen"})
            time.sleep(0.4)
            cdp("Page.setWebLifecycleState", {"state": "active"})
            cdp("Page.bringToFront")
            # The OS delivers the foreground as visibility/focus; the page
            # reconnects on either. Nudge focus so the cycle stays honest
            # when headless Chrome keeps visibilityState hidden.
            live_again = False
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if js(
                    "document.querySelector('#terminal')?.dataset.terminalReady === 'true'"
                ):
                    live_again = True
                    break
                js("window.dispatchEvent(new Event('focus'))")
                time.sleep(0.5)
            assert live_again, "the foregrounded page is live again"
            state = js("""(() => ({
              value: document.querySelector('#command-input').value,
              id: document.querySelector('#terminal').dataset.terminalId,
            }))()""")
            assert state == {"value": "keep ME", "id": first["id"]}, state
            # Nothing replayed the draft or rewrote the pane while frozen.
            # The reconnect redraws the live prompt, so compare everything
            # up to the delivered output and the output's own count.
            again = settled_history(first["id"])
            assert again.count("MOBILE42") == history_after_run.count("MOBILE42"), (
                "replay after freeze"
            )
            assert again.split("MOBILE42")[0] == history_after_run.split("MOBILE42")[0], (
                "pane rewritten after freeze"
            )
            # The helper panel also answers the keyboard once the draft
            # closes and its row returns.
            tap("#close-command-editor")
            until(
                "document.querySelector('#terminal-command-editor')?.hidden === true",
                "the composer closes for the helper row",
            )
            tap(".more-keys [data-popover-trigger]")
            until(
                "document.querySelector('#terminal-more-keys-popover')?.hidden === false",
                "the helper-key panel opens for the keyboard",
            )
            js("document.querySelector('.more-keys [data-popover-trigger]')"
               ".dispatchEvent(new KeyboardEvent('keydown',"
               " { key: 'Escape', bubbles: true }))")
            until(
                "document.querySelector('#terminal-more-keys-popover')?.hidden === true",
                "Escape closes the helper-key panel",
            )
    finally:
        core.close()
        app.state.terminals._run_tmux(
            "kill-session", "-t", workspace["tmux_session"], check=False,
        )


@pytest.mark.skipif(
    not (shutil.which("google-chrome") and shutil.which("tmux")),
    reason="Real Chrome and isolated tmux required",
)
def test_real_terminal_capture_buffer_exposes_whole_grid_read(tmp_path: Path) -> None:
    """A reader that only sees rendered pixels can ask for the whole grid.

    The capture surface returns scrollback lines, cursor position and the
    screen type without writing to the PTY, so an agent never has to infer
    history from a screenshot of the viewport.
    """
    root = tmp_path / "projects"
    project = root / "qa"
    project.mkdir(parents=True)
    settings = Settings.create(
        root, state_dir=tmp_path / "state",
        login_password="workflow-only-password",
        access_token="workflow-only-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("qa")
    first = app.state.terminals.ensure_workspace(workspace)[0]
    core = start_isolated_core(app)
    try:
        with httpx.Client(base_url=core.base_url) as client:
            login = client.post("/login", data={"password": "workflow-only-password"})
            assert login.status_code == 303
            cookie = client.cookies.get("termroom_session")
            assert cookie
        with open_chrome_page(tmp_path / "chrome-profile") as browser:
            cdp = browser.cdp
            js = browser.evaluate
            cdp("Page.enable")
            cdp("Page.bringToFront")
            cdp("Runtime.enable")
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": 1280, "height": 800,
                "deviceScaleFactor": 1, "mobile": False,
            })
            assert cdp("Network.setCookie", {
                "name": "termroom_session", "value": cookie,
                "url": core.base_url + "/", "httpOnly": True,
            })["success"]
            url = f"{core.base_url}/w/{workspace['id']}/terminal?terminal={first['id']}"

            def until(expression: str, stage: str, seconds: float = 12) -> Any:
                deadline = time.monotonic() + seconds
                last = None
                while time.monotonic() < deadline:
                    try:
                        last = js(expression)
                        if last:
                            return last
                    except AssertionError:
                        pass
                    time.sleep(0.08)
                raise AssertionError(f"capture stage {stage}: last={last!r}")

            def press_enter() -> None:
                for kind in ("keyDown", "keyUp"):
                    event = {
                        "type": kind, "key": "Enter", "code": "Enter",
                        "windowsVirtualKeyCode": 13,
                    }
                    if kind == "keyDown":
                        event["text"] = "\r"
                        event["unmodifiedText"] = "\r"
                    cdp("Input.dispatchKeyEvent", event)

            def pane_activity() -> Any:
                # The idle heartbeat keeps touching the pane, so a write probe
                # must key off the recorded activity, not the screen text.
                return app.state.store.get_terminal(first["id"])["activity_at"]

            cdp("Page.navigate", {"url": url})
            until(
                "document.querySelector('#terminal')?.dataset.terminalReady === 'true'",
                "terminal ready",
                seconds=15,
            )
            until("typeof document.querySelector('.terminal-host')"
                  ".termroomCaptureBuffer === 'function'", "capture surface")
            js("document.querySelector('.xterm-screen')"
               ".dispatchEvent(new MouseEvent('mousedown', {bubbles: true}))")
            cdp("Input.insertText", {"text": "seq 30"})
            press_enter()
            until(
                "document.querySelector('.terminal-host').termroomCaptureBuffer()"
                ".lines.some((line) => line.trim() === '30')",
                "screen shows the run",
            )
            activity_before = pane_activity()
            capture = js(
                "document.querySelector('.terminal-host').termroomCaptureBuffer()"
            )
            assert capture["mode"] in ("normal", "alternate")
            assert capture["rows"] == len(capture["lines"])
            assert 0 <= capture["cursorY"] < capture["rows"]
            assert capture["cursorX"] < capture["cols"]
            joined = [line.strip() for line in capture["lines"]]
            assert any("seq 30" in line for line in joined)
            assert {"29", "30"} <= set(joined)
            assert pane_activity() == activity_before, "capture wrote to the PTY"
    finally:
        core.close()
        app.state.terminals._run_tmux(
            "kill-session", "-t", workspace["tmux_session"], check=False,
        )

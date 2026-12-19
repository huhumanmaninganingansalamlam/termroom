# Termroom mobile terminal contract

모바일 terminal은 데스크톱 terminal을 작은 화면에 그대로 축소하는 기능이 아니다.
Termroom의 모바일 terminal은 **실제 PTY/xterm 호환성**과 **휴대폰 입력 편의성**을
동시에 만족해야 한다.

## 1. 기본 입력과 보조 편집기의 역할

기본 입력은 xterm의 실제 terminal input이다.

```text
software / hardware keyboard
→ xterm hidden textarea + IME composition
→ xterm onData
→ Termroom WebSocket
→ PTY
→ tmux
→ shell / TUI / REPL
```

이 경로는 `vim`, REPL, `fzf`, interactive CLI, coding-agent CLI처럼 키 입력을 즉시
해석하는 프로그램에 사용한다. Termroom이 한글 자모 조합을 별도로 재구현하거나
composition 중간 값을 PTY에 직접 전송하지 않는다.

`명령 편집 / Edit command`는 필요할 때만 여는 보조 도구다. 사용자가 평소에
"입력 모드"를 선택하게 만들지 않는다. terminal 자체가 항상 기본 입력 영역이다.

- 긴 명령 전체를 일반 textarea에서 확인·수정한다.
- 여러 줄 붙여넣기는 자동 실행하지 않는다.
- IME composition 중에는 submit하지 않는다.
- 사용자가 `실행 / Run`을 눌렀을 때만 하나의 command로 보낸다.
- 실행 또는 닫기 후 editor를 접어 terminal 출력 공간을 즉시 복구한다.
- 같은 browser tab에서 Output이나 다른 화면을 왕복하면 Terminal별 초안, 커서·선택
  범위와 editor 열림 상태를 복원한다. 복원은 command를 전송하거나 software keyboard를
  자동으로 열지 않는다.
- 명시적으로 로그아웃하면 같은 tab에 저장된 모든 Terminal command 초안을 지운다.
- Terminal 안의 `Tab`과 `Shift+Tab`은 shell/TUI 입력으로 유지한다. 키보드 사용자는
  `Alt+F10`(macOS에서는 `Option+F10`)으로 Terminal 상단 도구에 포커스를 옮길 수 있고,
  이 shortcut은 PTY에 어떤 byte도 보내지 않는다. 상단 도구 다음의
  `터미널 입력 건너뛰기 / Skip terminal input`은 포커스될 때만 화면에 나타나며,
  활성화하면 PTY가 소유한 Tab 경계를 넘어 하단 보조키와 command editor로 이동한다.

따라서 command editor는 IME 우회책이나 가짜 terminal이 아니다.

## 2. xterm dependency

Termroom은 vendored `@xterm/xterm 6.0.0`과 stable
`@xterm/addon-unicode11 0.8.0`을 사용한다. asset bootstrap은 version marker와 고정
SHA-256을 검사해 다른 버전이나 손상된 CDN 응답이 같은 파일명으로 조용히 들어오지
않게 한다.

Unicode11 provider는 PTY output을 쓰기 전에 활성화해 ASCII, combining mark, 한글,
CJK 같은 code point의 terminal cell width를 stable table로 계산한다. 별도 emoji 예외나
Termroom 전용 width 추측은 두지 않는다. 이 addon은 grapheme-cluster 지원이 아니며
experimental `addon-unicode-graphemes`도 기본으로 켜지 않는다. Unicode 11 이후 추가된
code point는 remote `wcwidth`와 차이가 남을 수 있으므로 representative device QA에서
별도로 확인한다. addon asset이 없거나 호환되지 않으면 기본 xterm provider로 안전하게
돌아가 terminal 연결 자체는 유지한다.

IME 조합 알고리즘은 Termroom에서 fork하지 않는다. xterm upstream의 IME 수정과
terminal-mode 처리를 그대로 받을 수 있어야 한다.

Termroom이 직접 책임지는 부분은 다음이다.

- xterm textarea focus lifecycle
- visual viewport / software keyboard layout
- WebSocket reconnect와 PTY resize
- helper key semantics
- bracketed paste
- terminal focus와 command editor open/close

## 3. IME 규칙

xterm helper textarea에는 모바일 browser의 자동 text transform을 끈다.

- `autocomplete=off`
- `autocapitalize=off`
- `autocorrect=off`
- `spellcheck=false`
- `inputmode=text`

Termroom은 `compositionstart/update/end`를 관찰할 수 있지만 **composition update를
직접 WebSocket으로 보내면 안 된다.** 최종 commit은 xterm의 `onData`만 source of
truth로 사용한다.

## 4. Paste

terminal의 붙여넣기는 clipboard text를 WebSocket에 직접 write하지 않는다.

```text
clipboard
→ Terminal.paste(text)
→ xterm bracketed-paste handling
→ onData
→ PTY
```

shell/TUI가 bracketed paste mode를 켰다면 xterm이 `CSI 200~` / `CSI 201~`를 처리한다.
command editor에 붙여넣은 내용은 실행 전 textarea에서 수정할 수 있다.

## 4a. Copying the current TUI screen

Fullscreen mouse-reporting applications (Vim, tmux and coding-agent TUIs) receive
ordinary mouse drags instead of letting xterm select text. Terminal exposes a
visible **Select text / 텍스트 선택** toggle in the top toolbar. While it is on,
xterm receives the mouse for selecting text rather than forwarding mouse reports
to the PTY, and xterm keyboard input is disabled. The toggle remains active until
the person explicitly selects **Exit selection / 선택 종료**, or switches Terminal.

- Drag over the current xterm screen, then choose **Copy selection / 선택 영역 복사**
  to copy xterm's exact selection. Soft-wrap and UTF-8/Korean boundaries come
  from xterm's public selection API; do not reconstruct the selection from HTML.
- **Copy visible screen / 현재 화면 복사** uses xterm's public active-buffer rows.
  It does not fetch the scrollback history and does not mean the whole tmux
  backlog. It merges soft-wrapped rows and omits trailing empty rows.
- Clipboard write requires a secure browser context and permission. On rejection
  the exact text appears selected in a read-only field for native browser
  copy. Exiting selection clears that field. In selection mode Ctrl+C and
  ⌘C copy a selected xterm range. Esc in the Terminal or copy controls exits
  without sending a byte. A desktop with input control resumes typing in the
  open draft or the Terminal. With the Terminal focused, an existing xterm
  selection (including Shift-drag on Linux) can also be copied directly.
  With no selection and normal input active, Ctrl+C still interrupts.
  Editing a draft while selecting remains possible. Run and helper
  keys wait until exit and nothing is submitted automatically.
- The current mouse protocol is restored on exit even if the TUI changed its
  requested protocol while selection was active. Normal tmux/Vim mouse input
  remains available immediately after exiting the mode.
- Terminal selection state is owned by terminal_selection.js and integrated in
  mobile_scrollback.js. The page-only terminal_copy.js owns the Copy/Exit
  button and browser Clipboard API actions. terminal.js only gates xterm
  input and exposes public selection/viewport access. No parallel mobile
  clipboard or hidden selection-state implementation is allowed.
- Touch controls offer visible-screen copy without a drag. Physical-device text
  drag support and macOS Safari behavior require device-specific verification.

## 5. Helper keys

화면의 Esc, Tab, Ctrl, C-c, 방향키 등도 별도 raw WebSocket bypass를 만들지 않는다.
가능한 입력은 `Terminal.input(..., true)`을 통해 xterm `onData` 경로로 보낸다.

방향키는 xterm의 `applicationCursorKeysMode`를 따라야 한다.

```text
normal cursor mode       ↑ → ESC [ A
application cursor mode  ↑ → ESC O A
```

왼쪽/오른쪽/아래 방향키도 같은 규칙을 따른다. 그래야 shell과 `vim` 같은 TUI에서
화면 helper와 실제 키보드가 서로 다른 키처럼 동작하지 않는다.

## 6. Vim/Neovim과 tmux 계약

Termroom은 browser IDE를 제공하는 대신 Vim/Neovim과 다른 TUI가 실제 tmux Terminal에서
자연스럽게 동작하도록 한다.

- Files 목록과 파일 보기의 `Vim에서 열기`는 선택한 파일을 새 shell에 명령어만 채워 넣지
  않고, 해당 Workspace의 tmux 안에서 바로 연다. 같은 파일의 Vim 창이 살아 있으면 그 창을
  재사용한다.
- browser의 작은 텍스트 편집기에서 `Vim에서 열기`를 누르면 CAS 저장이 먼저 성공해야 한다.
  외부 변경 충돌이 있으면 Vim으로 이동하지 않고 작성 중인 내용을 browser에 유지한다.
- Local과 SSH는 이 경로를 기본 제공하고, Node는 `terminal_editor` capability와
  `terminal.editor.open` fixed operation을 사용한다.
- Vim의 alternate screen은 viewport resize와 reconnect 뒤 현재 tmux 화면으로 다시 그려진다.
- insert mode의 CJK IME, Esc, Tab, Ctrl 조합과 방향키는 모두 실제 xterm input path를 쓴다.
- bracketed paste mode가 켜져 있으면 여러 줄 paste도 Vim이 구분할 수 있는 sequence로 보낸다.
- software keyboard가 열려도 Vim command line과 cursor가 있는 마지막 row를 볼 수 있어야 한다.
- browser text selection/copy와 tmux copy mode는 PTY input을 뜻하지 않는 동작을 임의로
  전송하지 않는다.
- browser reconnect는 editor state를 재구성하지 않는다. Vim process와 buffer의 지속성은
  tmux session이 소유한다.

모든 연결 화면은 하나의 tmux pane 문자 grid를 공유하며, 가장 최근에 실제 사용자 입력을
보낸 viewport의 rows와 columns가 크기를 결정한다. 다른 화면의 연결, focus, reload와
수동적인 viewport resize는 공유 grid를 바꾸지 않는다.

새 browser/device view는 기존 browser가 입력권을 가진 동안 보기 전용으로 연결된다.
일반 page focus, 연결, reload는 입력권을 빼앗지 않는다. 사용자가 Terminal, command
composer 또는 다른 Terminal tab을 실제로 활성화할 때만 그 view가 입력권을 요청한다.
일시적인 network reconnect는 끊기기 전에 입력권을 가진 view만 다시 요청하며, status는
현재 view가 입력 가능한지 또는 Terminal을 눌러야 하는지를 명시한다.

256-color와 bundled Nerd Font glyph를 기본 확인 범위로 둔다. true color는 browser, tmux와
target terminfo가 함께 지원할 때만 보장할 수 있으므로 실제 end-to-end 검증 없이 완전 지원으로
표현하지 않는다.

## 7. Software keyboard layout

software keyboard가 올라오는 동안 visual viewport가 크게 줄어든다. Termroom은
`window.visualViewport`를 기준으로 keyboard-open 상태를 판단한다.

terminal 직접 입력 중 keyboard가 열리면:

- workspace header와 bottom navigation을 잠시 숨긴다.
- terminal chrome은 유지한다.
- terminal 출력 영역과 cursor가 있는 마지막 row를 최대한 보존한다.
- 44px helper-key row는 keyboard 바로 위에 유지한다.

command editor 중 keyboard가 열리면:

- workspace header와 bottom navigation을 숨긴다.
- live-terminal helper row와 recent-command strip을 숨긴다.
- terminal context와 command textarea를 동시에 유지한다.

keyboard가 닫히면 정상 Workspace UI로 돌아온다.

### 짧은 landscape

software keyboard가 없어도 landscape에서 세로 공간이 매우 짧을 수 있다. terminal
페이지가 1023px 이하 폭, 520px 이하 높이의 landscape가 되면 다음 compact 규칙을
사용한다.

- Workspace header는 56px 기본 높이를 유지하고 현재 프로젝트와 홈 복귀를 남긴다.
- bottom navigation은 잠시 숨긴다.
- terminal chrome은 44px로 유지한다.
- 입력에 필수적이지 않은 보조 action을 숨긴다.
- command editor가 열리면 live-terminal helper row와 recent command를 숨긴다.
- terminal과 composer의 bottom이 visual viewport를 넘지 않아야 한다.

terminal chrome, terminal 본문, composer, bottom navigation의 좌우 padding은
`safe-area-inset-left/right`를 고려한다. notch가 있는 iPhone landscape에서도 핵심
터치 컨트롤과 terminal 문자가 safe area 밖에 걸리지 않게 한다.

## 8. Terminal에서 파일 빠른 탐색

- Terminal의 `파일 / Files` 탐색은 현재 Terminal DOM과 tmux 입력 경로를 유지한 채
  native dialog 서랍에서 기존 인증된 파일 목록 응답을 읽는다. 별도 파일 엔진이나
  수정 요청을 복제하지 않는다.
- 서랍에서는 폴더 이동·검색·페이지 이동만 하고, 파일 보기는 새 탭으로 연다.
  업로드·브라우저 편집·이름 변경·삭제는 기존 전체 Files 화면에서 수행한다.
- 서랍은 Esc 또는 닫기 버튼으로 닫으며, 보이는 Files 트리거로 포커스를 되돌린다.
  keyboard-open처럼 하단 탐색이 숨은 상태에서는 보이지 않는 트리거에 포커스를 강제하지 않는다.
- 좁은 모바일 화면에서는 서랍을 화면 전체로 펼치며, 실제 기기·소프트웨어 키보드 검수는
  별도 acceptance에서 수행한다.

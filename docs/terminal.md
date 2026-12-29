# Terminal lifecycle

`terminal.blood` provides the reusable raw-mode terminal lifecycle, input
decoding, resize handling and signal watching used by the interactive
dashboard. It intentionally does not draw dashboard widgets or change default
CLI behavior.

## Public API

All items live in the `main` namespace and use the `std.sys` services declared
in their `needs` clauses.

| API | Purpose |
|---|---|
| `Terminal.enter() -> Terminal fails { TerminalError }` | Validate stdin/stdout are terminals with a cursor-capable `TERM`, enable raw mode, enter the alternate screen, hide the cursor, clear the screen and open signal and input polling. |
| `Terminal.close(move t: Terminal)` | Best-effort teardown: close the poller, reset style/show cursor/leave alternate screen, restore the saved termios mode and restore signal dispositions. |
| `Terminal.poll(mut t: Terminal, timeout_ms: u64) -> TerminalEvent` | Wait up to `timeout_ms` for input, resize, signal, hangup or failure. Checks terminal size at least every `RESIZE_TICK_NS` (50 ms) even while waiting for input. |
| `Terminal.size(t: Terminal) -> TerminalSize` | Last observed `cols` and `rows`. |
| `Terminal.refresh_size(mut t: Terminal) -> Option<TerminalSize>` | Query stdout size and return the new size only when it changed. |
| `Terminal.write(t: Terminal, text: str) -> bool` | Write raw terminal output without SIGPIPE terminating the process; `false` means output is gone. |
| `usable_terminal() -> bool` | True when stdin and stdout are terminals and `TERM` is not `dumb`. |
| `current_size() -> Option<TerminalSize>` | Current stdout terminal size when available. |
| `enter_screen_sequence() -> str` | `ESC[?1049h`, `ESC[?25l`, `ESC[2J`, `ESC[H`. |
| `leave_screen_sequence() -> str` | `ESC[0m`, `ESC[?25h`, `ESC[?1049l`. |
| `TerminalError.message(e)` | User-safe failure text for each `TerminalError` variant. |
| `TerminalSignal.name(s)` | `SIGINT`, `SIGTERM`, `SIGHUP`, `SIGQUIT`, `SIGUSR1` or `SIGUSR2`. |
| `Key.name(k)` | Stable debug name for decoded keys. |

Types:

- `TerminalError`: `NotInteractive`, `UnsupportedTerm`, `SizeFailed`,
  `RawModeFailed`, `OutputFailed`, `SignalFailed`, `PollFailed`.
- `TerminalEvent`: `None`, `Key(Key)`, `Resize(TerminalSize)`,
  `Signal(TerminalSignal)`, `Hangup`, `Failure`.
- `Key`: printable `Char(u32)`, navigation/editing keys, `CtrlC`, `CtrlD`,
  `CtrlL`, `CtrlU`, `CtrlW`, `CtrlZ`, `Escape` and `Unknown`.
- `TerminalSignal`: `Interrupt`, `Terminate`, `Hangup`, `Quit`, `User1`,
  `User2`.
- `TerminalSize`: `cols: u16`, `rows: u16`.

Constants: `RESIZE_TICK_NS` (50 ms), `ESCAPE_TIMEOUT_NS` (60 ms), `INPUT_CHUNK`
(256 bytes).

## Lifecycle and rollback

`Terminal.enter()` performs these stages in order:

1. Validate stdin/stdout are TTYs and `TERM` is not `dumb`.
2. Query the terminal size.
3. Save the current termios mode and enable raw mode on stdin.
4. Enter the alternate screen, hide the cursor and clear the screen.
5. Open the signal watcher for `SIGINT`, `SIGTERM`, `SIGHUP`, `SIGQUIT`,
   `SIGUSR1` and `SIGUSR2`.
6. Open the poller and register stdin plus the signal descriptor.

Every failure rolls back what earlier stages changed:

- Raw mode failure before setup: no terminal state changed.
- Output failure after raw mode: restore raw mode.
- Signal setup failure after screen entry: leave the screen, restore raw mode.
- Poll setup/registration failure after signal setup: close the poller and
  signal watcher, leave the screen, restore raw mode.

`Terminal` is `linear`, so callers must close it. The interactive session
closes it explicitly after the event loop returns and before joining worker
tasks, so terminal restoration is never delayed by an in-flight Docker helper.
`Terminal.close` continues through teardown even if one best-effort step fails;
it never traps on cleanup errors.

`Terminal.poll` returns `.Resize` when stdout dimensions change, `.Signal` for
watched signals, `.Hangup` on EOF/hangup/read failure, `.Failure` on poll
failure and `.Key` after decoding buffered input. Incomplete escape sequences
or UTF-8 scalars wait up to `ESCAPE_TIMEOUT_NS` for continuation; `Ctrl-C`
(`0x03`) in raw mode is decoded as `.Key(.CtrlC)` rather than delivered as
`SIGINT` because raw mode disables `ISIG`. Arrow and editing CSI/SS3 sequences
are decoded into named keys.

## Exit paths and supported signals

The PTY harness verifies restoration after these paths:

| Path | Behavior |
|---|---|
| Normal quit (`q`) | Caller breaks and closes `Terminal`; style, cursor, alternate screen, raw mode and signals restored. |
| Ctrl+C key | Raw input decodes `0x03` as `Key.CtrlC`; caller closes `Terminal` and exits. |
| Catchable signal | `SIGINT`, `SIGTERM`, `SIGHUP`, `SIGQUIT`, `SIGUSR1`, `SIGUSR2` are reported as `TerminalEvent.Signal`; caller closes `Terminal` and exits. |
| Partial initialization failure | Setup stages fail after raw mode, after screen entry or after signal setup; rollback restores mode, screen, cursor, style and signal state. |
| Unsupported `TERM=dumb` | `Terminal.enter()` fails before changing terminal state. |
| PTY disconnect | Closing the PTY master makes polling report hangup or signal; the session exits promptly and leaves no child process. |

Validation uses a real Linux pseudo-terminal: `stty -g` and a line-discipline
echo probe before and after each exit path, escape-sequence checks for alternate
screen/cursor/style restoration, resize while blocked waiting for input, and a
process/process-group liveness check after PTY close.

Run it from the repository root with Blood 0.0.26:

```sh
python3 tests/pty_terminal.py
```

The harness builds a temporary package under the ignored `target/` directory
from `terminal.blood` and `tests/pty_driver.blood`, then removes it. It does not
modify the repository package or default CLI behavior.

## Unsupported signals and uncatchable termination

Signals outside the six watched by `Terminal.enter()` are not handled by the
terminal lifecycle and retain their default disposition (for example
`SIGABRT`, `SIGSEGV`, `SIGBUS`, `SIGKILL` and `SIGSTOP`). Resize is detected by
polling `TIOCGWINSZ` every `RESIZE_TICK_NS`, so `SIGWINCH` is not installed as a
handler.

An uncatchable termination (`SIGKILL`), kernel crash or abrupt power/network
loss cannot run `Terminal.close()`. The terminal can be left in raw mode,
alternate-screen mode or with a hidden cursor. Recovery happens in the local
terminal, not in the killed process:

1. If typing appears dead or invisible, send newline/Ctrl+J and run `reset`.
2. Or restore in steps:

   ```sh
   stty sane
   tput cnorm
   tput rmcup
   reset
   ```

`stty sane` restores cooked mode and echo; `tput cnorm` shows the cursor;
`tput rmcup` leaves the alternate screen; `reset` reinitializes the terminal
and clears leftover modes. If the process was only suspended (`SIGSTOP`), send
`SIGCONT` (`kill -CONT <pid>`) or resume it from the shell, then exit normally.

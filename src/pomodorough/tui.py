from __future__ import annotations

import argparse
import curses
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any, Sequence

from wcwidth import SequenceTextWrapper, iter_graphemes, wcwidth, wcswidth

from .arrival_minutes_wording import arrival_minutes
from .arrival_time_wording import arrival_ended_at
from .break_moment import asks_back_to_it, break_suggestion, in_break
from .core import BREAK_PHASES
from .localization import Strings
from .sentry_monitoring import (
    capture_exception,
    init_sentry_from_environment,
    set_sync_mode,
)
from .shared_core import SharedCoreError
from .storage import Store
from .terminal import InvalidAction, LocalTimer

STORAGE_ERRORS = (OSError, sqlite3.Error, SharedCoreError)
NOTICE_ERRORS = STORAGE_ERRORS + (InvalidAction, KeyError, TypeError, ValueError)
INPUT_INTERVAL_SECONDS = 0.25
FAILURE_REPORT_INTERVAL_SECONDS = 5.0


def _timer_strings(timer: LocalTimer, strings: Strings | None = None) -> Strings:
    candidate = strings or getattr(timer, "strings", None)
    return candidate if isinstance(candidate, Strings) else Strings()


def _display_width(text: str) -> int:
    # Unicode 18, narrow ambiguous characters. Budget for both modern grapheme
    # rendering and curses' scalar writer, which can expand ZWJ/modifier sequences.
    return sum(
        max(wcswidth(cluster), sum(max(0, wcwidth(char)) for char in cluster))
        for cluster in iter_graphemes(text)
    )


class _TerminalTextWrapper(SequenceTextWrapper):
    # wcwidth 0.9.7 passes the line width as limit. It may only shorten the
    # measurement, so the full width stays correct.
    def _width(self, text: str, limit: int | None = None) -> int:
        return _display_width(text)


def _display_text(text: str) -> str:
    # Sanitize only the display copy. ZWJ/ZWNJ and emoji tags belong to clusters.
    return "".join(
        " " if char in "\n\r\v\f" else
        "?" if unicodedata.category(char) in {"Cc", "Cf", "Cs"}
        and char not in {"\u200c", "\u200d"} and not 0xE0020 <= ord(char) <= 0xE007F
        else char
        for char in text.expandtabs()
    )


def _split_cells(text: str, cells: int) -> tuple[str, str]:
    used = 0
    end = 0
    for cluster in iter_graphemes(text):
        used += _display_width(cluster)
        if used > cells:
            break
        end += len(cluster)
    return text[:end], text[end:]


def _wrap_line(text: str, width: int) -> list[str]:
    usable = max(1, width - 1)
    display = "".join(
        cluster if 0 < _display_width(cluster) <= usable else "?"
        for cluster in iter_graphemes(_display_text(text))
    )
    return _TerminalTextWrapper(
        width=usable, control_codes="strict", break_on_hyphens=False,
    ).wrap(display)


def _feedback_lines(message: str, height: int, width: int) -> list[str]:
    rows = max(0, height)
    lines = _wrap_line(message, width)
    if len(lines) <= rows:
        return lines
    if not rows:
        return []
    lines = lines[:rows]
    prefix, _ = _split_cells(lines[-1], max(0, width - 2))
    lines[-1] = prefix.rstrip() + "…"
    return lines


def _reserved_lines(message: str, height: int, width: int, strings: Strings) -> list[str]:
    if height < 2:
        return _wrap_line(message, width)[:max(0, height)]
    quit_tail = _wrap_line(strings.text("tui.keys_quit"), width)[:height]
    feedback_rows = height - len(quit_tail)
    return _feedback_lines(message, feedback_rows, width) + quit_tail


def build_lines(
    state: dict[str, Any],
    history: list[dict[str, Any]],
    width: int,
    message: str = "",
    *,
    strings: Strings | None = None,
    return_task: str | None = None,
    today_tasks: list[dict[str, Any]] | None = None,
    later_tasks: list[dict[str, Any]] | None = None,
) -> list[str]:
    strings = strings or Strings()
    lines: list[str] = []
    # DESIGN §10 order: finished, now, today, later.
    if history:
        lines.extend((strings.text("arrivals.title"), *_history_lines(history, width, strings), ""))
    lines.extend(_timer_lines(state, width, strings))
    lines.extend(_break_lines(state, strings, return_task))
    lines.extend(_sync_attention_lines(state, strings))
    if message:
        lines.extend(("", message))
    if today_tasks:
        lines.extend(("", strings.text("today.section_today")))
        lines.extend(f"  {row['title']}" for row in today_tasks)
    if later_tasks:
        lines.extend(("", strings.text("today.section_later")))
        lines.extend(f"  {row['title']}" for row in later_tasks)
    if not history and not today_tasks and not later_tasks:
        lines.extend(("", strings.text("arrivals.title"), *_history_lines([], width, strings)))
    return lines


def _timer_lines(
    state: dict[str, Any], width: int, strings: Strings
) -> list[str]:
    display = state.get("display", state)
    bar_width = max(10, min(48, width - 12))
    filled = round(display["progress"] * bar_width)
    progress = "#" * filled + "-" * (bar_width - filled)
    phase_label = (
        strings.text("phase.flow")
        if display.get("inFlow")
        else strings.text(f"phase.{display.get('phase', 'focus')}")
    )
    lines = [
        strings.text("brand.name"),
        "",
        phase_label.upper(),
        display["remaining"],
        strings.messages.get(
            f"status.rail.{state['status']}", str(state["status"]).upper()
        ),
        f"[{progress}]",
        "",
        strings.text("tui.keys_primary"),
        strings.text("tui.keys_secondary"),
        strings.text("tui.keys_quit"),
    ]
    if display["taskTitle"] and display.get("phase") not in BREAK_PHASES:
        lines.insert(5, strings.text("terminal.task_upper", task=display["taskTitle"]))
    return lines


def _break_lines(
    state: dict[str, Any], strings: Strings, return_task: str | None
) -> list[str]:
    """DESIGN §5: one suggestion during a break, the question after it.

    The terminal has no task picker, so the question offers Continue and
    Stop for now; the task changes from the desktop window or the CLI.
    """
    if in_break(state) and state.get("timerId"):
        key = break_suggestion(state["timerId"])
        return ["", strings.text(f"break.suggestion.{key}")]
    if not asks_back_to_it(state):
        return []
    keys = strings.text(
        "tui.keys_back_task" if return_task else "tui.keys_back",
        task=return_task or "",
    )
    return ["", strings.text("break.back_title"), keys]


def _return_task_title(timer: LocalTimer) -> str | None:
    """The selected task that space would start focus on after a break."""
    task_id = timer.settings.get("selectedTaskId")
    task = timer.known_tasks.get(task_id) if isinstance(task_id, str) else None
    return task.get("title") if task else None


def _sync_attention_lines(state: dict[str, Any], strings: Strings) -> list[str]:
    """Quiet sync: queued changes say nothing; only a needed choice speaks."""
    if state["historyResolutionPending"]:
        return [strings.text("terminal.history_resolution_pending")]
    return []


def _history_lines(
    history: list[dict[str, Any]], width: int, strings: Strings
) -> list[str]:
    lines = []
    if not history:
        empty_title, empty_detail = strings.text("terminal.history_empty").split("\n", 1)
        lines.extend((empty_title.center(width), empty_detail.center(width)))
    for item in history[:5]:
        phase = strings.text(f"phase.{item.get('phase', 'timer')}")
        if item.get("taskTitle"):
            phase = strings.text(
                "tui.phase_task", phase=phase, task=item["taskTitle"]
            )
        wording = arrival_minutes(item)
        lines.append(
            strings.text(
                (
                    "tui.history_row_planned"
                    if wording.reads_as_planned
                    else "tui.history_row"
                ),
                when=arrival_ended_at(item, strings),
                phase=phase,
                status=strings.text(wording.status_key),
                minutes=wording.minutes,
                # Quiet sync: an arrival waiting to sync looks like any other.
                pending="",
            )
        )
    return lines


def handle_key(timer: LocalTimer, key: int) -> bool:
    if key in (ord("q"), ord("Q")):
        return False
    if key == ord(" "):
        _primary_or_back_to_focus(timer)
    elif key in (ord("f"), ord("F")):
        timer.issue("finish")
    elif key in (ord("x"), ord("X")):
        timer.issue("cancel")
    elif key in (ord("c"), ord("C")):
        timer.issue("dismiss")
    elif key == ord("1"):
        timer.select_phase("focus")
    elif key == ord("2"):
        timer.select_phase("short_break")
    elif key == ord("3"):
        timer.select_phase("long_break")
    elif key in (ord("+"), ord("=")):
        timer.adjust_duration(1)
    elif key in (ord("-"), ord("_")):
        timer.adjust_duration(-1)
    return True


def _primary_or_back_to_focus(timer: LocalTimer) -> None:
    """After a break, space answers "Back to it?" with focus, never a break."""
    if asks_back_to_it(timer.current_timer()) and timer.selected_phase != "focus":
        timer.select_phase("focus")
    timer.primary()


def _draw(
    screen: Any,
    timer: LocalTimer,
    message: str,
    strings: Strings | None = None,
) -> None:
    strings = _timer_strings(timer, strings)
    height, width = screen.getmaxyx()
    state = timer.state(auto_finish=True)
    retained = timer.retained_history(5)
    raw_overview = timer.day_overview() if hasattr(timer, "day_overview") else None
    overview = raw_overview if isinstance(raw_overview, dict) else {}
    screen.erase()
    if height < 12 or width < 40:
        screen.addnstr(
            0, 0, strings.text("tui.too_small"), max(1, width - 1)
        )
    else:
        ordered = _screen_lines(
            state,
            retained,
            height,
            width,
            message,
            strings,
            _return_task_title(timer),
            today_tasks=overview.get("today"),
            later_tasks=overview.get("later"),
        )
        for row, line in enumerate(ordered):
            attribute = curses.A_BOLD if row in (0, 3, 4) else curses.A_NORMAL
            # Rows already fit display cells; curses limits characters, including combining marks.
            screen.addnstr(row, 0, line, max(width - 1, len(line)), attribute)
    screen.refresh()


def _prompt_message(
    prompt: str | None, preview: str, message: str, strings: Strings
) -> str:
    if prompt is None:
        return message
    line = f"{strings.text('tui.prompt_label')}{prompt}"
    return f"{line}  [{preview}]" if preview else line


def _screen_lines(
    state: dict[str, Any], history: list[dict[str, Any]],
    height: int, width: int, message: str, strings: Strings,
    return_task: str | None = None,
    *,
    today_tasks: list[dict[str, Any]] | None = None,
    later_tasks: list[dict[str, Any]] | None = None,
) -> list[str]:
    primary = strings.text("tui.keys_primary")
    secondary = strings.text("tui.keys_secondary")
    legend = (primary, secondary, strings.text("tui.keys_quit"))
    core = [
        line for line in _timer_lines(state, width, strings)
        if line not in ("", *legend)
    ]
    core += [line for line in _break_lines(state, strings, return_task) if line]
    core_wrapped = [row for line in core for row in _wrap_line(line, width)]
    reserved = _reserved_lines(message, max(0, height - len(core)), width, strings)
    content_rows = height - len(reserved)
    ordered = core_wrapped[:content_rows] + reserved
    optional = _sync_attention_lines(state, strings)
    optional += _legend_lines(width, strings)
    optional += _tui_day_sections(history, today_tasks, later_tasks, width, strings)
    optional_wrapped = [row for line in optional for row in _wrap_line(line, width)]
    return ordered + optional_wrapped[:height - len(ordered)]


def _tui_day_sections(
    history: list[dict[str, Any]],
    today_tasks: list[dict[str, Any]] | None,
    later_tasks: list[dict[str, Any]] | None,
    width: int,
    strings: Strings,
) -> list[str]:
    lines = [strings.text("arrivals.title"), *_history_lines(history, width, strings)]
    if isinstance(today_tasks, list) and today_tasks:
        lines.append(strings.text("today.section_today"))
        lines.extend(f"  {row['title']}" for row in today_tasks)
    if isinstance(later_tasks, list) and later_tasks:
        lines.append(strings.text("today.section_later"))
        lines.extend(f"  {row['title']}" for row in later_tasks)
    return lines


def _legend_lines(width: int, strings: Strings) -> list[str]:
    """The key legend, in its short wording when the full one would wrap."""
    full = [strings.text("tui.keys_primary"), strings.text("tui.keys_secondary")]
    if all(len(_wrap_line(line, width)) == 1 for line in full):
        return full
    return [
        strings.text("tui.keys_primary_narrow"),
        strings.text("tui.keys_secondary_narrow"),
    ]


def _report_loop_failure(error: Exception, next_capture_at: float) -> float:
    # One shared budget covers draw/action failures, changing error text, and
    # intermittent recovery. Validation and curses failures stay notice-only.
    now = time.monotonic()
    if isinstance(error, STORAGE_ERRORS) and now >= next_capture_at:
        capture_exception(error)
        return now + FAILURE_REPORT_INTERVAL_SECONDS
    return next_capture_at


def _draw_failure(screen: Any, error: Exception, strings: Strings) -> None:
    # This fallback must not read the timer, storage, or Core again.
    try:
        height, width = screen.getmaxyx()
        screen.erase()
        error_text = str(error) or type(error).__name__
        ordered = _reserved_lines(error_text, height, width, strings)
        ordered += _wrap_line(strings.text("tui.keys_secondary"), width)
        if width > 1:
            for row, line in enumerate(ordered[:height]):
                screen.addnstr(row, 0, line, max(width - 1, len(line)))
        screen.refresh()
    except curses.error:
        # A resize/unavailable output may prevent even the fallback. Input
        # still gets its turn; unexpected exceptions deliberately propagate.
        pass


def _handle_prompt_key(
    timer: LocalTimer, prompt: str, key: int
) -> tuple[str | None, str]:
    if key == 27:
        return None, ""
    if key in (10, 13, curses.KEY_ENTER):
        if prompt.strip():
            timer.typed_start(prompt)
        return None, ""
    if key in (curses.KEY_BACKSPACE, 127, 8):
        return prompt[:-1], ""
    if 32 <= key <= 126:
        return prompt + chr(key), ""
    return prompt, ""


def _prompt_preview(timer: LocalTimer, prompt: str | None) -> str:
    if not prompt or not prompt.strip():
        return ""
    try:
        _result, preview = timer.parse_typed_start(prompt)
    except NOTICE_ERRORS:
        return ""
    return preview


def _run(screen: Any, timer: LocalTimer, strings: Strings | None = None) -> None:
    strings = _timer_strings(timer, strings)
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    screen.timeout(round(INPUT_INTERVAL_SECONDS * 1000))
    message = ""
    prompt: str | None = None
    next_capture_at = float("-inf")
    while True:
        started_at = time.monotonic()
        failed = False
        try:
            shown = (
                _prompt_message(prompt, _prompt_preview(timer, prompt), message, strings)
                if prompt is not None
                else message
            )
            _draw(screen, timer, shown)
        except NOTICE_ERRORS + (curses.error,) as error:
            failed = True
            next_capture_at = _report_loop_failure(error, next_capture_at)
            _draw_failure(screen, error, strings)
        key = screen.getch()
        if key != -1:
            message = ""
            try:
                if prompt is not None:
                    prompt, message = _handle_prompt_key(timer, prompt, key)
                elif key in (ord("/"), 11):
                    prompt = ""
                elif not handle_key(timer, key):
                    return
            except NOTICE_ERRORS as error:
                failed = True
                prompt = None
                next_capture_at = _report_loop_failure(error, next_capture_at)
                message = str(error)
        if failed:
            time.sleep(max(0.0, INPUT_INTERVAL_SECONDS - (time.monotonic() - started_at)))


def main(argv: Sequence[str] | None = None, *, locale: str | None = None) -> int:
    init_sentry_from_environment()
    strings = Strings(locale)
    parser = argparse.ArgumentParser(
        prog="pomodorough-tui",
        description=strings.text("tui.description"),
    )
    parser.add_argument("--data", type=Path, help=strings.text("terminal.data_help"))
    args = parser.parse_args(argv)
    store = None
    result = 0
    try:
        # D62: Store() lives inside the boundary so OSError/sqlite3
        # reports to Sentry and exits 2 like the CLI, never via traceback.
        # D63: SharedCoreError rides STORAGE_ERRORS (wasm load is infra).
        store = Store(args.data.expanduser() if args.data else None)
        set_sync_mode(store.replication_mode)
        timer = LocalTimer(store)
        timer.strings = strings
        curses.wrapper(_run, timer)
    except KeyboardInterrupt:
        result = 130
    except STORAGE_ERRORS as error:
        capture_exception(error)
        print(strings.text("tui.error", error=error), file=sys.stderr)
        result = 2
    except (InvalidAction, KeyError, TypeError, ValueError) as error:
        # CLI parity: corrupt settings/snapshot stays silent (no Sentry
        # capture), exits 2 like cli._run_with_store validation, never
        # via traceback or the excepthook (which would over-capture).
        print(strings.text("tui.error", error=error), file=sys.stderr)
        result = 2
    except curses.error as error:
        print(strings.text("tui.error", error=error), file=sys.stderr)
        result = 2
    finally:
        if store is not None:
            try:
                store.close()
            except STORAGE_ERRORS as error:
                # D64: mirror cli._run_with_store close guard: capture
                # close-path infra, first error wins (success becomes 2,
                # failure keeps its code so close never masks it).
                capture_exception(error)
                if result == 0:
                    print(strings.text("tui.error", error=error), file=sys.stderr)
                    result = 2
    return result


if __name__ == "__main__":
    raise SystemExit(main())

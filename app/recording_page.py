"""What a recording's page offers, state by state (templates/recording_detail.html, mockup 102,
dev/docs/design/standard.md 4.1).

One list per state, read by the header, the upright phone's bar and the header again on a phone
held sideways, so the three can never offer different things (two lists that disagreed in three
places, dev/changelog/2084). A key names an action; the
template draws it (`act_btn` / `act_item` in the page). Pure: it reads columns already loaded
and the facts the route has already worked out, never the disk.
"""
from .database import (
    REC_STATUS_ABORTED, REC_STATUS_ANALYZING, REC_STATUS_COMPLETED, REC_STATUS_CONCATENATING,
    REC_STATUS_CONVERTING, REC_STATUS_FAILED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED,
    REC_STATUS_RETRYING, REC_STATUS_SCHEDULED, RECORDING_PAUSED,
)

# The separator between a menu's groups; the destructive action sits after the last one.
SEP = '-'

# How many of a state's buttons an upright phone's bar holds beside its menu: the main one and
# the next two. The rest go first in the bar's menu (dev/changelog/2085).
PHONE_BAR_BUTTONS = 3


def page_actions(rec, *, play: bool, download: bool, recover_act, gaps_retry: bool,
                 ts_source_available: bool, segment_files_on_disk: bool) -> dict:
    """{'main': key or None, 'side': [keys], 'menu': [keys and SEP]} for the recording's state.

    `play` / `download` are playback.offer()'s answers, `recover_act` and `gaps_retry` the
    route's ('retry-convert', 'retry-concat' or None; whether a converted file with gaps has its
    .ts kept). Every status is named: an unknown one gets View log lines and nothing else.
    Switch channel is never offered while paused: only a group recording capturing right now
    can switch (routes/recordings.py::switch_recording_channel, dev/changelog/2092).
    """
    s = rec.status
    group = rec.group_id is not None
    if s == REC_STATUS_IN_PROGRESS:
        return _acts('stop', (['play'] if play else []) + ['extend'],
                     ['pause'] + (['switch'] if group else []) + ['block', 'find', 'url', 'logs', SEP, 'abort'])
    if s == REC_STATUS_PAUSED:
        return _acts('resume', ['stop', 'extend'] + (['play'] if play else []),
                     ['block', 'find', 'url', 'logs', SEP, 'abort'])
    if s == REC_STATUS_RETRYING:
        return _acts('stop', ['play'] if play else [],
                     ['block', 'find', 'url', 'logs', SEP, 'abort'])
    if s == REC_STATUS_SCHEDULED:
        return _acts('edit', [], ['find', 'url', 'logs', SEP, 'cancel'])
    if s == REC_STATUS_CONCATENATING:
        # The join is the step that makes the file, and nothing can stop it (dev/changelog/867).
        return _acts(None, [], ['retry-concat', 'url', 'logs'])
    if s == REC_STATUS_ANALYZING:
        return _acts('cancel-analysis', [], ['url', 'logs'])
    if s == REC_STATUS_CONVERTING:
        return _acts('cancel-convert', [],
                     (['retry-convert'] if ts_source_available else []) + ['url', 'logs'])
    if s == REC_STATUS_FAILED:
        # Recovery outranks re-recording whenever there is something on disk to recover from
        # (dev/docs/BUGS.md 2026-08-24); Record again stays one click away in the menu.
        menu = ['again'] if recover_act else []
        if not recover_act and not ts_source_available and not segment_files_on_disk:
            menu.append('retry-concat')
        if rec.output_path:
            menu.append('path')
        if download:
            menu.append('download')
        return _acts(recover_act or 'again', ['play'] if play else [],
                     menu + ['url', 'logs', SEP, 'delete'])
    if s in (REC_STATUS_COMPLETED, REC_STATUS_ABORTED):
        # A kept source to convert again from is promoted over Play, the way FAILED promotes
        # recovery (dev/changelog/1247); Play is otherwise the main action (dev/changelog/1312).
        promoted = ('retry-convert-gaps' if gaps_retry
                    else 'retry-convert' if recover_act == 'retry-convert' else None)
        buttons = ([promoted] if promoted else []) + (['play'] if play else [])
        if download and not promoted:
            buttons.append('download')
        # Nothing left to play or convert: Record again is what the banner tells them to do.
        menu = ['again'] if buttons else []
        if not buttons:
            buttons = ['again']
        if download and promoted:
            menu.append('download')
        if rec.output_path:
            menu.append('path')
        if ts_source_available and not promoted:
            menu.append('retry-convert')
        return _acts(buttons[0] if buttons else None, buttons[1:],
                     menu + ['url', 'logs', SEP, 'delete'])
    return _acts(None, [], ['logs'])


def _acts(main, side, menu) -> dict:
    buttons = ([main] if main else []) + list(side)
    return {
        'main': main, 'side': list(side), 'menu': list(menu),
        # The upright phone's bar: its buttons, and what goes first in its menu.
        'bar': buttons[:PHONE_BAR_BUTTONS],
        'bar_menu': buttons[PHONE_BAR_BUTTONS:] + ([SEP] if buttons[PHONE_BAR_BUTTONS:] else []) + list(menu),
    }


def paused_at_seconds(rec):
    """How far into the capture a paused recording stopped: from its start to the last pause.
    None when no pause is on record. The events are loaded with the page."""
    start = rec.started_at or rec.start_time
    pauses = [e.timestamp for e in rec.events if e.event_type == RECORDING_PAUSED]
    if not pauses or start is None:
        return None
    return max(0, int((max(pauses) - start).total_seconds()))


def window_line(rec, now, tz, h24: bool) -> str:
    """The line under a recording's title: its day and window, and the program's own times when
    they differ from the window by a minute or more ("Today, 7:45 PM to 10:45 PM (the program
    8:00 PM to 10:30 PM)"). The scheduled window when the row has one, since that is what the
    person asked for; a stop on another day names its day."""
    from .tz_utils import day_label, format_local, to_local
    start = rec.scheduled_start_time or rec.start_time
    stop = rec.scheduled_stop_time or rec.stop_time

    def t(dt):
        return format_local(dt, 'clock', tz=tz, h24=h24)

    line = f'{day_label(start, now, tz)}, {t(start)} to '
    if stop is not None and to_local(stop, tz).date() != to_local(start, tz).date():
        line += f'{day_label(stop, now, tz)}, '
    line += t(stop)
    ps, pe = rec.program_start_time, rec.program_stop_time
    if ps and pe and (abs((ps - start).total_seconds()) >= 60 or abs((pe - stop).total_seconds()) >= 60):
        line += f' (the program {t(ps)} to {t(pe)})'
    return line

"""do_postprocess on a real local file with the encode stubbed out, for tests that assert on
the analysis phase or on the conversion command rather than on an encoded output.

The conversion's ffmpeg never runs: run_conversion_supervised writes a stand-in part, the part
join writes a stand-in output, and the returned Mock holds every call, so `call_args_list[0][0][2]`
is the first command the conversion would have run. Everything before the encode - the health
read, the damage scan, the picture-and-sound gap read, the format survey - runs for real on
the file. The one copy of this patch stack: tests/test_conversion_gap_fill.py,
tests/test_track_gaps.py (dev/changelog/1649), tests/test_normalize_conversion.py,
tests/test_converted_output_check.py, tests/test_gpu_conversion.py and one test of
tests/test_recording_surfaces_burn_down.py (dev/changelog/2273) all run through it, each with
the hooks stubbed_postprocess() lists.
"""
import contextlib
from unittest import mock

import app.config as cfgmod
import app.postprocessor as ppmod
from app import db, toolchain


def postprocess_config(gather_health_data=False, **pp_overrides):
    """The live config with post-processing set to a software mp4 conversion that moves and
    scripts nothing. `pp_overrides` replace recording.post_process keys."""
    pp = dict({'enabled': True, 'format': 'mp4', 'delete_source': False,
               'reencode_mode': 'damaged', 'pre_output_timeout_seconds': 60,
               'auto_restart': True, 'max_restart_attempts': 3, 'stall_seconds': 0,
               'progress_interval_seconds': 5, 'video_encoder': 'software',
               'video_codec': 'h264', 'max_height': 0, 'audio_channels': 'source',
               'loudness_normalize': False, 'vaapi_decode': False}, **pp_overrides)
    return cfgmod._deep_merge(cfgmod.load_config(), {'recording': {
        'gather_health_data': gather_health_data,
        'move_on_complete': {'enabled': False},
        'post_script': {'enabled': False},
        'post_process': pp,
    }})


def stubbed_postprocess(app, recording_id, ts_path, cfg, out_time, trial_rc=0, *, trial=None,
                        outcomes=(), attempt=None, kept=0.0, produce=None, check=None):
    """Run do_postprocess under `cfg` with the encode stubbed; return the
    run_conversion_supervised Mock (commands() reads what it would have run).

    Every attempt writes the part file it was asked for and succeeds at `out_time`, and the
    part join writes the output. The hooks, each for a module that used to carry its own copy
    of this patch stack (dev/changelog/2273):
      trial_rc  the GPU trial's exit code, or
      trial     a whole `_run_gpu_trial` stand-in (an answer per codec, a record of its calls)
      outcomes  results the first attempts return before one succeeds (a GPU that dies)
      attempt   called as the real one is, after the part is written, for its result
      kept      what salvaging a killed part reports (finalize_part)
      produce   `produce(path)` writes the part and the output, for a test that reads them
      check     a check_converted_output stand-in; the real one runs without it
    """
    pending = iter(outcomes)

    def write(path, stand_in):
        if produce is not None:
            produce(path)
            return
        with open(path, 'wb') as fh:
            fh.write(stand_in)

    def run(app, rid, cmd, part_file, **kw):
        write(part_file, b'p' * 64)
        if attempt is not None:
            return attempt(app, rid, cmd, part_file, **kw)
        return next(pending, None) or ppmod.ConversionResult(True, 'success', out_time=out_time)

    def join(parts, output_path, *a, **k):
        write(output_path, b'o' * 128)
        return ppmod.PartJoinResult(True, 'success', parts=len(parts))

    stub = mock.Mock(side_effect=run)
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(cfgmod, 'load_config', return_value=cfg))
        stack.enter_context(mock.patch.object(ppmod, 'run_conversion_supervised', stub))
        stack.enter_context(mock.patch.object(ppmod, 'join_conversion_parts', join))
        stack.enter_context(mock.patch.object(ppmod, 'finalize_part', lambda part, *a, **k: kept))
        stack.enter_context(mock.patch.object(
            toolchain, '_run_gpu_trial', trial or (lambda *a, **k: (trial_rc, ''))))
        if check is not None:
            stack.enter_context(mock.patch.object(ppmod, 'check_converted_output', check))
        ppmod.do_postprocess(app, recording_id, ts_path)
    db.session.expire_all()
    return stub


def commands(stub):
    """Every command the conversion would have run, in order, from stubbed_postprocess()'s
    Mock."""
    return [call[0][2] for call in stub.call_args_list]

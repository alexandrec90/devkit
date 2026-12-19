"""`scripts/host_resources.py`: every PC's memory and disks, sampled, kept and summed up.

What is pinned here: a sample lands in the file and old ones leave it, the windows' peaks
and averages are over that window alone, and only what stops work gets a colour.
"""

from __future__ import annotations

import datetime as _dt
import json
from collections import namedtuple

from support import load_script

res = load_script("scripts/host_resources.py")
job_claims = load_script("scripts/job_claims.py")
host_memory = load_script("scripts/host_memory.py")

NOW = _dt.datetime(2026, 12, 17, 12, 0, tzinfo=_dt.UTC)
GB = 1024
Usage = namedtuple("Usage", "total used free")


def at(minutes_ago: float) -> str:
    return (NOW - _dt.timedelta(minutes=minutes_ago)).isoformat()


def sample(minutes_ago=0, used=8 * GB, total=32 * GB, commit=10 * GB, free=200 * GB, size=500 * GB):
    return {
        "at": at(minutes_ago),
        "mem_total_mb": total,
        "mem_used_mb": used,
        "commit_total_mb": 40 * GB,
        "commit_used_mb": commit,
        "disks": [{"path": "C:\\", "total_mb": size, "free_mb": free}],
    }


def write(tmp_path, rows):
    path = tmp_path / res.SAMPLES
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


# --- the spellings it copies ----------------------------------------------------------


def test_the_red_floor_is_the_one_heavy_jobs_refuse_below():
    assert res.DISK_FLOOR_MB == job_claims.DISK_FLOOR_MB


def test_the_widest_window_fits_in_what_is_kept():
    assert max(res.WINDOWS_HOURS) <= res.KEEP_HOURS


# --- reading this PC ------------------------------------------------------------------


def test_meminfo_gives_memory_and_commit_in_use():
    text = (
        "MemTotal:       16384000 kB\nMemAvailable:    4096000 kB\n"
        "CommitLimit:    20480000 kB\nCommitted_AS:   10240000 kB\nHugePages_Total: 0\n"
    )
    assert res.meminfo_memory(text) == {
        "mem_total_mb": 16000,
        "mem_used_mb": 12000,
        "commit_total_mb": 20000,
        "commit_used_mb": 10000,
    }


def test_meminfo_without_commit_still_gives_memory_and_without_totals_nothing():
    assert res.meminfo_memory("MemTotal: 2048 kB\nMemAvailable: 1024 kB\n") == {
        "mem_total_mb": 2,
        "mem_used_mb": 1,
    }
    assert res.meminfo_memory("garbage\nMemFree: x kB\n") is None


def test_drive_bits_are_letters_from_a():
    assert res.drives_from_mask(0b1101) == ["A:\\", "C:\\", "D:\\"]
    assert res.drives_from_mask(0) == []


def test_off_windows_the_fixed_drives_are_root_and_windows_memory_is_none(monkeypatch):
    monkeypatch.setattr(res.sys, "platform", "linux")
    assert res.fixed_drives() == ["/"]
    assert res.windows_memory() is None


def test_this_pcs_own_drives_and_memory_read_whatever_platform_it_is():
    drives = res.fixed_drives()
    assert drives and all(isinstance(root, str) for root in drives)
    found = res.windows_memory()
    if res.sys.platform == "win32":
        assert found is not None and found["mem_total_mb"] >= found["mem_used_mb"] >= 0
    else:
        assert found is None


def test_memory_reads_meminfo_off_windows_and_nothing_when_it_cannot(monkeypatch, tmp_path):
    monkeypatch.setattr(res.sys, "platform", "linux")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 2048 kB\nMemAvailable: 1024 kB\n", encoding="utf-8")
    monkeypatch.setattr(res, "MEMINFO", meminfo)
    assert res.memory() == {"mem_total_mb": 2, "mem_used_mb": 1}
    monkeypatch.setattr(res, "MEMINFO", tmp_path / "missing")
    assert res.memory() is None


def test_parse_at_reads_a_stamp_as_utc_and_junk_as_nothing():
    assert res.parse_at("2026-12-17T12:00:00") == NOW
    assert res.parse_at("2026-12-17T12:00:00+00:00") == NOW
    assert res.parse_at("never") is None
    assert res.parse_at(None) is None


def test_a_disk_that_will_not_answer_is_left_out():
    def usage(root):
        if root == "Z:\\":
            raise OSError("not ready")
        return Usage(500 * GB * 1024 * 1024, 0, 120 * GB * 1024 * 1024)

    assert res.disks(["C:\\", "Z:\\"], usage) == [
        {"path": "C:\\", "total_mb": 500 * GB, "free_mb": 120 * GB}
    ]


def test_a_live_sample_has_a_stamp_and_at_least_one_disk():
    """The one test that reads this PC: whatever it is, a sample is the same shape."""
    taken = res.sample(NOW)
    assert taken["at"] == "2026-12-17T12:00:00+00:00"
    assert taken["disks"] and all(d["total_mb"] >= d["free_mb"] >= 0 for d in taken["disks"])
    assert 0.0 <= taken.get("cpu_busy_pct", 0.0) <= 100.0
    json.dumps(taken)


def test_cpu_busy_is_the_share_of_ticks_not_idle_between_two_reads():
    """de16c769: a PC whose jobs ran twenty times their length for 25 minutes left samples
    of memory and disk alone, which could not say whether the CPU was why."""
    reads = iter([(100, 1000), (130, 1200)])
    waited = []
    assert res.cpu_busy_pct(lambda: next(reads), waited.append) == 85.0
    assert waited == [res.CPU_INTERVAL]
    assert res.cpu_busy_pct(lambda: None, lambda _s: None) is None
    same = iter([(1, 10), (1, 10)])
    assert res.cpu_busy_pct(lambda: next(same), lambda _s: None) is None  # no ticks passed
    assert res.cpu_times() is None or len(res.cpu_times()) == 2
    win = res.windows_cpu_times()  # None off Windows; on it, idle is part of the total
    assert win is None or 0 <= win[0] <= win[1]


def test_proc_stat_counts_io_wait_as_idle_and_a_body_with_no_cpu_line_as_nothing():
    body = "cpu  10 0 20 60 10 0 0 0 0 0\ncpu0 5 0 10 30 5 0 0 0 0 0\n"
    assert res.proc_stat_cpu_times(body) == (70, 100)
    assert res.proc_stat_cpu_times("intr 1 2 3\n") is None


def test_a_sample_leaves_out_a_cpu_reading_it_could_not_take():
    assert "cpu_busy_pct" not in res.sample(NOW, busy=lambda: None)
    assert res.sample(NOW, busy=lambda: 42.5)["cpu_busy_pct"] == 42.5


# --- the samples file -----------------------------------------------------------------


def test_record_appends_one_sample_and_drops_what_is_past_a_week(tmp_path):
    week_old = sample(minutes_ago=res.KEEP_HOURS * 60 + 5)
    recent = sample(minutes_ago=5)
    write(tmp_path, [week_old, recent])
    new = sample(minutes_ago=0)
    res.record(tmp_path, NOW, probe=lambda: new)
    assert res.read(tmp_path / res.SAMPLES) == [recent, new]
    assert not (tmp_path / res.SAMPLES).with_suffix(".tmp").exists()


def test_record_starts_the_file_and_its_folder(tmp_path):
    res.record(tmp_path, NOW, probe=lambda: sample())
    assert len(res.read(tmp_path / res.SAMPLES)) == 1


def test_read_skips_broken_lines_and_sorts_by_time(tmp_path):
    path = write(tmp_path, [sample(1), sample(10)])
    path.write_text(
        path.read_text(encoding="utf-8") + "{half\n[]\n" + '{"at": "never"}\n', encoding="utf-8"
    )
    assert [s["at"] for s in res.read(path)] == [at(10), at(1)]
    assert res.read(tmp_path / "missing.jsonl") == []


def test_a_sample_from_the_future_is_not_kept():
    assert res.kept([sample(-30), sample(30)], NOW) == [sample(30)]


# --- summing up -----------------------------------------------------------------------


def test_a_window_holds_the_peak_and_average_of_its_own_samples_only():
    samples = [
        sample(minutes_ago=300, used=30 * GB, free=50 * GB),  # outside the hour
        sample(minutes_ago=50, used=10 * GB, commit=12 * GB, free=100 * GB),
        sample(minutes_ago=5, used=20 * GB, commit=14 * GB, free=80 * GB),
    ]
    hour = res.window(samples, NOW, 1)
    assert hour["samples"] == 2
    assert hour["mem_used_mb"] == {"peak": 20 * GB, "avg": 15 * GB}
    assert hour["commit_used_mb"] == {"peak": 14 * GB, "avg": 13 * GB}
    assert hour["disks"] == {"C:\\": {"low": 80 * GB, "avg": 90 * GB}}
    six = res.window(samples, NOW, 6)
    assert six["mem_used_mb"]["peak"] == 30 * GB and six["disks"]["C:\\"]["low"] == 50 * GB


def test_an_empty_window_says_so_rather_than_zero():
    window = res.window([sample(minutes_ago=120)], NOW, 1)
    assert window["samples"] == 0 and window["mem_used_mb"] is None and window["disks"] == {}


def test_no_samples_is_grey_not_amber(tmp_path):
    """Whether the sampler runs is the scheduler's verdict, on the jobs tab."""
    got = res.view(tmp_path, NOW)
    assert (
        got["state"] == res.IDLE and got["latest"] is None and "devkit-resources" in got["detail"]
    )


def test_a_healthy_pc_is_green_with_every_window(tmp_path):
    write(tmp_path, [sample(10), sample(0)])
    got = res.view(tmp_path, NOW)
    assert got["state"] == res.OK and got["detail"] == ""
    assert got["latest"] == sample(0)
    assert sorted(got["windows"], key=int) == [str(h) for h in res.WINDOWS_HOURS]
    json.dumps(got)


def test_a_disk_below_the_heavy_job_floor_is_red(tmp_path):
    write(tmp_path, [sample(free=res.DISK_FLOOR_MB - 1)])
    got = res.view(tmp_path, NOW)
    assert got["state"] == res.FAIL and "heavy jobs" in got["detail"]


def test_a_disk_under_a_tenth_free_is_amber():
    assert (
        res.disk_level({"path": "D:\\", "total_mb": 2000 * GB, "free_mb": 150 * GB})[0] == res.WARN
    )
    assert res.disk_level({"path": "D:\\", "total_mb": 2000 * GB, "free_mb": 250 * GB})[0] == res.OK


def test_memory_short_of_what_a_job_leaves_is_amber_and_busy_memory_is_not():
    short = sample(used=32 * GB - host_memory.FLOOR_MB + 1)
    assert res.memory_level(short)[0] == res.WARN
    assert res.memory_level(sample(used=28 * GB))[0] == res.OK
    assert res.memory_level({"at": at(0)})[0] == res.OK, "unreadable memory is no verdict"


def test_the_worst_reading_wins_and_every_reason_is_said(tmp_path):
    write(tmp_path, [sample(used=32 * GB, free=1 * GB)])
    got = res.view(tmp_path, NOW)
    assert got["state"] == res.FAIL
    assert "memory" in got["detail"] and "C:\\" in got["detail"]


def test_record_then_show_from_the_command_line(tmp_path, monkeypatch, capsys):
    """Stamped at the real clock: the command line reads no injected time."""
    taken = {**sample(), "at": res._iso(_dt.datetime.now(_dt.UTC))}
    monkeypatch.setattr(res, "sample", lambda now=None: taken)
    assert res.main(["record"], root=tmp_path) == 0
    assert "logs/resources.jsonl" in capsys.readouterr().out
    assert res.main(["show"], root=tmp_path) == 0
    assert json.loads(capsys.readouterr().out)["latest"] == taken

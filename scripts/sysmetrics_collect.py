#!/usr/local/munkireport/munkireport-python3
"""Apple Silicon snapshot collector. One sample per run, stored in SQLite.

Version: 19
"""

import ctypes
import fcntl
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
import time
from ctypes import (
    POINTER,
    Structure,
    byref,
    c_char,
    c_int,
    c_int32,
    c_long,
    c_size_t,
    c_uint,
    c_uint8,
    c_uint32,
    c_uint64,
    c_void_p,
    create_string_buffer,
    sizeof,
)

SCRIPT_VERSION = '19'
# Drop proc_cpu maps written before this version (v12 stored raw mach ticks).
PROC_CPU_NS_SINCE = 13
MAX_RATE_GAP_SECONDS = 10 * 60
MIN_RATE_SECONDS = 60
DEFAULT_DB = '/Library/MunkiReport/sysmetrics/sysmetrics.sqlite'
DEFAULT_RETENTION_DAYS = 15
SAMPLE_KIND = 'snapshot'
TOP_PROCS_CPU_COUNT = 10
TOP_PROCS_MEM_COUNT = 3
TOP_PROCS_CPU_FLOOR = 2.0
TOP_PROCS_NAME_LEN = 64
TOP_PROCS_CPU_MAX = 9999.9
TOP_PROCS_RSS_MAX_MB = 1048576
TOP_PROCS_FIELD_MAX = 2000
# Wire separators and HTML/control noise — keep Unicode letters for localized apps.
TOP_PROCS_NAME_BAD = re.compile(r'[\x00-\x1f\x7f<>|"\'#;,\\\\]|[\r\n]')
HELPER_NAME_RE = re.compile(r'^(.+?) Helper(?: \([^)]+\))?$')
WEBKIT_NAME_RE = re.compile(r'^com\.apple\.WebKit(?:\.|$)', re.IGNORECASE)

CPU_STATE_USER = 0
CPU_STATE_SYSTEM = 1
CPU_STATE_IDLE = 2
CPU_STATE_NICE = 3
HOST_CPU_LOAD_INFO = 3
HOST_CPU_LOAD_INFO_COUNT = 4

PROC_ALL_PIDS = 1
PROC_PIDTBSDINFO = 3
PROC_PIDTASKINFO = 4
PROC_PIDPATHINFO_MAXSIZE = 4 * 1024
RUSAGE_INFO_V0 = 0

SKIP_NET_EXACT = {'lo0'}
SKIP_NET_PREFIXES = ('utun', 'bridge', 'gif', 'stf', 'anpi', 'ap', 'awdl', 'llw')


class HostCpuLoadInfo(Structure):
    _fields_ = [('cpu_ticks', c_uint * 4)]


class Timeval(Structure):
    _fields_ = [('tv_sec', c_long), ('tv_usec', c_int32)]


class MachTimebaseInfo(Structure):
    _fields_ = [('numer', c_uint32), ('denom', c_uint32)]


# Cached mach_timebase_info — proc_pidinfo CPU fields are mach ticks, not ns.
# _MACH_TIMEBASE_READY False = not queried; True + None = failed; True + tuple = ok.
_MACH_TIMEBASE = None
_MACH_TIMEBASE_READY = False


class ProcBsdInfo(Structure):
    _fields_ = [
        ('pbi_flags', c_uint32),
        ('pbi_status', c_uint32),
        ('pbi_xstatus', c_uint32),
        ('pbi_pid', c_uint32),
        ('pbi_ppid', c_uint32),
        ('pbi_uid', c_uint32),
        ('pbi_gid', c_uint32),
        ('pbi_ruid', c_uint32),
        ('pbi_rgid', c_uint32),
        ('pbi_svuid', c_uint32),
        ('pbi_svgid', c_uint32),
        ('rfu_1', c_uint32),
        ('pbi_comm', c_char * 16),
        ('pbi_name', c_char * 32),
        ('pbi_nfiles', c_uint32),
        ('pbi_pgid', c_uint32),
        ('pbi_pjobc', c_uint32),
        ('e_tdev', c_uint32),
        ('e_tpgid', c_uint32),
        ('pbi_nice', c_int),
        ('pbi_start_tvsec', c_uint64),
        ('pbi_start_tvusec', c_uint64),
    ]


class ProcTaskInfo(Structure):
    _fields_ = [
        ('pti_virtual_size', c_uint64),
        ('pti_resident_size', c_uint64),
        ('pti_total_user', c_uint64),
        ('pti_total_system', c_uint64),
        ('pti_threads_user', c_uint64),
        ('pti_threads_system', c_uint64),
        ('pti_policy', c_int),
        ('pti_faults', c_int),
        ('pti_pageins', c_int),
        ('pti_cow_faults', c_int),
        ('pti_messages_sent', c_int),
        ('pti_messages_received', c_int),
        ('pti_syscalls_mach', c_int),
        ('pti_syscalls_unix', c_int),
        ('pti_csw', c_int),
        ('pti_threadnum', c_int),
        ('pti_numrunning', c_int),
        ('pti_priority', c_int),
    ]


# Activity Monitor–style memory; V0 is enough for ri_phys_footprint.
class RusageInfoV0(Structure):
    _fields_ = [
        ('ri_uuid', c_uint8 * 16),
        ('ri_user_time', c_uint64),
        ('ri_system_time', c_uint64),
        ('ri_pkg_idle_wkups', c_uint64),
        ('ri_interrupt_wkups', c_uint64),
        ('ri_pageins', c_uint64),
        ('ri_wired_size', c_uint64),
        ('ri_resident_size', c_uint64),
        ('ri_phys_footprint', c_uint64),
        ('ri_proc_start_abstime', c_uint64),
        ('ri_proc_exit_abstime', c_uint64),
    ]


def log(message):
    print('%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), message), flush=True)


def sysctl_value(key):
    try:
        proc = subprocess.run(
            ['/usr/sbin/sysctl', '-n', key],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip()
    return value or None


def is_apple_silicon():
    return sysctl_value('hw.optional.arm64') == '1'


def logical_cpu_count():
    """Logical CPU count, or None if unavailable.

    Do not fall back to 1 — that makes the sanity cap drop every multi-core job.
    """
    for key in ('hw.logicalcpu', 'hw.ncpu'):
        raw = sysctl_value(key)
        if raw and raw.isdigit():
            count = int(raw)
            if count > 0:
                return count
    return None


def wake_time_seconds():
    """Latest wake time, or None. Mid-gap wake drops the interval rates."""
    libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    libc.sysctlbyname.argtypes = [
        ctypes.c_char_p,
        c_void_p,
        POINTER(c_size_t),
        c_void_p,
        c_size_t,
    ]
    libc.sysctlbyname.restype = c_int
    tv = Timeval()
    size = c_size_t(sizeof(tv))
    status = libc.sysctlbyname(b'kern.waketime', byref(tv), byref(size), None, 0)
    if status != 0 or tv.tv_sec <= 0:
        return None
    return int(tv.tv_sec)


def mach_timebase():
    """(numer, denom) for mach ticks → ns, or None if unavailable."""
    global _MACH_TIMEBASE, _MACH_TIMEBASE_READY
    if _MACH_TIMEBASE_READY:
        return _MACH_TIMEBASE
    libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    libc.mach_timebase_info.argtypes = [POINTER(MachTimebaseInfo)]
    libc.mach_timebase_info.restype = c_int
    info = MachTimebaseInfo()
    if libc.mach_timebase_info(byref(info)) != 0 or info.denom == 0:
        # (1,1) would under-count Apple Silicon CPU by ~125/3 — skip instead.
        log('mach_timebase_info failed; skipping process CPU')
        _MACH_TIMEBASE = None
    else:
        _MACH_TIMEBASE = (int(info.numer), int(info.denom))
    _MACH_TIMEBASE_READY = True
    return _MACH_TIMEBASE


def mach_ticks_to_ns(ticks):
    tb = mach_timebase()
    if not tb:
        return -1
    numer, denom = tb
    return int(ticks) * numer // denom


def run_cmd(args, timeout):
    try:
        return subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def cpu_ticks():
    libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    libc.mach_host_self.restype = c_uint
    libc.mach_host_self.argtypes = []
    libc.host_statistics.restype = c_int
    libc.host_statistics.argtypes = [
        c_uint,
        c_int,
        c_void_p,
        POINTER(c_uint),
    ]
    info = HostCpuLoadInfo()
    count = c_uint(HOST_CPU_LOAD_INFO_COUNT)
    status = libc.host_statistics(
        libc.mach_host_self(),
        HOST_CPU_LOAD_INFO,
        byref(info),
        byref(count),
    )
    if status != 0:
        return None
    return [int(info.cpu_ticks[i]) for i in range(4)]


def cpu_percents(before, after):
    if not before or not after:
        return None, None, None
    deltas = [max(0, after[i] - before[i]) for i in range(4)]
    total = sum(deltas)
    if total <= 0:
        return None, None, None
    user = (deltas[CPU_STATE_USER] + deltas[CPU_STATE_NICE]) * 100.0 / total
    system = deltas[CPU_STATE_SYSTEM] * 100.0 / total
    idle = deltas[CPU_STATE_IDLE] * 100.0 / total
    return user, system, idle


def load_avgs():
    raw = sysctl_value('vm.loadavg')
    if not raw:
        return None, None, None
    nums = re.findall(r'[0-9]+(?:\.[0-9]+)?', raw)
    if len(nums) < 3:
        return None, None, None
    return float(nums[0]), float(nums[1]), float(nums[2])


def unit_to_mb(number, unit):
    scale = {
        'K': 1.0 / 1024.0,
        'M': 1.0,
        'G': 1024.0,
        'T': 1024.0 * 1024.0,
    }
    return float(number) * scale.get((unit or 'M').upper(), 1.0)


def swap_used_mb():
    raw = sysctl_value('vm.swapusage')
    if not raw:
        return None
    match = re.search(r'used\s*=\s*([0-9]+(?:\.[0-9]+)?)([KMGT])?', raw)
    if not match:
        return None
    return unit_to_mb(match.group(1), match.group(2))


def memory_sample():
    proc = run_cmd(['/usr/bin/vm_stat'], 10)
    if proc is None or proc.returncode != 0:
        return None, None, None
    text = proc.stdout.decode('utf-8', errors='replace')
    size_match = re.search(r'page size of (\d+) bytes', text)
    if not size_match:
        return None, None, None
    page_size = int(size_match.group(1))
    pages = {}
    for line in text.splitlines():
        if ':' not in line:
            continue
        key, val = line.split(':', 1)
        digits = re.sub(r'[^0-9]', '', val)
        if digits:
            pages[key.strip().strip('"')] = int(digits)

    def pages_of(name):
        return pages.get(name, 0)

    used_pages = (
        pages_of('Pages active')
        + pages_of('Pages wired down')
        + pages_of('Pages occupied by compressor')
    )
    used_bytes = used_pages * page_size
    compressed_bytes = pages_of('Pages occupied by compressor') * page_size
    memsize_raw = sysctl_value('hw.memsize')
    memsize = int(memsize_raw) if memsize_raw and memsize_raw.isdigit() else 0
    used_mb = used_bytes / (1024.0 * 1024.0)
    compressed_mb = compressed_bytes / (1024.0 * 1024.0)
    used_pct = None
    if memsize > 0:
        used_pct = min(100.0, max(0.0, used_bytes * 100.0 / memsize))
    return used_pct, used_mb, compressed_mb


def disk_bytes():
    proc = run_cmd(['/usr/sbin/ioreg', '-r', '-c', 'IOBlockStorageDriver', '-d', '2'], 20)
    if proc is None or proc.returncode != 0:
        return None, None
    text = proc.stdout.decode('utf-8', errors='replace')
    reads = []
    writes = []
    for block in text.split('+-o IOBlockStorageDriver'):
        if 'Apple Disk Image Media' in block:
            continue
        reads.extend(int(n) for n in re.findall(r'Bytes \(Read\)"=(\d+)', block))
        writes.extend(int(n) for n in re.findall(r'Bytes \(Write\)"=(\d+)', block))
    if not reads and not writes:
        return None, None
    return sum(reads), sum(writes)


def net_bytes():
    # -n skips reverse DNS; without it netstat can block for seconds on mDNS.
    proc = run_cmd(['/usr/sbin/netstat', '-ibn'], 15)
    if proc is None or proc.returncode != 0:
        return None, None
    text = proc.stdout.decode('utf-8', errors='replace')
    link_re = re.compile(
        r'^(?P<name>\S+)\s+\d+\s+<Link#[^>]+>\s+'
        r'(?:(?:[0-9a-fA-F]{1,2}:){5}[0-9a-fA-F]{1,2}\s+)?'
        r'\d+\s+\d+\s+(?P<ibytes>\d+)\s+'
        r'\d+\s+\d+\s+(?P<obytes>\d+)'
    )
    ibytes = 0
    obytes = 0
    matched = False
    for line in text.splitlines():
        match = link_re.match(line.strip())
        if not match:
            continue
        name = match.group('name').rstrip('*')
        if name in SKIP_NET_EXACT or name.startswith(SKIP_NET_PREFIXES):
            continue
        matched = True
        ibytes += int(match.group('ibytes'))
        obytes += int(match.group('obytes'))
    if not matched:
        return None, None
    return ibytes, obytes


def powermetrics_sample():
    proc = run_cmd(
        [
            '/usr/bin/powermetrics',
            '-s', 'cpu_power,gpu_power,thermal',
            '-n', '1',
            '-i', '1000',
            '-f', 'plist',
        ],
        30,
    )
    if proc is None or not proc.stdout:
        return {}
    text = proc.stdout.replace(b'&', b'and').decode('utf-8', errors='replace')
    start = text.find('<plist')
    end = text.rfind('</plist>')
    if start < 0 or end < 0:
        return {}
    blob = text[start:end + len('</plist>')]
    try:
        data = plistlib.loads(blob.encode('utf-8'))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def milliwatts_to_watts(value):
    try:
        return float(value) / 1000.0
    except (TypeError, ValueError):
        return None


def power_fields(plist):
    gpu_busy = None
    package_watts = None
    cpu_watts = None
    gpu_watts = None
    ane_watts = None
    thermal = None
    gpu = plist.get('gpu')
    if isinstance(gpu, dict) and 'idle_ratio' in gpu:
        try:
            gpu_busy = (1.0 - float(gpu['idle_ratio'])) * 100.0
        except (TypeError, ValueError):
            gpu_busy = None
    processor = plist.get('processor')
    if isinstance(processor, dict):
        package_watts = milliwatts_to_watts(processor.get('combined_power'))
        cpu_watts = milliwatts_to_watts(processor.get('cpu_power'))
        gpu_watts = milliwatts_to_watts(processor.get('gpu_power'))
        ane_watts = milliwatts_to_watts(processor.get('ane_power'))
    if plist.get('thermal_pressure') is not None:
        thermal = str(plist.get('thermal_pressure'))
    return gpu_busy, package_watts, cpu_watts, gpu_watts, ane_watts, thermal


def memory_pressure():
    """Percent, as iStat Menus shows it. Lower is better.

    kern.memorystatus_level is the system-wide free percentage, the same
    number the memory_pressure command prints. Pressure is what remains.
    """
    raw = sysctl_value('kern.memorystatus_level')
    if raw is None or not raw.isdigit():
        return None
    free = int(raw)
    if free < 0:
        return None
    if free > 100:
        free = 100
    return 100 - free


def process_display_name(comm):
    """Basename; Foo Helper and WebKit workers roll into one display name."""
    if not comm:
        return ''
    name = os.path.basename(comm.strip())
    if name.endswith('.app'):
        name = name[:-4]
    match = HELPER_NAME_RE.match(name)
    if match:
        name = match.group(1)
    if WEBKIT_NAME_RE.match(name):
        name = 'WebKit'
    name = TOP_PROCS_NAME_BAD.sub(' ', name)
    name = re.sub(r'\s+', ' ', name).strip()
    if len(name) > TOP_PROCS_NAME_LEN:
        name = name[:TOP_PROCS_NAME_LEN].rstrip()
    return name


def clamp_cpu(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or not (number == number):  # NaN
        return None
    if number > TOP_PROCS_CPU_MAX:
        number = TOP_PROCS_CPU_MAX
    return number


def clamp_rss_mb(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or not (number == number):
        return None
    number = int(round(number))
    if number > TOP_PROCS_RSS_MAX_MB:
        number = TOP_PROCS_RSS_MAX_MB
    return number


def rate_elapsed(prev_ts, now_ts):
    """Wall seconds usable for interval rates, or None.

    A wake inside the gap would shorten the denominator while CPU/disk/net
    counters still include pre-sleep work, so drop the interval instead.
    """
    if prev_ts is None or now_ts is None:
        return None
    gap = int(now_ts) - int(prev_ts)
    if gap <= 0 or gap > MAX_RATE_GAP_SECONDS:
        return None
    wake = wake_time_seconds()
    if wake is not None and wake > prev_ts and wake < now_ts:
        return None
    if gap < MIN_RATE_SECONDS:
        return None
    return gap


def list_pids(libc):
    libc.proc_listpids.argtypes = [c_int, c_uint32, c_void_p, c_int]
    libc.proc_listpids.restype = c_int
    size = libc.proc_listpids(PROC_ALL_PIDS, 0, None, 0)
    if size <= 0:
        return []
    buf = (c_uint32 * (size // 4 + 64))()
    got = libc.proc_listpids(PROC_ALL_PIDS, 0, byref(buf), sizeof(buf))
    if got <= 0:
        return []
    count = got // 4
    return [int(buf[i]) for i in range(count) if buf[i]]


def process_footprint_mb(libc, pid, resident_fallback_mb):
    """Physical footprint MB (Activity Monitor Memory), else resident size."""
    info = RusageInfoV0()
    if libc.proc_pid_rusage(pid, RUSAGE_INFO_V0, byref(info)) == 0:
        return float(info.ri_phys_footprint) / (1024.0 * 1024.0)
    return float(resident_fallback_mb)


def process_walk():
    """Map (pid, start_sec, start_usec) -> {name, cpu_ns, mem_mb}, or None on failure.

    mem_mb is ri_phys_footprint when available (falls back to resident size).
    """
    if mach_timebase() is None:
        return None
    libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    libc.proc_pidinfo.argtypes = [c_int, c_int, c_uint64, c_void_p, c_int]
    libc.proc_pidinfo.restype = c_int
    libc.proc_pidpath.argtypes = [c_int, c_void_p, c_uint32]
    libc.proc_pidpath.restype = c_int
    libc.proc_pid_rusage.argtypes = [c_int, c_int, c_void_p]
    libc.proc_pid_rusage.restype = c_int

    pids = list_pids(libc)
    if not pids:
        # Empty pid list on a running Mac means the walk failed.
        return None

    out = {}
    pathbuf = create_string_buffer(PROC_PIDPATHINFO_MAXSIZE)
    for pid in pids:
        bsd = ProcBsdInfo()
        task = ProcTaskInfo()
        if libc.proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, byref(bsd), sizeof(bsd)) <= 0:
            continue
        if libc.proc_pidinfo(pid, PROC_PIDTASKINFO, 0, byref(task), sizeof(task)) <= 0:
            continue
        path = ''
        if libc.proc_pidpath(pid, pathbuf, PROC_PIDPATHINFO_MAXSIZE) > 0:
            path = pathbuf.value.decode('utf-8', errors='replace')
        name = process_display_name(path) or process_display_name(
            bsd.pbi_name.decode('utf-8', errors='replace')
        ) or process_display_name(
            bsd.pbi_comm.decode('utf-8', errors='replace')
        )
        if not name:
            continue
        # pti_total_* are mach absolute-time ticks, not nanoseconds.
        cpu_ns = mach_ticks_to_ns(
            int(task.pti_total_user) + int(task.pti_total_system)
        )
        if cpu_ns < 0:
            continue
        resident_mb = float(task.pti_resident_size) / (1024.0 * 1024.0)
        mem_mb = process_footprint_mb(libc, pid, resident_mb)
        key = (int(bsd.pbi_pid), int(bsd.pbi_start_tvsec), int(bsd.pbi_start_tvusec))
        out[key] = {
            'name': name,
            'cpu_ns': cpu_ns,
            'mem_mb': mem_mb,
            'start_sec': int(bsd.pbi_start_tvsec),
        }
    if not out:
        return None
    return out


def script_version_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def process_cpu_deltas(prev_map, cur_map, elapsed, now_ts, ncpu):
    """List of (name, cpu_percent, mem_mb) from interval CPU work."""
    if not cur_map or not elapsed or elapsed < MIN_RATE_SECONDS:
        return []
    prev_map = prev_map or {}
    max_cpu_sec = float(ncpu) * float(elapsed) * 1.25
    rows = []
    for key, cur in cur_map.items():
        cpu_ns = cur['cpu_ns']
        start_sec = cur['start_sec']
        prev = prev_map.get(key)
        if prev is not None:
            delta_ns = cpu_ns - int(prev['cpu_ns'])
            if delta_ns < 0:
                continue
            cpu_sec = delta_ns / 1e9
        elif start_sec >= (now_ts - elapsed):
            # Born during the interval: credit lifetime CPU, capped.
            cpu_sec = min(cpu_ns / 1e9, float(ncpu) * float(elapsed))
        else:
            # Alive before previous sample but missing from map — skip.
            continue
        if cpu_sec > max_cpu_sec:
            continue
        pct = 100.0 * cpu_sec / float(elapsed)
        cpu = clamp_cpu(pct)
        # Wire still uses the rss slot; value is phys footprint (or RSS fallback).
        mem = clamp_rss_mb(cur['mem_mb'])
        if cpu is None or mem is None:
            continue
        rows.append((cur['name'], cpu, float(mem)))
    return rows


def coalesce_processes(rows):
    """Sum CPU and phys footprint for a shared display name (app total)."""
    by_name = {}
    for name, cpu, mem_mb in rows:
        if name not in by_name:
            by_name[name] = [0.0, 0.0]
        by_name[name][0] += cpu
        by_name[name][1] += mem_mb
    out = []
    for name, vals in by_name.items():
        cpu = clamp_cpu(vals[0])
        mem = clamp_rss_mb(vals[1])
        if cpu is None or mem is None:
            continue
        out.append((name, cpu, float(mem)))
    return out


def top_process_lists(rows):
    """Top CPU (floored) and top footprint lists after coalescing helpers."""
    coalesced = coalesce_processes(rows)
    by_cpu = sorted(coalesced, key=lambda item: item[1], reverse=True)
    by_mem = sorted(coalesced, key=lambda item: item[2], reverse=True)
    cpu_top = [row for row in by_cpu if row[1] >= TOP_PROCS_CPU_FLOOR][:TOP_PROCS_CPU_COUNT]
    mem_top = by_mem[:TOP_PROCS_MEM_COUNT]
    return cpu_top, mem_top


def encode_top_procs(elapsed, cpu_top, mem_top):
    """Interval form: d{elapsed}:c:name|cpu|mem;...#m:name|cpu|mem;...

    mem is summed physical footprint MB for the coalesced display name.
    """
    if elapsed is None or elapsed < MIN_RATE_SECONDS:
        return None
    c_parts = []
    for name, cpu, mem_mb in cpu_top:
        cpu = clamp_cpu(cpu)
        mem = clamp_rss_mb(mem_mb)
        if not name or cpu is None or mem is None:
            continue
        c_parts.append('%s|%.1f|%d' % (name, cpu, mem))
    m_parts = []
    for name, cpu, mem_mb in mem_top:
        cpu = clamp_cpu(cpu)
        mem = clamp_rss_mb(mem_mb)
        if not name or cpu is None or mem is None:
            continue
        m_parts.append('%s|%.1f|%d' % (name, cpu, mem))
    text = 'd%d:c:%s#m:%s' % (int(elapsed), ';'.join(c_parts), ';'.join(m_parts))
    if len(text) > TOP_PROCS_FIELD_MAX:
        return None
    return text


def rate(previous, current, elapsed):
    if previous is None or current is None or not elapsed or elapsed <= 0:
        return None
    delta = current - previous
    if delta < 0:
        return None
    return delta / float(elapsed)


def interval_rates(prev, row, elapsed):
    """Bytes/sec over the previous interval."""
    empty = {
        'disk_r_bps': None,
        'disk_w_bps': None,
        'net_in_bps': None,
        'net_out_bps': None,
    }
    if not prev or elapsed is None:
        return empty
    return {
        'disk_r_bps': rate(prev[1], row['disk_r_bytes'], elapsed),
        'disk_w_bps': rate(prev[2], row['disk_w_bytes'], elapsed),
        'net_in_bps': rate(prev[3], row['net_in_bytes'], elapsed),
        'net_out_bps': rate(prev[4], row['net_out_bytes'], elapsed),
    }


def db_path():
    return os.environ.get('SYSMETRICS_DB', DEFAULT_DB)


def retention_days():
    raw = os.environ.get('SYSMETRICS_RETENTION_DAYS', str(DEFAULT_RETENTION_DAYS))
    try:
        days = int(raw)
    except ValueError:
        days = DEFAULT_RETENTION_DAYS
    return max(0, days)


def connect(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute(
        '''
        CREATE TABLE IF NOT EXISTS samples (
            id INTEGER PRIMARY KEY,
            ts INTEGER NOT NULL,
            sample_kind TEXT NOT NULL,
            script_version TEXT NOT NULL,
            cpu_user REAL,
            cpu_sys REAL,
            cpu_idle REAL,
            load_avg REAL,
            load_avg_5 REAL,
            load_avg_15 REAL,
            mem_used_pct REAL,
            mem_used_mb REAL,
            compressed_mb REAL,
            swap_mb REAL,
            disk_r_bytes INTEGER,
            disk_w_bytes INTEGER,
            disk_r_bps REAL,
            disk_w_bps REAL,
            net_in_bytes INTEGER,
            net_out_bytes INTEGER,
            net_in_bps REAL,
            net_out_bps REAL,
            gpu_busy REAL,
            package_watts REAL,
            cpu_watts REAL,
            gpu_watts REAL,
            ane_watts REAL,
            mem_pressure INTEGER,
            thermal_pressure TEXT,
            top_procs TEXT
        )
        '''
    )
    conn.execute('CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts)')
    conn.execute(
        '''
        CREATE TABLE IF NOT EXISTS host_cpu (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            ts INTEGER NOT NULL,
            tick0 INTEGER NOT NULL,
            tick1 INTEGER NOT NULL,
            tick2 INTEGER NOT NULL,
            tick3 INTEGER NOT NULL
        )
        '''
    )
    conn.execute(
        '''
        CREATE TABLE IF NOT EXISTS proc_cpu (
            pid INTEGER NOT NULL,
            start_sec INTEGER NOT NULL,
            start_usec INTEGER NOT NULL,
            cpu_ns INTEGER NOT NULL,
            PRIMARY KEY (pid, start_sec, start_usec)
        )
        '''
    )
    have = set()
    for info in conn.execute('PRAGMA table_info(samples)'):
        have.add(info[1])
    for name, decl in (
        ('cpu_watts', 'REAL'),
        ('gpu_watts', 'REAL'),
        ('ane_watts', 'REAL'),
        ('mem_pressure', 'INTEGER'),
        ('top_procs', 'TEXT'),
    ):
        if name not in have:
            conn.execute('ALTER TABLE samples ADD COLUMN %s %s' % (name, decl))
    return conn


def previous_counters(conn):
    row = conn.execute(
        '''
        SELECT ts, disk_r_bytes, disk_w_bytes, net_in_bytes, net_out_bytes
        FROM samples
        ORDER BY ts DESC
        LIMIT 1
        '''
    ).fetchone()
    return row


def load_host_cpu(conn):
    row = conn.execute(
        'SELECT ts, tick0, tick1, tick2, tick3 FROM host_cpu WHERE id = 1'
    ).fetchone()
    if not row:
        return None, None
    return int(row[0]), [int(row[1]), int(row[2]), int(row[3]), int(row[4])]


def save_host_cpu(conn, ts, ticks):
    if not ticks or len(ticks) != 4:
        return
    conn.execute(
        '''
        INSERT INTO host_cpu (id, ts, tick0, tick1, tick2, tick3)
        VALUES (1, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            ts = excluded.ts,
            tick0 = excluded.tick0,
            tick1 = excluded.tick1,
            tick2 = excluded.tick2,
            tick3 = excluded.tick3
        ''',
        (int(ts), int(ticks[0]), int(ticks[1]), int(ticks[2]), int(ticks[3])),
    )


def drop_stale_proc_cpu(conn):
    """Clear v12-era mach-tick maps. Run once per sample, even if the walk fails."""
    prev = conn.execute(
        'SELECT script_version FROM samples ORDER BY ts DESC LIMIT 1'
    ).fetchone()
    if prev is not None and script_version_int(prev[0]) < PROC_CPU_NS_SINCE:
        conn.execute('DELETE FROM proc_cpu')
        return True
    return False


def load_proc_cpu(conn):
    # v12 stored raw mach ticks in cpu_ns. Prefer drop_stale_proc_cpu() first
    # so a failed walk cannot leave a stale map under a new script_version row.
    rows = conn.execute(
        'SELECT pid, start_sec, start_usec, cpu_ns FROM proc_cpu'
    ).fetchall()
    out = {}
    for pid, start_sec, start_usec, cpu_ns in rows:
        out[(int(pid), int(start_sec), int(start_usec))] = {
            'cpu_ns': int(cpu_ns),
        }
    return out


def save_proc_cpu(conn, cur_map):
    conn.execute('DELETE FROM proc_cpu')
    if not cur_map:
        return
    conn.executemany(
        'INSERT INTO proc_cpu (pid, start_sec, start_usec, cpu_ns) VALUES (?, ?, ?, ?)',
        [
            (key[0], key[1], key[2], int(info['cpu_ns']))
            for key, info in cur_map.items()
        ],
    )


def insert_sample(conn, row):
    columns = [
        'ts', 'sample_kind', 'script_version',
        'cpu_user', 'cpu_sys', 'cpu_idle',
        'load_avg', 'load_avg_5', 'load_avg_15',
        'mem_used_pct', 'mem_used_mb', 'compressed_mb', 'swap_mb',
        'disk_r_bytes', 'disk_w_bytes', 'disk_r_bps', 'disk_w_bps',
        'net_in_bytes', 'net_out_bytes', 'net_in_bps', 'net_out_bps',
        'gpu_busy', 'package_watts', 'cpu_watts', 'gpu_watts', 'ane_watts',
        'mem_pressure', 'thermal_pressure', 'top_procs',
    ]
    placeholders = ','.join('?' for _ in columns)
    conn.execute(
        'INSERT INTO samples (%s) VALUES (%s)' % (','.join(columns), placeholders),
        [row.get(col) for col in columns],
    )


def prune(conn, now):
    cutoff = now - (retention_days() * 86400)
    cur = conn.execute('DELETE FROM samples WHERE ts < ?', (cutoff,))
    return cur.rowcount


def acquire_lock(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lock_file = open(path + '.lock', 'a')
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_file.close()
        return None
    return lock_file


def collect():
    now = int(time.time())
    disk_r, disk_w = disk_bytes()
    net_in, net_out = net_bytes()
    ticks = cpu_ticks()
    power = powermetrics_sample()
    load_1, load_5, load_15 = load_avgs()
    mem_pct, mem_mb, compressed_mb = memory_sample()
    gpu_busy, package_watts, cpu_watts, gpu_watts, ane_watts, thermal = power_fields(power)
    pressure = memory_pressure()
    processes = process_walk()
    return {
        'ts': now,
        'sample_kind': SAMPLE_KIND,
        'script_version': SCRIPT_VERSION,
        'cpu_user': None,
        'cpu_sys': None,
        'cpu_idle': None,
        'load_avg': load_1,
        'load_avg_5': load_5,
        'load_avg_15': load_15,
        'mem_used_pct': mem_pct,
        'mem_used_mb': mem_mb,
        'compressed_mb': compressed_mb,
        'swap_mb': swap_used_mb(),
        'disk_r_bytes': disk_r,
        'disk_w_bytes': disk_w,
        'net_in_bytes': net_in,
        'net_out_bytes': net_out,
        'gpu_busy': gpu_busy,
        'package_watts': package_watts,
        'cpu_watts': cpu_watts,
        'gpu_watts': gpu_watts,
        'ane_watts': ane_watts,
        'mem_pressure': pressure,
        'thermal_pressure': thermal,
        'top_procs': None,
        '_ticks': ticks,
        '_processes': processes,
    }


def main():
    if not is_apple_silicon():
        log('skip: not Apple Silicon')
        return 0

    path = db_path()
    lock = acquire_lock(path)
    if lock is None:
        log('skip: another collector is running')
        return 0

    try:
        row = collect()
        conn = connect(path)
        try:
            prev = previous_counters(conn)
            sample_prev_ts = int(prev[0]) if prev else None
            host_ts, host_ticks = load_host_cpu(conn)
            # Disk/net denominators follow sample counters. Host/process CPU
            # follow host_cpu.ts, which may lag after a failed walk hold.
            bytes_elapsed = rate_elapsed(sample_prev_ts, row['ts'])
            cpu_prev_ts = host_ts if host_ts is not None else sample_prev_ts
            cpu_elapsed = rate_elapsed(cpu_prev_ts, row['ts'])

            ticks = row.pop('_ticks', None)
            processes = row.pop('_processes', None)
            # Wipe pre-ns maps even when this walk fails, so the next good
            # interval does not treat mach ticks as nanoseconds.
            drop_stale_proc_cpu(conn)
            # Only publish host CPU when this sample also advances baselines
            # (successful walk). A failed-walk hold must not close the window
            # here and again on the recovery sample.
            if (
                cpu_elapsed is not None
                and host_ticks
                and ticks
                and processes
            ):
                user, system, idle = cpu_percents(host_ticks, ticks)
                row['cpu_user'] = user
                row['cpu_sys'] = system
                row['cpu_idle'] = idle

            ncpu = logical_cpu_count()
            if cpu_elapsed is not None and processes and ncpu:
                prev_procs = load_proc_cpu(conn)
                delta_rows = process_cpu_deltas(
                    prev_procs,
                    processes,
                    cpu_elapsed,
                    row['ts'],
                    ncpu,
                )
                cpu_top, mem_top = top_process_lists(delta_rows)
                row['top_procs'] = encode_top_procs(
                    cpu_elapsed, cpu_top, mem_top
                )
            elif cpu_elapsed is not None and processes and not ncpu:
                log('skip process CPU: logical CPU count unavailable')

            row.update(interval_rates(prev, row, bytes_elapsed))
            insert_sample(conn, row)
            # Host and process baselines must advance together. Saving either
            # alone makes the next sample mix a long delta with a short
            # elapsed (~2× or under-count).
            if processes and ticks:
                save_host_cpu(conn, row['ts'], ticks)
                save_proc_cpu(conn, processes)
            elif ticks and cpu_elapsed is None:
                # Wake/gap drop with a failed walk: refresh host so the next
                # interval skips pre-sleep ticks, and drop the stale process
                # map so it cannot pair with that shorter window.
                save_host_cpu(conn, row['ts'], ticks)
                conn.execute('DELETE FROM proc_cpu')
            # else: measured interval but walk failed — leave both baselines
            # so the next good sample spans the combined gap for CPU only.
            # Disk/net already used bytes_elapsed from the previous sample.
            removed = prune(conn, row['ts'])
            conn.commit()
        finally:
            conn.close()
        log(
            'stored ts=%s cpu_user=%s gpu_busy=%s mem_used_pct=%s watts=%s thermal=%s top_procs=%s pruned=%s'
            % (
                row['ts'],
                '%.1f' % row['cpu_user'] if row['cpu_user'] is not None else 'n/a',
                '%.1f' % row['gpu_busy'] if row['gpu_busy'] is not None else 'n/a',
                '%.1f' % row['mem_used_pct'] if row['mem_used_pct'] is not None else 'n/a',
                '%.2f' % row['package_watts'] if row['package_watts'] is not None else 'n/a',
                row['thermal_pressure'] or 'n/a',
                'yes' if row.get('top_procs') else 'no',
                removed,
            )
        )
        return 0
    except Exception as exc:
        log('error: %s' % exc)
        return 1
    finally:
        lock.close()


if __name__ == '__main__':
    sys.exit(main())

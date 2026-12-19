"""
股票行情监视器（Python 版，与 watch_quotes.ps1 功能一致）

用法:
  python watch_quotes.py [刷新秒数] [--index on|off] [--stealth on|off] [--hy on|off] [--once]

快捷键:
  ↑/↓      移动光标（盘口页：切换上/下一只）
  Enter/→  查看选中股票的盘口详情（五档买卖）
  R        立即刷新
  C        按涨跌幅排序（第一次高到低，第二次恢复原顺序）
  V        按量比排序（第一次高到低，第二次恢复原顺序）
  B / F9   老板键：伪装 npm 构建日志
  S        切换办公模式（灰白隐蔽）/ 家庭模式（中文红绿）
  ←/Esc    返回列表或退出
  Ctrl+C   强制退出
"""

import json
import os
import shutil
import sys
import threading
import time
import traceback

import quotes_core as qc
from quotes_core import (
    BASE_DIR,
    F_CODE, F_MARKET, F_NAME, F_PRICE, F_PCT_CHG, F_CHG,
    F_VOL, F_AMT, F_TURNOVER, F_VOL_RATIO, F_HIGH, F_LOW, F_OPEN, F_PREV_CLOSE,
    F_TOTAL_CAP, F_FLOAT_CAP, F_LATEST_VOL, F_IOPV,
    MA_CACHE_FILE, PEPB_CACHE_FILE, HY_CACHE_FILE,
    search_secids, fetch_quote_rows, fetch_depth_data,
    get_key, truncate_name, is_etf, fmt_num, fmt_open_price,
    display_width, pad_left, pad_right,
    build_index_lines, build_market_total_line,
    get_market_total_amounts, warm_market_total_cache,
    load_json_cache, save_json_cache,
    compute_daily_mas, get_half_year_pct, fetch_pepb_batch, fetch_daily_klines,
    get_depth_cache, save_depth_cache, get_fresh_depth_cache,
    clear_stale_depth_cache, _limit_ratio_for_code, _safe_float,
)

# ── 表格宽度常量（与 ps1 一致） ─────────────────────────────
STEALTH_TABLE_WIDTH = 64
NORMAL_TABLE_WIDTH = 114

# ── ANSI 颜色 ───────────────────────────────────────────────
# 正文不写颜色码，跟随终端默认前景色，深色/浅色主题都正常；
# 分隔线与状态用"暗化"，按钮栏用反色（自动适配主题），涨跌用标准红绿。
RESET = '\x1b[0m'
GRAY = ''
DARK = '\x1b[2m'
WHITE = ''
RED = '\x1b[31m'
GREEN = '\x1b[32m'
BG_EVEN = ''
BG_ODD = ''
_BG_ODD_DARK = '\x1b[48;5;240m'   # 深色终端：纯灰带（#585858，不随主题变色）
_BG_ODD_LIGHT = '\x1b[48;5;254m'  # 浅色终端：浅灰带

# ── 全局状态（对应 ps1 的 $script: 变量） ───────────────────
interval = 15
show_index = False
stealth = True
fetch_hy = False

stock_secids = []
index_secids = []
stock_quote_cache = {}     # secid -> row（展示层缓存，合并缺失字段）
index_quote_cache = {}
quote_success_times = {}   # secid -> 最近成功取数时间戳
last_quote_success = None  # time.struct_time
quote_status = ''
quote_requested_count = 0

chunk_size = 0
chunk_index = 0
chunk_interval = 0.0
next_chunk_time = 0.0

hy_cache = {}              # secid -> {pct, date}
hy_start_interval = 0
next_hy_start_time = 0.0
ma_cache = {}              # secid -> {date, ma5, ...}
pepb_cache = {}            # secid -> {date, pe, pb}

has_console = False
last_frame = None          # [(text, style), ...] 上一帧，用于差异重绘
last_win_size = (0, 0)


# ════════════════════════════════════════════════════════════
# 终端与帧渲染
# ════════════════════════════════════════════════════════════

def _enable_ansi_windows():
    if os.name != 'nt':
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass


def set_title(title):
    try:
        if os.name == 'nt':
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW(str(title))
        else:
            sys.stdout.write(f'\x1b]0;{title}\x07')
            sys.stdout.flush()
    except Exception:
        pass


def _query_terminal_bg():
    """通过 OSC 11 查询终端背景色，返回 (r, g, b)（0-255），失败返回 None。"""
    if os.name == 'nt':
        return None
    import re
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        sys.stdout.write('\x1b]11;?\x1b\\')
        sys.stdout.flush()
        resp = b''
        while len(resp) <= 64:
            r, _, _ = select.select([fd], [], [], 0.15)
            if not r:
                return None
            chunk = os.read(fd, 1)
            if not chunk:
                return None
            resp += chunk
            if chunk == b'\x07' or resp.endswith(b'\x1b\\'):
                break
    except Exception:
        return None
    finally:
        # 排掉迟到的应答残留，避免被按键循环误读成输入
        termios.tcflush(fd, termios.TCIFLUSH)
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    m = re.search(rb'rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)', resp)
    if not m:
        return None
    return tuple(int(g, 16) * 255 // (16 ** len(g) - 1) for g in m.groups())


def _init_row_bg():
    """按终端背景明暗设置隔行带色：深色终端深灰带，浅色终端浅灰带。"""
    global BG_ODD
    if not has_console:
        return
    bg = _query_terminal_bg()
    if bg is None:
        BG_ODD = _BG_ODD_DARK
        return
    r, g, b = bg
    luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    BG_ODD = _BG_ODD_DARK if luminance < 128 else _BG_ODD_LIGHT


def _truncate_to_width(s, max_width):
    return truncate_name(s, max_width)


def render_frame(frame):
    """整帧差异重绘：只重写内容变化的行，减少闪烁（对应 ps1 Write-Frame）。"""
    global last_frame
    if not has_console:
        for text, _style in frame:
            print(text)
        return
    width = shutil.get_terminal_size().columns
    limit = max(10, width - 1)
    padded = []
    for text, style in frame:
        t = _truncate_to_width(text, limit)
        w = display_width(t)
        if w < limit:
            t += ' ' * (limit - w)
        padded.append((t, style))
    out = []
    if last_frame is None or len(last_frame) != len(padded):
        out.append('\x1b[H')
        for i, (t, s) in enumerate(padded):
            out.append(f'\x1b[{i + 1};1H{s}{t}{RESET}')
        out.append('\x1b[J')  # 清掉下方旧帧残留
    else:
        for i, ((t, s), (pt, ps)) in enumerate(zip(padded, last_frame)):
            if t != pt or s != ps:
                out.append(f'\x1b[{i + 1};1H{s}{t}{RESET}')
    last_frame = padded
    sys.stdout.write(''.join(out))
    sys.stdout.flush()


def force_redraw():
    global last_frame
    last_frame = None


def clear_screen():
    if has_console:
        sys.stdout.write('\x1b[2J\x1b[H')
        sys.stdout.flush()
    else:
        os.system('cls' if os.name == 'nt' else 'clear')


def check_window_resize():
    """窗口尺寸变化时强制整帧重绘。"""
    global last_win_size
    if not has_console:
        return False
    size = shutil.get_terminal_size()
    if size != last_win_size:
        last_win_size = size
        force_redraw()
        return True
    return False


# ════════════════════════════════════════════════════════════
# 后台任务（对应 ps1 的 Start-Job / Complete-*）
# ════════════════════════════════════════════════════════════

class Job:
    """单槽后台线程：完成前重复 start 返回 False。"""

    def __init__(self):
        self.thread = None
        self.result = None

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self, fn):
        if self.running():
            return False
        self.result = None

        def run():
            try:
                self.result = fn()
            except Exception:
                self.result = None

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        return True

    def poll(self):
        """返回 (finished, result)；结束后只返回一次。"""
        if self.thread is None or self.thread.is_alive():
            return False, None
        self.thread = None
        return True, self.result


quote_job = Job()
depth_job = Job()
market_job = Job()
hy_job = Job()
pepb_job = Job()
ma_job = Job()

depth_job_secid = None
depth_pending = None


# ── 行情刷新 ────────────────────────────────────────────────

def start_quote_update(secids, timeout=5):
    global quote_requested_count, quote_status
    if not secids or quote_job.running():
        return False
    quote_requested_count = len(secids)

    def work():
        try:
            rows = fetch_quote_rows(secids, stealth=stealth, timeout=timeout)
            return {'rows': rows, 'error': None}
        except Exception as e:
            return {'rows': None, 'error': str(e)}

    if quote_job.start(work):
        quote_status = 'refreshing'
        return True
    return False


def _is_missing(v):
    return v is None or v == '' or v == '-'


def merge_row(old_row, new_row):
    """合并新旧行情行：新值缺失（None/''/'-'）时保留旧值。"""
    if old_row is None:
        return dict(new_row)
    merged = dict(old_row)
    for k, v in new_row.items():
        if not _is_missing(v):
            merged[k] = v
    return merged


def row_secid(row):
    return f"{row.get(F_MARKET)}.{row.get(F_CODE)}"


def update_caches(rows):
    index_set = set(index_secids)
    now = time.time()
    for r in rows:
        secid = row_secid(r)
        quote_success_times[secid] = now
        if secid in index_set:
            index_quote_cache[secid] = merge_row(index_quote_cache.get(secid), r)
        else:
            stock_quote_cache[secid] = merge_row(stock_quote_cache.get(secid), r)


def complete_quote_update():
    global last_quote_success, quote_status
    done, result = quote_job.poll()
    if not done:
        return False
    if result and result.get('rows'):
        rows = result['rows']
        update_caches(rows)
        last_quote_success = time.localtime()
        start_market_total_update()  # 内部按天/重试自控，代价极低
        if len(rows) < quote_requested_count:
            quote_status = 'partial data; missing symbols kept cached'
        elif qc.last_quote_source == 'sina':
            quote_status = 'eastmoney down; using sina feed'
        else:
            quote_status = ''
        return True
    quote_status = 'refresh failed; showing cached data'
    return True


def get_cached_rows(cache, secids):
    """按 watchlist 业务顺序返回，避免 dict 打乱顺序。"""
    return [cache[s] for s in secids if s in cache]


def is_quote_stale(row):
    """行情超过 max(90, interval*3) 秒未成功更新视为陈旧，行首显示 !。"""
    success = quote_success_times.get(row_secid(row))
    if success is None:
        return True
    limit = max(90, interval * 3)
    return (time.time() - success) > limit


# ── 盘口后台更新 ────────────────────────────────────────────

DEPTH_FETCH_MIN_INTERVAL = 10    # 盘口取数节流（秒），与自动刷新节奏一致
_DEPTH_CACHE_SAVE_INTERVAL = 30  # 盘口缓存落盘去抖（秒）
_depth_fetch_started = {}        # secid -> 上次发起取数的时间
_depth_cache_last_save = 0.0


def start_depth_update(secid, name, force=False):
    """启动盘口后台获取；任务忙且目标不同股票时记为 pending。

    非 force 时按 DEPTH_FETCH_MIN_INTERVAL 节流：帧渲染频繁触发本函数，
    不节流会形成背靠背连续取数（新浪/东财都容易被限流）。
    切股靠 3 分钟盘口缓存即时显示，R 键用 force 立即刷新。
    """
    global depth_pending, depth_job_secid
    if not secid:
        return False
    if depth_job.running():
        if depth_job_secid != secid:
            depth_pending = (secid, name)
        return False
    now = time.time()
    if not force and now - _depth_fetch_started.get(secid, 0.0) < DEPTH_FETCH_MIN_INTERVAL:
        return False
    _depth_fetch_started[secid] = now
    depth_pending = None
    depth_job_secid = secid
    return depth_job.start(lambda: fetch_depth_data(secid, name=name))


def complete_depth_update():
    global depth_job_secid, depth_pending, _depth_cache_last_save
    done, result = depth_job.poll()
    if not done:
        return False
    updated = False
    secid = depth_job_secid
    depth_job_secid = None
    if result is not None and secid:
        get_depth_cache()[secid] = result
        if time.time() - _depth_cache_last_save > _DEPTH_CACHE_SAVE_INTERVAL:
            save_depth_cache()
            _depth_cache_last_save = time.time()
        updated = True
    if depth_pending is not None:
        pending = depth_pending
        depth_pending = None
        start_depth_update(*pending)
        updated = True
    return updated


def restart_depth_update(secid, name):
    """R 键强制刷新：丢弃当前任务结果并重新启动（对应 ps1 Stop-Job 后重启）。"""
    global depth_job_secid, depth_pending
    if depth_job.running():
        depth_job.thread = None  # 旧线程结果将被丢弃
    depth_job_secid = None
    depth_pending = None
    start_depth_update(secid, name, force=True)


# ── 三市成交额 ──────────────────────────────────────────────

def start_market_total_update():
    market_job.start(warm_market_total_cache)


def complete_market_total_update():
    done, _ = market_job.poll()
    return done


# ── 半年涨跌 ────────────────────────────────────────────────

def _today_str():
    return time.strftime('%Y-%m-%d')


def start_half_year_update(rows):
    """并发抓取半年涨跌（最多 8 并发，对应 ps1 runspace pool）。

    每只股票拉一次日 K 同时计算半年涨跌与日均线，避免重复请求。
    """
    if not fetch_hy or hy_job.running():
        return
    today = _today_str()
    to_update = []
    for r in rows:
        secid = row_secid(r)
        cached = hy_cache.get(secid)
        if cached is None or cached.get('date') != today:
            to_update.append(secid)
    if not to_update:
        return

    def work():
        results = {}
        mas = {}
        lock = threading.Lock()
        sem = threading.Semaphore(8)

        def one(s):
            try:
                with sem:
                    klines = fetch_daily_klines(s, 300)
                pct = get_half_year_pct(s, klines=klines)
                entry = compute_daily_mas(s, klines=klines)
                with lock:
                    if pct is not None:
                        results[s] = pct
                    if entry is not None:
                        mas[s] = entry
            except Exception:
                pass

        threads = [threading.Thread(target=one, args=(s,)) for s in to_update]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return {'pct': results, 'ma': mas}

    hy_job.start(work)


def complete_half_year_update():
    done, result = hy_job.poll()
    if not done or not result:
        return False
    today = _today_str()
    for secid, pct in result.get('pct', {}).items():
        hy_cache[secid] = {'pct': pct, 'date': today}
    save_json_cache(HY_CACHE_FILE, hy_cache, 'hy')
    ma_entries = result.get('ma', {})
    if ma_entries:
        ma_cache.update(ma_entries)
        save_json_cache(MA_CACHE_FILE, ma_cache, 'ma')
    return True


def apply_half_year_pct(rows):
    for r in rows:
        cached = hy_cache.get(row_secid(r))
        r['_hy_pct'] = cached.get('pct') if cached else None


def update_half_year_cache_sync(rows):
    """--once 模式同步更新半年涨跌缓存（对应 ps1 Update-HalfYearCache）。"""
    today = _today_str()
    changed_hy = False
    changed_ma = False
    for r in rows:
        secid = row_secid(r)
        cached = hy_cache.get(secid)
        if cached is not None and cached.get('date') == today:
            continue
        klines = fetch_daily_klines(secid, 300)
        pct = get_half_year_pct(secid, klines=klines)
        if pct is not None:
            hy_cache[secid] = {'pct': pct, 'date': today}
            changed_hy = True
        entry = compute_daily_mas(secid, klines=klines)
        if entry is not None:
            ma_cache[secid] = entry
            changed_ma = True
    if changed_hy:
        save_json_cache(HY_CACHE_FILE, hy_cache, 'hy')
    if changed_ma:
        save_json_cache(MA_CACHE_FILE, ma_cache, 'ma')


# ── 日均线 ──────────────────────────────────────────────────

def start_ma_update(secids):
    if ma_job.running():
        return
    today = _today_str()
    to_update = []
    for secid in secids:
        cached = ma_cache.get(secid)
        if cached is None or cached.get('date') != today or cached.get('ma5') is None:
            to_update.append(secid)
    if not to_update:
        return

    def work():
        result = {}
        for secid in to_update:
            entry = compute_daily_mas(secid)
            if entry is not None:
                result[secid] = entry
        return result

    ma_job.start(work)


def complete_ma_update():
    done, result = ma_job.poll()
    if not done or not result:
        return False
    ma_cache.update(result)
    save_json_cache(MA_CACHE_FILE, ma_cache, 'ma')
    return True


def get_daily_mas(secid):
    """只读当天缓存；缺失时触发后台补齐并返回 None（对应 ps1 Get-DailyMAs）。"""
    today = _today_str()
    cached = ma_cache.get(secid)
    if cached is not None and cached.get('date') == today:
        if cached.get('ma5') is None:
            start_ma_update([secid])
        if any(cached.get(f'ma{p}') is not None for p in (5, 10, 20, 30, 120, 250)):
            return cached
        return None
    start_ma_update([secid])
    return None


# ── PE / PB ─────────────────────────────────────────────────

def start_pepb_update(secids):
    if pepb_job.running() or not secids:
        return
    today = _today_str()
    to_update = [s for s in secids
                 if pepb_cache.get(s) is None or pepb_cache[s].get('date') != today]
    if not to_update:
        return

    def work():
        # 批量接口一次带回全部，替代逐股请求 + 错时等待
        return fetch_pepb_batch(to_update)

    pepb_job.start(work)


def complete_pepb_update():
    done, result = pepb_job.poll()
    if not done or not result:
        return False
    today = _today_str()
    for secid, v in result.items():
        pepb_cache[secid] = {'date': today, 'pe': v.get('pe'), 'pb': v.get('pb')}
    save_json_cache(PEPB_CACHE_FILE, pepb_cache, 'pepb')
    return True


def get_pepb(secid):
    """只读当天缓存；缺失时触发后台补齐并返回 None（对应 ps1 Get-Pepb）。"""
    today = _today_str()
    cached = pepb_cache.get(secid)
    if cached is not None and cached.get('date') == today:
        return {'pe': cached.get('pe'), 'pb': cached.get('pb')}
    start_pepb_update([secid])
    return None


# ════════════════════════════════════════════════════════════
# 格式化
# ════════════════════════════════════════════════════════════

def _fmt_depth(v, digits):
    if v is None or v == '' or v == '-':
        return ''
    return fmt_num(v, digits)


def _fmt_yi(v):
    try:
        return f"{float(v) / 1e8:.2f}"
    except (TypeError, ValueError):
        return '-'


def _fmt_cap(v):
    try:
        f = float(v)
        if f >= 1e12:
            return f"{f / 1e12:.3f}", '万亿'
        return f"{f / 1e8:.2f}", '亿'
    except (TypeError, ValueError):
        return '-', '亿'


def _fmt_latest_vol(v):
    try:
        return f"{abs(int(float(v))):,}"
    except (TypeError, ValueError):
        return '-'


def _fmt_avg_price(row, amt, vol, digits):
    """分时均价 = 成交额 / 成交量(股)。"""
    try:
        if _is_missing(amt):
            amt = row.get(F_AMT)
        if _is_missing(vol):
            vol = row.get(F_VOL)
        amt = float(amt)
        vol = float(vol)
        if vol <= 0:
            return '-'
        return fmt_num(amt / (vol * 100), digits)
    except (TypeError, ValueError):
        return '-'


def _fmt_price_with_pct(price, pct, total_width=16, min_gap=3):
    price = str(price)
    pct = str(pct)
    available = total_width - display_width(price) - display_width(pct)
    gap = min_gap if available >= min_gap else max(1, available)
    return price + ' ' * gap + pct


def _pct_vs_prev(value, prev_close):
    """相对昨收的带符号涨跌幅百分比字符串。"""
    v = _safe_float(value)
    if v is None or not prev_close:
        return '-'
    pct = round((v - prev_close) / prev_close * 100, 2)
    sign = '+' if pct > 0 else ''
    return f"{sign}{pct}%"


def _fmt_etf_premium(price, iopv):
    """ETF 溢价率 = (最新价 / IOPV - 1) × 100%（对应 ps1 Format-EtfPremiumRate）。"""
    if price in (None, '-') or iopv in (None, '-'):
        return '-'
    try:
        p = float(price)
        nav = float(iopv)
        if p <= 0 or nav <= 0:
            return '-'
        premium = round((p / nav - 1) * 100, 2)
        if premium == 0:
            premium = 0.0
        sign = '+' if premium > 0 else ''
        return f"{sign}{fmt_num(premium)}%"
    except (TypeError, ValueError):
        return '-'


def format_ma_lines(mas, digits, max_width=57):
    """日均线两行（标签 + 数值），对应 ps1 Format-MaLines。"""
    labels = ['均', '5日', '10日', '20日', '30日', '120日', '250日']
    vals = [fmt_num((mas or {}).get(f'ma{p}'), digits) for p in (5, 10, 20, 30, 120, 250)]
    col_widths = [2]
    for i in range(1, len(labels)):
        col_widths.append(max(display_width(labels[i]), display_width(vals[i - 1])))
    content_width = sum(col_widths)
    sep = 4
    while sep > 1 and content_width + (len(labels) - 1) * sep > max_width:
        sep -= 1
    sep_str = ' ' * sep
    header = sep_str.join(pad_right(labels[i], col_widths[i]) for i in range(len(labels)))
    values = sep_str.join(
        [pad_right('线', col_widths[0])] +
        [pad_left(vals[i - 1], col_widths[i]) for i in range(1, len(labels))]
    )
    return [header, values]


def _build_depth_skeleton(row):
    """用列表行情字段构造盘口骨架，五档留空等待后台数据。"""
    pairs = [(None, None)] * 5
    return {
        'name': row.get(F_NAME, ''),
        'code': row.get(F_CODE, ''),
        'price': row.get(F_PRICE),
        'prev_close': row.get(F_PREV_CLOSE),
        'open': row.get(F_OPEN),
        'high': row.get(F_HIGH),
        'low': row.get(F_LOW),
        'volume': None,
        'amount': None,
        'turnover': None,
        'change': row.get(F_CHG),
        'pct_chg': row.get(F_PCT_CHG),
        'iopv': row.get(F_IOPV),
        'asks': list(pairs),
        'bids': list(pairs),
    }


def _calc_seal_amount(d):
    """若最新价触及涨停/跌停，返回 ('封板', 金额元)（对应 ps1 Get-SealAmount）。"""
    price = _safe_float(d.get('price'))
    if price is None:
        return None, None
    name = str(d.get('name') or '')
    code = str(d.get('code') or '')
    if 'ETF' in name.upper():
        return None, None
    prev_close = _safe_float(d.get('prev_close'))
    if not prev_close:
        return None, None
    ratio = _limit_ratio_for_code(code, name)
    digits = 2
    eps = 10 ** (-digits - 1)
    limit_up = round(prev_close * (1 + ratio), digits)
    limit_down = round(prev_close * (1 - ratio), digits)
    bids = d.get('bids') or []
    asks = d.get('asks') or []
    if abs(price - limit_up) < eps:
        if bids and bids[0][0] is not None and bids[0][1] is not None:
            return '封板', bids[0][0] * bids[0][1] * 100
    if abs(price - limit_down) < eps:
        if asks and asks[0][0] is not None and asks[0][1] is not None:
            return '封板', asks[0][0] * asks[0][1] * 100
    return None, None


def button_bar_text(stealth_mode, depth_mode):
    if depth_mode:
        labels = (['R refresh', '↑↓ switch', '← back'] if stealth_mode
                  else ['R 刷新', '↑↓ 切换', '← 返回'])
    else:
        labels = (['R refresh', 'C sort%', 'V sortVR', 'B hide', 'S mode', '←/Esc exit']
                  if stealth_mode
                  else ['R 刷新', 'C 涨跌幅排序', 'V 量比排序', 'B 伪装', 'S 切换', '←/Esc 退出'])
    return ' '.join(f'[{l}]' for l in labels)


# ════════════════════════════════════════════════════════════
# 帧构造
# ════════════════════════════════════════════════════════════

def _fmt_stock_row_stealth(r, has_cursor):
    cursor = '>' if has_cursor else ('!' if is_quote_stale(r) else ' ')
    digits = 3 if is_etf(r) else 2
    price = fmt_num(r.get(F_PRICE), digits)
    change = fmt_num(r.get(F_CHG), digits)
    pct = fmt_num(r.get(F_PCT_CHG))
    turnover = fmt_num(r.get(F_TURNOVER))
    turnover_str = '-' if turnover == '-' else turnover + '%'
    vr = fmt_num(r.get(F_VOL_RATIO))
    return (cursor + pad_left(str(r.get(F_CODE, '')), 7) + ' '
            + pad_right(truncate_name(r.get(F_NAME, '')), 8) + ' '
            + pad_left(pct + '%', 9) + ' ' + pad_left(change, 9) + ' '
            + pad_left(price, 8) + ' ' + pad_left(vr, 8) + ' '
            + pad_left(turnover_str, 8))


def _fmt_stock_row_normal(r, has_cursor):
    cursor = '>' if has_cursor else ('!' if is_quote_stale(r) else ' ')
    digits = 3 if is_etf(r) else 2
    code = str(r.get(F_CODE, ''))
    name = truncate_name(r.get(F_NAME, ''))
    price = fmt_num(r.get(F_PRICE), digits)
    prev_close = fmt_num(r.get(F_PREV_CLOSE), digits)
    open_price, open_arrow = fmt_open_price(r.get(F_OPEN), r.get(F_PREV_CLOSE), digits)
    high = fmt_num(r.get(F_HIGH), digits)
    low = fmt_num(r.get(F_LOW), digits)
    change = fmt_num(r.get(F_CHG), digits)
    pct = fmt_num(r.get(F_PCT_CHG))
    turnover = fmt_num(r.get(F_TURNOVER))
    vr = fmt_num(r.get(F_VOL_RATIO))
    amount = fmt_num(r.get(F_AMT), 2, 100000000)
    hy_pct = fmt_num(r.get('_hy_pct'))
    return (cursor + pad_left(code, 7) + ' ' + pad_right(name, 8) + ' '
            + pad_left(pct + '%', 8)
            + ' ' + pad_left(change, 8) + ' ' + pad_left(price, 7) + ' '
            + pad_left(prev_close, 7) + ' ' + pad_left(open_price, 7) + open_arrow
            + ' ' + pad_left(high, 7) + ' ' + pad_left(low, 7) + ' '
            + pad_left(vr, 7) + ' ' + pad_left(turnover, 8) + ' '
            + pad_left(amount, 9) + ' ' + pad_left(hy_pct + '%', 10))


def build_list_frame(display_rows, index_rows, cursor_index):
    """构造列表页帧（对应 ps1 Print-Quotes / Print-StockRows / Print-IndexRows）。"""
    frame = []
    now = time.strftime('%H:%M:%S', last_quote_success) if last_quote_success else '--:--:--'
    if stealth:
        frame.append((f'System Monitor  |  Data: {now} (Refresh: {interval}s)', GRAY))
        header = (' ' + pad_left('Code', 7) + ' ' + pad_right('Name', 8) + ' '
                  + pad_left('Chg%', 9) + ' ' + pad_left('Chg', 9) + ' '
                  + pad_left('Last', 8) + ' ' + pad_left('VolR', 8) + ' '
                  + pad_left('Turn%', 8))
        frame.append((header, GRAY))
        frame.append(('-' * STEALTH_TABLE_WIDTH, DARK))
        for j, r in enumerate(display_rows):
            frame.append((_fmt_stock_row_stealth(r, j == cursor_index), GRAY))
        # 办公模式固定显示上证指数、深证成指
        rows_to_show = [r for r in index_rows
                        if r.get(F_NAME) in ('上证指数', '深证成指')]
        if rows_to_show:
            frame.append(('-' * STEALTH_TABLE_WIDTH, DARK))
            for r in rows_to_show:
                name = truncate_name(r.get(F_NAME, ''))
                price = fmt_num(r.get(F_PRICE))
                change = fmt_num(r.get(F_CHG))
                pct = fmt_num(r.get(F_PCT_CHG))
                line = (pad_right(name, 8) + ' ' + pad_left(price, 10) + ' '
                        + pad_left(f'{change} / {pct}%', 20))
                frame.append((line, GRAY))
            info = get_market_total_amounts(index_rows)
            line = build_market_total_line(info, stealth=True,
                                           table_width=STEALTH_TABLE_WIDTH)
            if line:
                frame.append((line, GRAY))
        frame.append(('', GRAY))
        frame.append((button_bar_text(True, False), GRAY))
        if quote_status:
            frame.append((quote_status, DARK))
    else:
        frame.append((f'自选股行情 ({len(display_rows)} 只)    行情时间: {now} ({interval} 秒自动刷新)', WHITE))
        header = (' ' + pad_left('代码', 7) + ' ' + pad_right('名称', 8) + ' '
                  + pad_left('涨跌幅', 8) + ' ' + pad_left('涨跌额', 8) + ' '
                  + pad_left('最新', 7) + ' ' + pad_left('昨收', 7) + ' '
                  + pad_left('今开', 8) + ' ' + pad_left('最高', 7) + ' '
                  + pad_left('最低', 7) + ' ' + pad_left('量比', 7) + ' '
                  + pad_left('换手%', 8) + ' ' + pad_left('成交额', 9) + ' '
                  + pad_left('半年涨跌', 10))
        width = shutil.get_terminal_size().columns if has_console else NORMAL_TABLE_WIDTH + 1
        frame.append((_truncate_to_width(header, width - 1), WHITE))
        frame.append(('-' * min(NORMAL_TABLE_WIDTH, width - 1), DARK))
        for j, r in enumerate(display_rows):
            style = WHITE + (BG_EVEN if j % 2 == 0 else BG_ODD)
            frame.append((_fmt_stock_row_normal(r, j == cursor_index), style))
        if show_index and index_rows:
            for line in build_index_lines(index_rows, NORMAL_TABLE_WIDTH):
                frame.append((line, WHITE))
            info = get_market_total_amounts(index_rows)
            line = build_market_total_line(info, table_width=NORMAL_TABLE_WIDTH)
            if line:
                frame.append((line, WHITE))
        if quote_status:
            frame.append((quote_status, DARK))
        frame.append(('', WHITE))
        frame.append((button_bar_text(False, False), DARK))
    return frame


def build_depth_frame(row):
    """构造盘口详情帧（对应 ps1 Show-DepthView）。"""
    secid = row_secid(row)
    d = get_fresh_depth_cache(secid)
    if d is None:
        d = _build_depth_skeleton(row)
    start_depth_update(secid, row.get(F_NAME, ''))

    name = str(d.get('name') or row.get(F_NAME, ''))
    code = str(d.get('code') or row.get(F_CODE, ''))
    etf = 'ETF' in name.upper()
    digits = 3 if etf else 2
    price_val = _safe_float(d.get('price'))
    has_quote = price_val is not None and price_val != 0
    normal = GRAY if stealth else WHITE
    red = GRAY if stealth else RED
    green = GRAY if stealth else GREEN
    main_sep = '-' * 57
    frame = []

    if has_quote:
        price = fmt_num(d.get('price'), digits)
        change = fmt_num(d.get('change'), digits)
        pct = fmt_num(d.get('pct_chg'))
        c = _safe_float(d.get('change')) or 0
        if c > 0:
            arrow, hstyle = '▲', red
        elif c < 0:
            arrow, hstyle = '▼', green
        else:
            arrow, hstyle = '─', normal
        header = (pad_right(code, 6) + ' ' + pad_right(truncate_name(name), 8) + ' '
                  + pad_left(price + ' ' + arrow, 10) + ' ' + pad_left(change, 9) + ' '
                  + pad_left(pct + '%', 7) + ' '
                  + pad_left(_fmt_latest_vol(row.get(F_LATEST_VOL)), 11))
    else:
        hstyle = GRAY if stealth else DARK
        header = (pad_right(code, 6) + ' ' + pad_right(truncate_name(name), 8)
                  + '          未开盘')
    frame.append((header, hstyle))

    if has_quote:
        frame.append((main_sep, DARK))
        prev_close = _safe_float(d.get('prev_close'))
        limit_up = limit_down = None
        if not etf and prev_close:
            ratio = _limit_ratio_for_code(code, name)
            limit_up = round(prev_close * (1 + ratio), 2)
            limit_down = round(prev_close * (1 - ratio), 2)
        labels = ['均价', '昨收', '今开', '最高', '最低', '涨停', '跌停', '换手', '成交', '量比']
        values = [
            _fmt_avg_price(row, d.get('amount'), d.get('volume'), digits),
            fmt_num(d.get('prev_close'), digits),
            fmt_num(d.get('open'), digits),
            _fmt_price_with_pct(fmt_num(d.get('high'), digits),
                                _pct_vs_prev(d.get('high'), prev_close)),
            _fmt_price_with_pct(fmt_num(d.get('low'), digits),
                                _pct_vs_prev(d.get('low'), prev_close)),
            fmt_num(limit_up, digits),
            fmt_num(limit_down, digits),
            fmt_num(row.get(F_TURNOVER)) + '%',
            _fmt_yi(row.get(F_AMT)) + '亿',
            fmt_num(row.get(F_VOL_RATIO)),
        ]
        if etf:
            labels.append('溢价率')
            iopv = d.get('iopv') if d.get('iopv') is not None else row.get(F_IOPV)
            values.append(_fmt_etf_premium(d.get('price'), iopv))

        asks = d.get('asks') or []
        bids = d.get('bids') or []
        right_lines = []
        has_depth = False
        for i in range(4, -1, -1):
            p, v = asks[i] if i < len(asks) else (None, None)
            ps, vs = _fmt_depth(p, digits), _fmt_depth(v, 0)
            if ps and vs:
                has_depth = True
            right_lines.append(pad_right(f'卖{i + 1}', 4) + ' '
                               + pad_left(ps, 10) + ' ' + pad_left(vs, 12))
        right_lines.append('-' * 28)
        for i in range(5):
            p, v = bids[i] if i < len(bids) else (None, None)
            ps, vs = _fmt_depth(p, digits), _fmt_depth(v, 0)
            if ps and vs:
                has_depth = True
            right_lines.append(pad_right(f'买{i + 1}', 4) + ' '
                               + pad_left(ps, 10) + ' ' + pad_left(vs, 12))

        seal_label = seal_amount = None
        if has_depth:
            seal_label, seal_amount = _calc_seal_amount(d)
        for i in range(len(right_lines)):
            if i < len(labels):
                left = pad_right(labels[i], 6) + ' ' + pad_right(values[i], 16)
            elif seal_label and seal_amount is not None and i == len(labels):
                left = (pad_right(seal_label, 6) + ' '
                        + pad_right(_fmt_yi(seal_amount) + '亿', 16))
            else:
                left = ' ' * 23
            frame.append((left + '    ' + right_lines[i], normal))
        frame.append((main_sep, DARK))
        mas = get_daily_mas(secid)
        for line in format_ma_lines(mas, digits, len(main_sep)):
            frame.append((line, normal))
        frame.append((main_sep, DARK))
        pepb = get_pepb(secid)
        total_cap, total_unit = _fmt_cap(row.get(F_TOTAL_CAP))
        float_cap, float_unit = _fmt_cap(row.get(F_FLOAT_CAP))
        if pepb is not None:
            pe_display = '-' if (pepb.get('pe') or 0) < 0 else fmt_num(pepb.get('pe'))
            frame.append((pad_right('市值', 6) + ' ' + pad_left(total_cap + total_unit, 14)
                          + '        ' + pad_right('PE', 6) + ' ' + pad_left(pe_display, 14), normal))
            frame.append((pad_right('流通', 6) + ' ' + pad_left(float_cap + float_unit, 14)
                          + '        ' + pad_right('PB', 6) + ' ' + pad_left(fmt_num(pepb.get('pb')), 14), normal))
        else:
            frame.append((pad_right('市值', 6) + ' ' + pad_left(total_cap + total_unit, 14)
                          + '        ' + pad_right('流通', 6) + ' ' + pad_left(float_cap + float_unit, 14), normal))
        frame.append(('', normal))
    else:
        frame.append(('  暂无行情', DARK))

    depth_time = d.get('fetched_at') or '等待后台刷新'
    frame.append((f'盘口数据时间: {depth_time}', DARK))
    frame.append(('', normal))
    frame.append(('', normal))
    frame.append((button_bar_text(stealth, True), GRAY if stealth else DARK))
    return frame


def build_boss_frame():
    """老板键伪装画面：npm 构建日志（对应 ps1 Show-FakeScreen）。"""
    t = time.strftime('%H:%M:%S')
    lines = [
        '> npm run build',
        '',
        '> project@1.0.0 build D:\\project',
        '',
        '> tsc && vite build',
        '',
        'vite v5.0.0 building for production...',
        '[12:34:56] 128 modules transformed.',
        'dist/index.html                   0.45 kB',
        'dist/assets/index-a1b2c3d4.js   142.31 kB',
        '[12:34:56] built in 3.42s',
        '',
    ]
    frame = [(line, GRAY) for line in lines]
    frame.append((f'[{t}] Watching for changes...', DARK))
    return frame


# ════════════════════════════════════════════════════════════
# 排序
# ════════════════════════════════════════════════════════════

def get_sorted_rows(rows, sort_state):
    """对应 ps1 Get-SortedRows：缺失值固定排最后。"""
    if sort_state['c'] != 0:
        field, desc = F_PCT_CHG, sort_state['c'] == 1
    elif sort_state['v'] != 0:
        field, desc = F_VOL_RATIO, sort_state['v'] == 1
    else:
        return rows

    def key(r):
        try:
            v = float(r.get(field))
        except (TypeError, ValueError):
            return (1, 0.0)
        return (0, -v if desc else v)

    return sorted(rows, key=key)


# ════════════════════════════════════════════════════════════
# 数据组织
# ════════════════════════════════════════════════════════════

def _load_watchlist():
    with open(os.path.join(BASE_DIR, 'watchlist.json'), 'r', encoding='utf-8') as f:
        wl = json.load(f)
    return wl.get('stocks', []), wl.get('indices', [])


def get_quotes_once():
    """一次性取数（--once 与初始化共用，对应 ps1 Get-Quotes）。"""
    stocks, indices = _load_watchlist()
    stock_sids = search_secids(stocks)
    index_sids = search_secids(indices)
    if not stock_sids and not index_sids:
        return None, None, None, '没有可查询的股票或指数'
    all_secids = list(stock_sids) + list(index_sids)
    try:
        all_rows = fetch_quote_rows(all_secids, stealth=stealth)
    except Exception as e:
        return [], [], None, f'行情获取失败: {e}'
    index_set = set(index_sids)
    stock_rows = [r for r in all_rows if row_secid(r) not in index_set]
    index_rows = [r for r in all_rows if row_secid(r) in index_set]
    return stock_rows, index_rows, (stock_sids, index_sids), None


def initialize_quotes():
    """首次全量拉取并计算分块参数（对应 ps1 Initialize-Quotes）。"""
    global stock_secids, index_secids, last_quote_success, quote_status
    global chunk_size, chunk_index, chunk_interval, next_chunk_time
    global hy_start_interval, next_hy_start_time

    stocks, indices = _load_watchlist()
    stock_secids = search_secids(stocks)
    index_secids = search_secids(indices)
    if not stock_secids and not index_secids:
        return '没有可查询的股票或指数'
    all_secids = list(stock_secids) + list(index_secids)
    try:
        all_rows = fetch_quote_rows(all_secids, stealth=stealth)
    except Exception as e:
        return f'行情获取失败: {e}'
    update_caches(all_rows)
    last_quote_success = time.localtime()
    quote_status = ''
    # 清理已不在 watchlist 中的旧缓存条目
    valid = set(stock_secids) | set(index_secids)
    for cache in (stock_quote_cache, index_quote_cache):
        for k in [k for k in cache if k not in valid]:
            cache.pop(k, None)
    # 分块参数：自选不超过 CHUNK_THRESHOLD 时整批一次拉取（ulist 支持批量），
    # 请求数最少且数据同 tick；超过阈值才按约 3 秒一块拆分
    CHUNK_THRESHOLD = 60
    desired_chunk_interval = 3
    stock_count = len(stock_secids)
    if stock_count <= 0:
        chunk_size = 0
        chunk_index = 0
        chunk_interval = interval
    else:
        if stock_count <= CHUNK_THRESHOLD:
            chunk_size = stock_count
        else:
            chunk_count = max(1, min(int(interval / desired_chunk_interval), stock_count))
            chunk_size = max(1, -(-stock_count // chunk_count))
        chunk_index = 0
        total_chunks = -(-stock_count // chunk_size)
        chunk_interval = max(0.5, interval / total_chunks)
    next_chunk_time = time.time() + chunk_interval
    # 半年涨跌刷新计划：间隔为自动刷新间隔的 4 倍
    hy_start_interval = interval * 4
    today = _today_str()
    needs_hy = any(hy_cache.get(s) is None or hy_cache[s].get('date') != today
                   for s in stock_secids)
    next_hy_start_time = time.time() if needs_hy else time.time() + hy_start_interval
    # 启动后台错时抓取 PE/PB（只补当天缺失的缓存）
    start_pepb_update(stock_secids)
    return None


def update_next_chunk():
    """分块增量刷新（对应 ps1 Update-NextChunk）。"""
    global chunk_index, next_chunk_time
    if quote_job.running():
        return
    stock_count = len(stock_secids)
    if stock_count == 0:
        if start_quote_update(index_secids, timeout=5):
            next_chunk_time = time.time() + interval
        return
    total_chunks = -(-stock_count // chunk_size)
    start = chunk_index * chunk_size
    end = min(start + chunk_size, stock_count)
    chunk_secids = stock_secids[start:end]
    all_secids = list(chunk_secids)
    if chunk_index == 0 and index_secids:
        all_secids += index_secids
    if start_quote_update(all_secids, timeout=5):
        chunk_index = (chunk_index + 1) % total_chunks
        next_chunk_time = time.time() + chunk_interval


# ════════════════════════════════════════════════════════════
# --once 模式
# ════════════════════════════════════════════════════════════

def run_once():
    global last_quote_success
    stock_rows, index_rows, _secids, err = get_quotes_once()
    if err:
        print(err)
        sys.exit(1)
    last_quote_success = time.localtime()
    now = time.time()
    for row in (stock_rows or []) + (index_rows or []):
        quote_success_times[row_secid(row)] = now
    if index_rows:
        warm_market_total_cache()
    apply_half_year_pct(stock_rows)
    frame = build_list_frame(stock_rows, index_rows, 0)
    use_color = has_console
    for text, style in frame:
        print((style + text + RESET) if use_color else text)
    if fetch_hy:
        update_half_year_cache_sync(stock_rows)


# ════════════════════════════════════════════════════════════
# 主流程
# ════════════════════════════════════════════════════════════

def print_help():
    print('用法: python watch_quotes.py [刷新秒数] [--index on|off] [--stealth on|off] [--hy on|off] [--once]')
    print()
    print('参数:')
    print('  刷新秒数           自动刷新间隔，默认 15 秒')
    print('  --index on|off     是否显示指数方块，默认 off（办公模式固定显示上证/深证）')
    print('  --stealth on|off   隐蔽模式（单色文字跟随终端配色、伪装窗口标题），默认 on')
    print('  --hy on|off        启动时获取并缓存半年涨跌，默认 off')
    print('  --once             只取一次数据后退出')
    print('  -h, --help         显示此帮助信息')
    print()
    print('列表页快捷键:')
    print('  R          立即刷新')
    print('  C          按涨跌幅排序（高到低，再按恢复）')
    print('  V          按量比排序（高到低，再按恢复）')
    print('  S          切换办公/家庭模式')
    print('  B / F9     老板键（伪装 npm 构建日志）')
    print('  ↑/↓        移动光标')
    print('  →/Enter    进入盘口详情（五档买卖）')
    print('  ←/Esc      退出')
    print()
    print('盘口页快捷键:')
    print('  R          刷新盘口')
    print('  ↑/↓        上一只 / 下一只自选股')
    print('  ←/Esc      返回列表')


def main():
    global interval, show_index, stealth, fetch_hy, has_console

    if '--help' in sys.argv or '-h' in sys.argv:
        print_help()
        return

    i = 1
    while i < len(sys.argv):
        arg = sys.argv[i]
        if arg in ('--index', '-index'):
            i += 1
            show_index = i < len(sys.argv) and sys.argv[i].lower() in ('on', 'true')
        elif arg in ('--stealth', '-stealth'):
            i += 1
            stealth = not (i < len(sys.argv) and sys.argv[i].lower() in ('off', 'false'))
        elif arg in ('--hy', '-hy'):
            i += 1
            fetch_hy = i < len(sys.argv) and sys.argv[i].lower() in ('on', 'true')
        elif arg in ('--once', '-once'):
            once = True
        else:
            try:
                parsed = int(arg)
            except ValueError:
                raise ValueError(f'无法识别的参数: {arg}') from None
            if parsed <= 0:
                raise ValueError(f'刷新秒数必须大于 0: {arg}')
            interval = parsed
        i += 1
    once = '--once' in sys.argv or '-once' in sys.argv

    has_console = sys.stdout.isatty() and sys.stdin.isatty()
    _enable_ansi_windows()
    _init_row_bg()

    # ── 加载缓存 ──
    hy_cache.update(load_json_cache(HY_CACHE_FILE))
    ma_cache.update(load_json_cache(MA_CACHE_FILE))
    pepb_cache.update(load_json_cache(PEPB_CACHE_FILE))
    get_depth_cache()
    clear_stale_depth_cache()

    if has_console and stealth:
        set_title('System')

    if once:
        run_once()
        return

    err = initialize_quotes()
    if err:
        print(err)
        sys.exit(1)

    boss_mode = False
    sort_state = {'c': 0, 'v': 0}  # 0=原样, 1=从高到低
    cursor_index = 0
    depth_mode = False
    depth_secid = None
    depth_row = None
    depth_stock_rows = None
    depth_stock_index = 0
    depth_next_refresh_time = 0.0

    def enter_depth_mode(row, rows, start_index):
        nonlocal depth_mode, depth_row, depth_secid
        nonlocal depth_stock_rows, depth_stock_index, depth_next_refresh_time
        depth_mode = True
        depth_row = row
        depth_secid = row_secid(row)
        depth_stock_rows = rows
        depth_stock_index = start_index
        depth_next_refresh_time = time.time() + 10
        force_redraw()

    def exit_depth_mode():
        nonlocal depth_mode, depth_row, depth_secid
        nonlocal depth_stock_rows, depth_next_refresh_time
        global depth_pending
        depth_mode = False
        depth_secid = None
        depth_pending = None
        depth_row = None
        depth_stock_rows = None
        depth_next_refresh_time = 0.0
        force_redraw()

    if has_console:
        sys.stdout.write('\x1b[?25l')  # 隐藏光标
        sys.stdout.flush()
    try:
        display_rows = []
        while True:
            try:
                check_window_resize()
                complete_quote_update()
                complete_depth_update()
                complete_market_total_update()

                if boss_mode:
                    render_frame(build_boss_frame())
                elif depth_mode:
                    render_frame(build_depth_frame(depth_row))
                else:
                    stock_rows = get_cached_rows(stock_quote_cache, stock_secids)
                    index_rows = get_cached_rows(index_quote_cache, index_secids)
                    apply_half_year_pct(stock_rows)
                    display_rows = get_sorted_rows(stock_rows, sort_state)
                    if cursor_index < 0:
                        cursor_index = 0
                    if cursor_index >= len(display_rows):
                        cursor_index = max(0, len(display_rows) - 1)
                    render_frame(build_list_frame(display_rows, index_rows, cursor_index))

                if fetch_hy and stock_quote_cache:
                    complete_half_year_update()
                    if time.time() >= next_hy_start_time:
                        start_half_year_update(stock_rows)
                        globals()['next_hy_start_time'] = time.time() + hy_start_interval
                complete_pepb_update()
            except Exception as e:
                sys.stdout.write(f'\x1b[{shutil.get_terminal_size().lines};1H[error] display failed: {e}{RESET}\n')
                sys.stdout.flush()

            # ── 轮询等待：按键 / 后台任务完成 / 到点分块刷新 ──
            deadline = time.time() + interval
            while time.time() < deadline:
                if not has_console:
                    # 非控制台环境：只分块刷新，不读按键
                    time.sleep(0.1)
                    complete_quote_update()
                    if time.time() >= next_chunk_time:
                        update_next_chunk()
                    continue
                if os.name == 'nt':
                    time.sleep(0.01)
                    key = get_key(0)
                else:
                    key = get_key(0.01)
                updated = complete_quote_update()
                if updated and not boss_mode:
                    break
                if complete_depth_update() and depth_mode and not boss_mode:
                    break
                if complete_market_total_update() and not boss_mode:
                    break
                # 盘口详情每 10 秒自动刷新
                if depth_mode and time.time() >= depth_next_refresh_time:
                    depth_next_refresh_time = time.time() + 10
                    break
                # 盘口后台数据（五档/均线/PEPB）到达后立即重绘
                if depth_mode:
                    if complete_ma_update() or complete_pepb_update():
                        break
                # 分块增量刷新：到点只更新缓存，屏幕在 interval 到期时统一重绘
                if not boss_mode and not depth_mode and time.time() >= next_chunk_time:
                    update_next_chunk()
                if key is None:
                    continue
                if len(key) == 1 and key.isalpha():
                    key = key.upper()

                # ── 按键处理（对应 ps1 switch） ──
                action = None
                if key == 'ESC':
                    action = 'DepthExit' if depth_mode else 'Exit'
                elif key == 'LEFT':
                    action = 'DepthExit' if depth_mode else 'Exit'
                elif key in ('R',):
                    action = 'Refresh'
                elif key in ('B', 'F9'):
                    action = 'Hide'
                elif key == 'S':
                    action = None if depth_mode else 'Mode'
                elif key == 'C':
                    action = None if depth_mode else 'SortPct'
                elif key == 'V':
                    action = None if depth_mode else 'SortVR'
                elif key == 'UP':
                    action = 'DepthPrev' if depth_mode else 'CursorUp'
                elif key == 'DOWN':
                    action = 'DepthNext' if depth_mode else 'CursorDown'
                elif key in ('RIGHT', 'ENTER'):
                    action = None if depth_mode else 'DepthEnter'

                if action is None:
                    continue

                if action == 'Exit':
                    return
                elif action == 'Refresh':
                    if depth_mode:
                        restart_depth_update(depth_secid, depth_row.get(F_NAME, ''))
                        depth_next_refresh_time = time.time() + 10
                    else:
                        all_secids = list(stock_secids) + list(index_secids)
                        if start_quote_update(all_secids, timeout=10):
                            globals()['next_chunk_time'] = time.time() + chunk_interval
                    break
                elif action == 'Hide':
                    boss_mode = not boss_mode
                    if not boss_mode:
                        force_redraw()
                    break
                elif action == 'Mode':
                    stealth = not stealth
                    show_index = not show_index
                    if has_console:
                        set_title('System' if stealth else '行情监控')
                    # 模式所需字段由后台全量刷新补齐
                    all_secids = list(stock_secids) + list(index_secids)
                    start_quote_update(all_secids, timeout=10)
                    force_redraw()
                    break
                elif action == 'SortPct':
                    sort_state['c'] = 1 if sort_state['c'] == 0 else 0
                    sort_state['v'] = 0
                    break
                elif action == 'SortVR':
                    sort_state['v'] = 1 if sort_state['v'] == 0 else 0
                    sort_state['c'] = 0
                    break
                elif action == 'CursorUp':
                    if display_rows:
                        cursor_index = (cursor_index - 1 + len(display_rows)) % len(display_rows)
                    # 不 break：仅更新光标，帧差异重绘只改两行
                elif action == 'CursorDown':
                    if display_rows:
                        cursor_index = (cursor_index + 1) % len(display_rows)
                elif action == 'DepthEnter':
                    if not depth_mode and display_rows:
                        enter_depth_mode(display_rows[cursor_index], display_rows, cursor_index)
                    break
                elif action == 'DepthExit':
                    if depth_mode:
                        cursor_index = depth_stock_index
                        exit_depth_mode()
                    break
                elif action == 'DepthPrev':
                    if depth_mode and depth_stock_rows:
                        depth_stock_index = (depth_stock_index - 1 + len(depth_stock_rows)) % len(depth_stock_rows)
                        depth_row = depth_stock_rows[depth_stock_index]
                        depth_secid = row_secid(depth_row)
                        depth_next_refresh_time = time.time() + 10
                        force_redraw()
                    break
                elif action == 'DepthNext':
                    if depth_mode and depth_stock_rows:
                        depth_stock_index = (depth_stock_index + 1) % len(depth_stock_rows)
                        depth_row = depth_stock_rows[depth_stock_index]
                        depth_secid = row_secid(depth_row)
                        depth_next_refresh_time = time.time() + 10
                        force_redraw()
                    break
                # 光标移动后立即重绘（跳出内层轮询）
                if action in ('CursorUp', 'CursorDown'):
                    break
    except KeyboardInterrupt:
        pass
    finally:
        save_depth_cache()
        if has_console:
            sys.stdout.write('\x1b[?25h')  # 恢复光标
            set_title('')
            sys.stdout.flush()
        clear_screen()
        print('已退出')


if __name__ == '__main__':
    original_output_cp = None
    if os.name == 'nt':
        try:
            import ctypes
            original_output_cp = ctypes.windll.kernel32.GetConsoleOutputCP()
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        except Exception:
            original_output_cp = None
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
    finally:
        if original_output_cp:
            ctypes.windll.kernel32.SetConsoleOutputCP(original_output_cp)

"""
股票行情核心库 —— 共享工具函数与数据源接口。

字段映射（东方财富 push2 / 新浪通用字段名）：
  f2  = 最新价       f3  = 涨跌幅(%)
  f4  = 涨跌额       f5  = 成交量(手)
  f6  = 成交额(元)   f8  = 换手率(%)
  f10 = 量比         f12 = 股票代码
  f13 = 市场(0深/1沪) f14 = 股票名称
  f15 = 最高价       f16 = 最低价
  f17 = 今开         f18 = 昨收
"""

import http.client
import json
import re
import ssl
import threading
import time
import unicodedata
import urllib.request
import urllib.parse
import os


def _build_ssl_context():
    """构建带 CA 证书的 SSL 上下文。

    macOS 上 python.org 版解释器自带 OpenSSL 但没有系统 CA 路径，
    依次尝试：默认路径 -> certifi -> /etc/ssl/cert.pem。
    """
    ctx = ssl.create_default_context()
    cafile = ctx.verify_mode is not None and ssl.get_default_verify_paths().cafile
    if cafile and os.path.exists(cafile):
        return ctx
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    if os.path.exists('/etc/ssl/cert.pem'):
        return ssl.create_default_context(cafile='/etc/ssl/cert.pem')
    return ctx


_SSL_CONTEXT = _build_ssl_context()

# ── 字段名常量 ──────────────────────────────────────────────
F_PRICE       = 'f2'   # 最新价
F_PCT_CHG     = 'f3'   # 涨跌幅(%)
F_CHG         = 'f4'   # 涨跌额
F_VOL         = 'f5'   # 成交量(手)
F_AMT         = 'f6'   # 成交额(元)
F_TURNOVER    = 'f8'   # 换手率(%)
F_VOL_RATIO   = 'f10'  # 量比
F_CODE        = 'f12'  # 代码
F_MARKET      = 'f13'  # 市场 (0=深, 1=沪)
F_NAME        = 'f14'  # 名称
F_HIGH        = 'f15'  # 最高价
F_LOW         = 'f16'  # 最低价
F_OPEN        = 'f17'  # 今开
F_PREV_CLOSE  = 'f18'  # 昨收
F_TOTAL_CAP   = 'f20'  # 总市值
F_FLOAT_CAP   = 'f21'  # 流通市值
F_PE          = 'f9'   # 市盈率
F_PB          = 'f23'  # 市净率
F_LATEST_VOL  = 'f30'  # 现手（最近成交手）
F_IOPV        = 'f441' # ETF IOPV 实时估值

# 东方财富 stock/get 接口的公开网页版 ut 参数
EM_UT_TOKEN = 'fa5fd1943c7b386f172d5113dba1e33d'

# 列表行情字段集合（与 watch_quotes.ps1 对齐；PE/PB 走独立缓存接口）
FULL_FIELDS = [F_CODE, F_MARKET, F_NAME, F_PRICE, F_PCT_CHG, F_CHG,
               F_VOL, F_AMT, F_TURNOVER, F_VOL_RATIO, F_HIGH, F_LOW,
               F_OPEN, F_PREV_CLOSE, F_TOTAL_CAP, F_FLOAT_CAP,
               F_LATEST_VOL, F_IOPV]
STEALTH_FIELDS = [F_PRICE, F_PCT_CHG, F_CHG, F_AMT, F_TURNOVER, F_VOL_RATIO,
                  F_CODE, F_MARKET, F_NAME, F_TOTAL_CAP, F_FLOAT_CAP,
                  F_LATEST_VOL, F_IOPV]

# 盘口缓存有效期（秒）
DEPTH_CACHE_MAX_AGE = 180

# ── 脚本所在目录 ────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SECID_CACHE_FILE = os.path.join(BASE_DIR, '.secids_cache.json')

# ── 缓存文件 ────────────────────────────────────────────────
HY_CACHE_FILE = os.path.join(BASE_DIR, '.hy_pct_cache.json')
MA_CACHE_FILE = os.path.join(BASE_DIR, '.ma_cache.json')
PEPB_CACHE_FILE = os.path.join(BASE_DIR, '.pepb_cache.json')
DEPTH_CACHE_FILE = os.path.join(BASE_DIR, '.depth_cache.json')


def log_message(message):
    if os.environ.get('WATCH_FRAME_LOG') != '1':
        return
    try:
        line = f"{time.strftime('%H:%M:%S')} {message}\n"
        with open(os.path.join(BASE_DIR, '.frame_log.txt'), 'a', encoding='utf-8') as f:
            f.write(line)
    except OSError:
        pass


# ── 3市场成交总额缓存与对应指数 ──────────────────────────────
MARKET_TOTAL_CACHE_FILE = os.path.join(BASE_DIR, '.market_total_cache.json')
MARKET_TOTAL_SECIDS = {
    'sh': '1.000001',   # 上证指数 -> 沪市
    'sz': '0.399001',   # 深证成指 -> 深市
    'bj': '0.899050',   # 北证50   -> 北市
}

# ── 上证/深证指数识别正则 ───────────────────────────────────
_RE_SH_INDEX      = re.compile(r'^000(001|688)$')
_RE_SZ_BJ_INDEX   = re.compile(r'^(399|899|930)\d{3}$')


# ── HTTP 长连接池（按线程隔离复用，减少 TCP/TLS 握手） ────────
_http_pool = {}
_http_pool_lock = threading.Lock()


def _pool_get(scheme, host, timeout):
    key = (scheme, host, threading.get_ident())
    with _http_pool_lock:
        if len(_http_pool) > 32:
            # 清理已结束线程遗留的连接，避免句柄泄漏
            alive = {t.ident for t in threading.enumerate()}
            for k in [k for k in _http_pool if k[2] not in alive]:
                _pool_drop_locked(k)
        conn = _http_pool.get(key)
        if conn is None:
            if scheme == 'https':
                conn = http.client.HTTPSConnection(
                    host, timeout=timeout, context=_SSL_CONTEXT)
            else:
                conn = http.client.HTTPConnection(host, timeout=timeout)
            _http_pool[key] = conn
    if conn.sock is not None:
        try:
            conn.sock.settimeout(timeout)
        except OSError:
            pass
    return conn


def _pool_drop_locked(key):
    conn = _http_pool.pop(key, None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _http_get(url, timeout=15, headers=None):
    """HTTP GET：默认走线程内长连接；配置代理时回退 urllib（支持代理环境）。"""
    if urllib.request.getproxies():
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CONTEXT) as resp:
            return resp.read()
    parts = urllib.parse.urlsplit(url)
    key = (parts.scheme, parts.netloc, threading.get_ident())
    conn = _pool_get(parts.scheme, parts.netloc, timeout)
    path = parts.path + ('?' + parts.query if parts.query else '')
    try:
        conn.request('GET', path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
    except Exception:
        with _http_pool_lock:
            _pool_drop_locked(key)
        raise
    if resp.status >= 400:
        raise RuntimeError(f'HTTP {resp.status}: {url}')
    return body


def fetch(url, timeout=15, retries=1, extra_headers=None):
    """HTTP GET 并解析 JSON，支持自动重试。"""
    last_err = None
    for i in range(retries):
        try:
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            }
            if extra_headers:
                headers.update(extra_headers)
            body = _http_get(url, timeout=timeout, headers=headers)
            return json.loads(body.decode('utf-8'))
        except Exception as e:
            last_err = e
            if i < retries - 1:
                time.sleep(0.2 * (i + 1))
    raise last_err


def secid_to_sina_code(secid):
    """将东方财富 secid (如 1.600519) 转换为新浪代码 (如 sh600519)。"""
    if '.' in secid:
        market, code = secid.split('.', 1)
    else:
        market, code = '0', secid
    prefix = {'0': 'sz', '1': 'sh'}.get(market, 'bj')
    if (market == '1' and _RE_SH_INDEX.match(code)) or \
       (market == '0' and _RE_SZ_BJ_INDEX.match(code)):
        prefix = 's_' + prefix
    return prefix + code


def parse_sina_quote_response(text):
    """解析新浪财经 JS 响应，返回与东财 push2 兼容的 dict 列表。"""
    rows = []
    for line in text.splitlines():
        m = re.search(r'var hq_str_([a-z_]+(\d+))="([^"]*)";', line)
        if not m:
            continue
        sina_code = m.group(1)
        content = m.group(3)
        if not content:
            continue
        parts = content.split(',')
        code = m.group(2)

        if re.search(r'^s?_?sh', sina_code):
            market_num = '1'
        elif re.search(r'^s?_?sz', sina_code):
            market_num = '0'
        elif re.search(r'^s?_?bj', sina_code):
            market_num = 'other'
        else:
            market_num = '1'

        row = {F_CODE: code, F_MARKET: market_num, F_NAME: parts[0],
               F_TURNOVER: '-', F_VOL_RATIO: '-', F_IOPV: '-'}

        if sina_code.startswith('s_'):
            # 指数
            if len(parts) < 4:
                continue
            row.update({
                F_PRICE: parts[1],
                F_CHG: parts[2],
                F_PCT_CHG: parts[3],
                F_VOL: parts[4] if len(parts) > 4 else '-',
                F_AMT: parts[5] if len(parts) > 5 else '-',
                F_HIGH: '-', F_LOW: '-', F_OPEN: '-', F_PREV_CLOSE: '-'
            })
            try:
                p = float(parts[1])
                c = float(parts[2])
                row[F_PREV_CLOSE] = round(p - c, 4)
            except Exception:
                pass
        else:
            # 个股
            if len(parts) < 6:
                continue
            row.update({
                F_PRICE: parts[3],
                F_PREV_CLOSE: parts[2],
                F_OPEN: parts[1],
                F_HIGH: parts[4],
                F_LOW: parts[5],
                F_VOL: str(int(parts[8]) // 100) if len(parts) > 8 and parts[8].isdigit() else '-',
                F_AMT: parts[9] if len(parts) > 9 else '-'
            })
            try:
                p = float(parts[3])
                pc = float(parts[2])
                row[F_CHG] = round(p - pc, 3)
                row[F_PCT_CHG] = round((p - pc) / pc * 100, 2) if pc != 0 else 0
            except Exception:
                row[F_CHG] = '-'
                row[F_PCT_CHG] = '-'
        rows.append(row)
    return rows


def fetch_quotes_sina(secids, retries=1):
    """通过新浪财经获取行情（兜底数据源）。"""
    if not secids:
        return []
    sina_codes = [secid_to_sina_code(s) for s in secids]
    url = 'https://hq.sinajs.cn/list=' + ','.join(sina_codes)
    last_err = None
    for i in range(retries):
        try:
            body = _http_get(url, timeout=15,
                             headers={'Referer': 'https://finance.sina.com.cn/'})
            # 使用 gbk 解码（gb2312 的超集，更安全）
            text = body.decode('gbk', errors='replace')
            return parse_sina_quote_response(text)
        except Exception as e:
            last_err = e
            if i < retries - 1:
                time.sleep(0.3 * (i + 1))
    raise last_err


def fmt_num(v, digits=2, divisor=1):
    """格式化数字：千分位、指定小数位、可除数转换。"""
    if v in (None, '-', ''):
        return '-'
    try:
        f = float(v) / divisor
        if digits == 0:
            return f"{int(f):,}"
        return f"{f:,.{digits}f}"
    except Exception:
        return str(v)


def is_etf(row):
    """根据股票名称判断是否属于 ETF（名称含 ETF 字样）。"""
    name = str(row.get(F_NAME, ''))
    return 'ETF' in name.upper()


def fmt_price(v, row):
    """格式化交易价格：ETF 保留 3 位小数，普通股票/指数保留 2 位。"""
    return fmt_num(v, digits=3 if is_etf(row) else 2)


def char_width(c):
    if unicodedata.combining(c):
        return 0
    return 2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1


def display_width(s):
    """按 East Asian Width 计算终端显示宽度。"""
    return sum(char_width(c) for c in str(s))


def pad_center(s, width):
    s = str(s)
    sw = display_width(s)
    left = max(0, (width - sw) // 2)
    right = max(0, width - sw - left)
    return ' ' * left + s + ' ' * right


def pad_left(s, width):
    s = str(s)
    sw = display_width(s)
    pad = max(0, width - sw)
    return ' ' * pad + s


def pad_right(s, width):
    s = str(s)
    sw = display_width(s)
    pad = max(0, width - sw)
    return s + ' ' * pad


def truncate_name(s, max_width=8):
    """截断名称至指定显示宽度。"""
    s = str(s)
    w = 0
    result = []
    for c in s:
        cw = char_width(c)
        if w + cw <= max_width:
            w += cw
            result.append(c)
        else:
            break
    return ''.join(result)


def split_name(name):
    """将股票名称拆分为两半（用于两行显示）。"""
    name = str(name)
    mid = (len(name) + 1) // 2
    return name[:mid], name[mid:]


def search_secids(names, meta=None):
    """通过东方财富搜索 API 将股票名称转为 secid。

    Args:
        names: 股票/指数名称列表
        meta: 可选 dict，用于回填 name/code/market 信息

    Returns:
        secid 列表 (如 ['1.600519', '0.000001'])
    """
    try:
        with open(SECID_CACHE_FILE, 'r', encoding='utf-8') as f:
            cache = json.load(f)
    except (OSError, ValueError, TypeError):
        cache = {}

    resolved = {}
    items_by_name = {}
    changed = False
    for name in names:
        if name in cache:
            resolved[name] = cache[name]
            continue
        try:
            url = (
                "https://searchapi.eastmoney.com/api/suggest/get?"
                f"input={urllib.parse.quote(name)}&type=14&count=5"
            )
            try:
                data = fetch(url, timeout=10)
            except (ValueError, json.JSONDecodeError):
                # 部分网络/客户端指纹下 https 会返回 JSONP 诱饵响应，回退到 http
                data = fetch(url.replace('https://', 'http://', 1), timeout=10)
            items = data.get('QuotationCodeTable', {}).get('Data') or []
            item = next((it for it in items
                         if it.get('Name') == name or it.get('Code') == name), None)
            if item is None:
                log_message(f"security not matched exactly: {name}")
                continue
            secid = item.get('QuoteID')
            if not secid:
                continue
            resolved[name] = secid
            items_by_name[name] = item
            cache[name] = secid
            changed = True
        except Exception as e:
            log_message(f"security search failed: {name}: {e}")

    if changed:
        try:
            temp_path = SECID_CACHE_FILE + '.tmp'
            with open(temp_path, 'w', encoding='utf-8') as f:
                json.dump(cache, f, ensure_ascii=False)
            os.replace(temp_path, SECID_CACHE_FILE)
        except OSError as e:
            log_message(f"secid cache save failed: {e}")

    secids = [resolved[name] for name in names if name in resolved]
    if meta is not None:
        for name, item in items_by_name.items():
            secid = resolved[name]
            meta[secid] = {
                'name': item.get('Name', name),
                'code': item.get('Code'),
                'market': '深A' if str(item.get('MktNum')) == '0' else '沪A',
            }
    return secids


# ── 东财接口熔断：连续失败后一段时间内直连新浪，冷却后半开探测 ──
_EM_FAIL_THRESHOLD = 2
_EM_COOLDOWN = 300.0
_em_fail_count = 0
_em_circuit_until = 0.0
last_quote_source = 'eastmoney'  # 最近一次列表行情来源，供界面状态提示


def _em_circuit_open():
    return time.time() < _em_circuit_until


def _em_record(ok):
    global _em_fail_count, _em_circuit_until
    if ok:
        _em_fail_count = 0
        return
    _em_fail_count += 1
    if _em_fail_count >= _EM_FAIL_THRESHOLD:
        _em_fail_count = 0
        _em_circuit_until = time.time() + _EM_COOLDOWN
        log_message(f'eastmoney circuit open for {_EM_COOLDOWN:.0f}s, using Sina directly')


def fetch_quote_rows(secids, stealth=False, timeout=15):
    """获取行情数据：主用东财 push2，失败自动降级到新浪。

    Args:
        secids: secid 列表
        stealth: 隐蔽模式使用精简字段（与 ps1 的 STEALTH_FIELDS 一致）
        timeout: 单次请求超时秒数

    Returns:
        list[dict]: 每只股票的行情字段，字段名见模块顶部常量
    """
    global last_quote_source
    if not secids:
        return []

    # 1) 主数据源：东方财富（熔断打开时跳过，避免每轮硬吃超时）
    if not _em_circuit_open():
        try:
            fields = ','.join(STEALTH_FIELDS if stealth else FULL_FIELDS)
            secid_str = ','.join(secids)
            quote_url = (
                "https://push2.eastmoney.com/api/qt/ulist.np/get?"
                f"fltt=2&invt=2&fields={fields}&secids={secid_str}"
            )
            qdata = fetch(quote_url, timeout=timeout, retries=2)
            rows = qdata.get('data', {}).get('diff', [])
            if rows:
                _em_record(True)
                last_quote_source = 'eastmoney'
                return rows
            _em_record(False)
        except Exception as e:
            _em_record(False)
            log_message(f'EastMoney quote fetch failed: {e}')

    # 2) 兜底数据源：新浪财经
    try:
        rows = fetch_quotes_sina(secids, retries=2)
        if rows:
            last_quote_source = 'sina'
            log_message(f'switched to Sina fallback ({len(rows)}/{len(secids)} symbols)')
            return rows
    except Exception as e:
        log_message(f'Sina quote fetch failed: {e}')

    raise RuntimeError('所有行情数据源均不可用（东财、新浪）')


def fetch_etf_iopv(secid, retries=1):
    """获取 ETF 的 IOPV 实时估值；无有效数据时返回 None。"""
    url = (
        "https://push2.eastmoney.com/api/qt/ulist.np/get?"
        f"fltt=2&invt=2&fields={F_IOPV}&secids={secid}"
    )
    data = fetch(url, timeout=10, retries=retries)
    rows = data.get('data', {}).get('diff') or []
    if not rows:
        return None
    value = _safe_float(rows[0].get(F_IOPV))
    return value if value is not None and value > 0 else None


def fmt_open_price(open_val, prev_close_val, digits=2):
    """格式化今开价，附带相对昨收的箭头指示。"""
    price_str = fmt_num(open_val, digits=digits)
    try:
        o = float(open_val)
        p = float(prev_close_val)
        if o > p:
            return price_str, '↑'
        elif o < p:
            return price_str, '↓'
        else:
            return price_str, '-'
    except Exception:
        pass
    return price_str, ' '


def _valid_depth_pairs(pairs):
    return (isinstance(pairs, list) and len(pairs) == 5
            and all(isinstance(p, (list, tuple)) and len(p) == 2 for p in pairs))


def parse_sina_depth_response(text, sina_code, name=None):
    """解析新浪盘口返回（五档 + 基础行情），与 ps1 Parse-SinaDepthResponse 对齐。"""
    m = re.search(r'var hq_str_' + re.escape(sina_code) + r'="([^"]*)";', text)
    if not m:
        return None
    content = m.group(1)
    if not content:
        return None
    parts = content.split(',')
    if len(parts) < 33:
        return None

    def _num(idx):
        return _safe_float(parts[idx])

    def _vol(idx):
        # 新浪返回的委托量是股数，转成手数（1手=100股）
        v = _num(idx)
        return int(v / 100) if v is not None else None

    price = _num(3)
    prev = _num(2)
    change = round(price - prev, 4) if price is not None and prev is not None else None
    pct = round(change / prev * 100, 2) if change is not None and prev else None
    vol_shares = _num(8)
    volume = int(vol_shares // 100) if vol_shares is not None else None
    return {
        'name': name if name else parts[0],
        'code': re.sub(r'^[a-z_]+', '', sina_code),
        'price': price,
        'prev_close': prev,
        'open': _num(1),
        'high': _num(4),
        'low': _num(5),
        'volume': volume,
        'amount': _num(9),
        'turnover': None,
        'change': change,
        'pct_chg': pct,
        'asks': [(_num(21), _vol(20)), (_num(23), _vol(22)), (_num(25), _vol(24)),
                 (_num(27), _vol(26)), (_num(29), _vol(28))],
        'bids': [(_num(11), _vol(10)), (_num(13), _vol(12)), (_num(15), _vol(14)),
                 (_num(17), _vol(16)), (_num(19), _vol(18))],
    }


def fetch_depth_data(secid, name=None, retries=2):
    """获取盘口数据：新浪五档为主，东财逐笔成交与 ETF IOPV 补充。

    Returns:
        dict 或 None（获取失败时）。
        字段: name, code, price, prev_close, open, high, low,
              volume(手), amount, turnover, change, pct_chg,
              asks/bids: [(price, vol), ...] 五档，
              last_trade_time/price/volume（有逐笔数据时），
              iopv（ETF 时），date, fetched_at
    """
    sina_code = secid_to_sina_code(secid)
    url = f'https://hq.sinajs.cn/list={sina_code}'
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'Referer': 'https://finance.sina.com.cn',
    }
    depth = None
    last_err = None
    for i in range(retries):
        try:
            body = _http_get(url, timeout=10, headers=headers)
            text = body.decode('gbk', errors='replace')
            depth = parse_sina_depth_response(text, sina_code, name)
            break
        except Exception as e:
            last_err = e
            if i < retries - 1:
                time.sleep(0.3 * (i + 1))
    if depth is None:
        log_message(f'sina depth fetch failed for {secid}: {last_err}')
        return None

    # 东财逐笔成交（补充最新一笔，失败不影响主体）
    try:
        detail_url = (
            'https://push2.eastmoney.com/api/qt/stock/details/get?'
            f'secid={secid}&fields1=f1,f2,f3,f4&fields2=f51,f52,f53,f54'
        )
        data = fetch(detail_url, timeout=10, retries=3, extra_headers={
            'Referer': 'https://quote.eastmoney.com/',
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        })
        details = (data.get('data') or {}).get('details') or []
        if details:
            last = details[-1].split(',')
            if len(last) >= 3:
                depth['last_trade_time'] = last[0]
                depth['last_trade_price'] = _safe_float(last[1])
                try:
                    depth['last_trade_volume'] = int(float(last[2]))
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass

    # ETF 的 IOPV 实时估值
    if name and 'ETF' in str(name).upper():
        try:
            iopv = fetch_etf_iopv(secid, retries=2)
            if iopv is not None:
                depth['iopv'] = iopv
        except Exception:
            pass

    depth['date'] = time.strftime('%Y-%m-%d')
    depth['fetched_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    return depth


def _safe_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _limit_ratio_for_code(code, name=''):
    """根据股票代码和名称返回涨跌停限制比例。"""
    code = str(code)
    name = str(name).upper()
    if 'ST' in name:
        return 0.05
    if code.startswith('688') or code.startswith('300') or code.startswith('301'):
        return 0.20
    if code.startswith('8') or code.startswith('4'):
        return 0.30
    return 0.10


# ── 通用 JSON 缓存读写 ──────────────────────────────────────
def load_json_cache(path):
    """读取 JSON 缓存文件；文件缺失或损坏时返回空 dict。"""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_json_cache(path, data, label='cache'):
    """原子保存 JSON 缓存，避免中断留下半个文件。"""
    temp_path = path + '.tmp'
    try:
        with open(temp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(temp_path, path)
    except OSError as e:
        log_message(f'{label} cache save failed: {e}')


# ── 盘口缓存（3 分钟有效） ─────────────────────────────────
_depth_cache = None


def get_depth_cache():
    """获取全局盘口缓存（首次调用时从磁盘加载）。"""
    global _depth_cache
    if _depth_cache is None:
        _depth_cache = load_json_cache(DEPTH_CACHE_FILE)
    return _depth_cache


def save_depth_cache():
    if _depth_cache is not None:
        save_json_cache(DEPTH_CACHE_FILE, _depth_cache, 'depth')


def get_fresh_depth_cache(secid):
    """返回有效期内且结构完整的盘口缓存，否则 None。"""
    import datetime
    d = get_depth_cache().get(secid)
    if not isinstance(d, dict):
        return None
    if not _valid_depth_pairs(d.get('asks')) or not _valid_depth_pairs(d.get('bids')):
        return None
    try:
        fetched_at = datetime.datetime.strptime(
            str(d.get('fetched_at')), '%Y-%m-%d %H:%M:%S')
    except Exception:
        return None
    age = (datetime.datetime.now() - fetched_at).total_seconds()
    if age < 0 or age > DEPTH_CACHE_MAX_AGE:
        return None
    return d


def clear_stale_depth_cache():
    """清除结构无效或超过 3 分钟的盘口缓存。"""
    cache = get_depth_cache()
    for k in [k for k in cache if get_fresh_depth_cache(k) is None]:
        cache.pop(k, None)


# ── 日均线 / 半年涨跌 / PE-PB 计算 ─────────────────────────
MA_PERIODS = (5, 10, 20, 30, 120, 250)


def fetch_daily_klines(secid, limit=300):
    """获取日线 (日期, 收盘价) 序列，供日均线与半年涨跌共用。"""
    url = (
        'https://push2his.eastmoney.com/api/qt/stock/kline/get?'
        f'secid={secid}&fields1=f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13&'
        'fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61&'
        f'klt=101&fqt=0&end=20500101&lmt={limit}'
    )
    try:
        data = fetch(url, timeout=15)
        klines = (data.get('data') or {}).get('klines') or []
        out = []
        for k in klines:
            parts = k.split(',')
            if len(parts) >= 3:
                out.append((parts[0], float(parts[2])))
        return out
    except Exception as e:
        log_message(f'daily kline fetch failed for {secid}: {e}')
        return []


def compute_daily_mas(secid, klines=None):
    """计算 5/10/20/30/120/250 日均线；数据不足 10 条时返回 None。"""
    import datetime
    if klines is None:
        klines = fetch_daily_klines(secid, 300)
    closes = [c for _, c in klines]
    if len(closes) < 10:
        return None
    entry = {'date': datetime.date.today().strftime('%Y-%m-%d')}
    for p in MA_PERIODS:
        if len(closes) >= p:
            entry[f'ma{p}'] = round(sum(closes[-p:]) / p, 2)
    return entry


def _add_months(d, months):
    """日期按月偏移（月末自动回退），等价于 .NET AddMonths。"""
    import calendar
    import datetime
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return datetime.date(y, m, day)


def get_half_year_pct(secid, klines=None):
    """半年涨跌幅(%)：最新收盘相对 6 个月前之后首个交易日收盘。失败返回 None。"""
    import datetime
    if klines is None:
        # 6 个月约 125 个交易日，140 根留有余量
        klines = fetch_daily_klines(secid, 140)
    if not klines:
        return None
    try:
        latest_date = datetime.datetime.strptime(klines[-1][0], '%Y-%m-%d').date()
        target_date = _add_months(latest_date, -6)
        target_price = None
        for date_str, close in klines:
            d = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()
            if d >= target_date:
                target_price = close
                break
        if not target_price:
            return None
        current = klines[-1][1]
        return round((current - target_price) / target_price * 100, 2)
    except Exception:
        return None


def fetch_pepb_batch(secids):
    """批量获取 PE/PB（一次 ulist 请求），返回 {secid: {'pe','pb'}}。"""
    if not secids:
        return {}
    url = (
        'https://push2.eastmoney.com/api/qt/ulist.np/get?'
        f'fltt=2&invt=2&fields=f9,f23,f12,f13&secids={",".join(secids)}'
    )
    result = {}
    try:
        data = fetch(url, timeout=15)
        for row in (data.get('data') or {}).get('diff') or []:
            secid = f"{row.get('f13')}.{row.get('f12')}"
            pe = _safe_float(row.get('f9'))
            pb = _safe_float(row.get('f23'))
            if pe is not None and pb is not None:
                result[secid] = {'pe': round(pe, 2), 'pb': round(pb, 2)}
    except Exception as e:
        log_message(f'PE/PB batch fetch failed: {e}')
    return result


def get_key(timeout=0.1):
    """跨平台非阻塞读取单个按键。

    在 Windows 上使用 msvcrt，在 Unix 上使用 tty+termios+select。

    Args:
        timeout: 轮询超时（秒），仅在 Unix select 模式下生效

    Returns:
        str 或 None:
            'UP', 'DOWN', 'LEFT', 'RIGHT', 'ENTER', 'ESC', 'R', 'r',
            或 None（超时无输入）
    """
    import sys
    if sys.platform == 'win32':
        import msvcrt
        if not msvcrt.kbhit():
            return None
        ch = msvcrt.getch()
        if ch in (b'\xe0', b'\x00'):
            ch2 = msvcrt.getch()
            _arrow = {b'H': 'UP', b'P': 'DOWN', b'K': 'LEFT', b'M': 'RIGHT',
                      b'C': 'F9'}
            return _arrow.get(ch2)
        if ch == b'\r':
            return 'ENTER'
        if ch == b'\x1b':
            return 'ESC'
        try:
            decoded = ch.decode('utf-8', errors='replace')
            return decoded if len(decoded) == 1 else None
        except Exception:
            return None
    else:
        # Unix: read escape sequences
        import select
        import tty
        import termios

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            # 注意：必须用 os.read 直接读 fd。sys.stdin.read 经过缓冲区，
            # 会把 ESC 序列的后续字节（如 [B）预先吞掉，方向键被误判成 Esc。
            r, _, _ = select.select([fd], [], [], timeout)
            if not r:
                return None
            ch = os.read(fd, 1)
            if ch == b'\x1b':
                r2, _, _ = select.select([fd], [], [], 0.05)
                if r2:
                    ch2 = os.read(fd, 1)
                    if ch2 == b'[':
                        r3, _, _ = select.select([fd], [], [], 0.05)
                        if not r3:
                            return 'ESC'
                        ch3 = os.read(fd, 1)
                        _arrow = {b'A': 'UP', b'B': 'DOWN', b'C': 'RIGHT', b'D': 'LEFT'}
                        if ch3 in _arrow:
                            return _arrow[ch3]
                        if ch3 == b'2':
                            # F9: ESC [ 2 0 ~
                            rest = b''
                            for _ in range(2):
                                r4, _, _ = select.select([fd], [], [], 0.05)
                                if not r4:
                                    break
                                rest += os.read(fd, 1)
                            if rest == b'0~':
                                return 'F9'
                        return None
                return 'ESC'
            if ch in (b'\r', b'\n'):
                return 'ENTER'
            try:
                decoded = ch.decode('utf-8', errors='replace')
                return decoded if len(decoded) == 1 else None
            except Exception:
                return None
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)


def load_market_total_cache():
    """加载3市场成交额历史缓存。"""
    try:
        with open(MARKET_TOTAL_CACHE_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_market_total_cache(cache):
    """原子保存3市场成交额历史缓存，避免中断留下半个 JSON。"""
    temp_path = MARKET_TOTAL_CACHE_FILE + '.tmp'
    try:
        with open(temp_path, 'w', encoding='utf-8') as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(temp_path, MARKET_TOTAL_CACHE_FILE)
    except OSError as e:
        log_message(f'market cache save failed: {e}')


_market_total_cache = None
_market_history_refresh_date = None
_market_history_ready = False
_market_total_next_retry = 0.0


def get_market_total_cache():
    """获取全局缓存对象（首次调用时从磁盘加载）。"""
    global _market_total_cache
    if _market_total_cache is None:
        _market_total_cache = load_market_total_cache()
    return _market_total_cache


def fetch_index_kline_amounts(secid, days=20):
    """获取指数日线成交额历史，返回 [(date, amount), ...]。"""
    import datetime
    today = datetime.date.today()
    beg = (today - datetime.timedelta(days=days + 5)).strftime('%Y%m%d')
    end = (today + datetime.timedelta(days=1)).strftime('%Y%m%d')
    url = (
        "https://push2his.eastmoney.com/api/qt/stock/kline/get?"
        f"secid={secid}&fields1=f1,f2,f3,f4,f5,f6&"
        "fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61&"
        f"klt=101&fqt=0&beg={beg}&end={end}"
    )
    try:
        data = fetch(url, timeout=15,
                     extra_headers={'Referer': 'https://quote.eastmoney.com/'})
        klines = data.get('data', {}).get('klines', [])
        result = []
        for k in klines:
            parts = k.split(',')
            if len(parts) >= 7:
                result.append((parts[0], float(parts[6])))
        return result
    except Exception as e:
        log_message(f'market total kline fetch failed for {secid}: {e}')
        return []


def warm_market_total_cache():
    """每天刷新历史成交额；由后台线程调用，不在绘制时访问网络。"""
    import datetime
    global _market_history_refresh_date, _market_history_ready, _market_total_next_retry
    today_str = datetime.date.today().strftime('%Y-%m-%d')
    if _market_history_refresh_date == today_str or time.time() < _market_total_next_retry:
        return
    _market_history_refresh_date = today_str
    cache = get_market_total_cache()
    changed = False
    fresh_count = 0
    for secid in MARKET_TOTAL_SECIDS.values():
        dates = cache.setdefault(secid, {})
        items = fetch_index_kline_amounts(secid, 20)
        if items:
            fresh_count += 1
        for date_str, amount in items:
            dates[date_str] = amount
            changed = True
    if changed:
        save_market_total_cache(cache)
    _market_history_ready = fresh_count == len(MARKET_TOTAL_SECIDS)
    if _market_history_ready:
        _market_total_next_retry = 0.0
    else:
        _market_history_refresh_date = None
        _market_total_next_retry = time.time() + 60


def _trading_elapsed_minutes(time_str):
    """计算 A 股从开盘到指定时刻的累计交易分钟数（09:30-11:30, 13:00-15:00，共240分钟）。"""
    import datetime
    t = datetime.datetime.strptime(time_str, '%H:%M')
    minutes = t.hour * 60 + t.minute

    am_start = 9 * 60 + 30   # 570
    am_end = 11 * 60 + 30    # 690
    pm_start = 13 * 60       # 780
    pm_end = 15 * 60         # 900

    if minutes <= am_start:
        return 0
    if minutes <= am_end:
        return minutes - am_start
    if minutes <= pm_start:
        return am_end - am_start
    if minutes <= pm_end:
        return (am_end - am_start) + (minutes - pm_start)
    return (am_end - am_start) + (pm_end - pm_start)  # 240


def get_market_total_amounts(index_rows):
    """计算沪深京三市场今日成交总额及量比。

    量比 = (今日累计成交额 / 已交易分钟数) / (过去5日日均成交额 / 240)

    Returns:
        dict: {'total_yi': 总额(亿), 'ratio': 量比} 或 None（数据不足）。
    """
    import datetime
    cache = get_market_total_cache()
    today = datetime.date.today()
    if not _market_history_ready or today.weekday() >= 5:
        return None
    today_str = today.strftime('%Y-%m-%d')

    # 从已有指数行情中提取今日成交额
    today_amounts = {}
    for r in index_rows:
        secid = f"{r.get(F_MARKET, '0')}.{r.get(F_CODE, '')}"
        if secid in MARKET_TOTAL_SECIDS.values():
            try:
                today_amounts[secid] = float(r.get(F_AMT, 0) or 0)
            except Exception:
                today_amounts[secid] = 0.0

    if len(today_amounts) != 3 or any(v <= 0 for v in today_amounts.values()):
        return None

    date_sets = [
        {d for d in cache.get(secid, {}) if d < today_str}
        for secid in MARKET_TOTAL_SECIDS.values()
    ]
    dates = sorted(set.intersection(*date_sets), reverse=True)[:5]
    if len(dates) < 5:
        return None

    # 只按三个市场共同交易日合计，避免日期错位
    total_by_day = [
        sum(cache[secid][d] for secid in MARKET_TOTAL_SECIDS.values())
        for d in dates
    ]

    avg = sum(total_by_day) / len(total_by_day)
    today_total = sum(today_amounts.values())

    current_time = datetime.datetime.now().strftime('%H:%M')
    elapsed = _trading_elapsed_minutes(current_time)
    if elapsed <= 0:
        return None

    total_minutes = 240
    ratio = (today_total / elapsed) / (avg / total_minutes) if avg > 0 else None
    return {
        'total_yi': round(today_total / 1e8, 2),
        'ratio': round(ratio, 2) if ratio is not None else None,
    }


def build_market_total_line(info, stealth=False, table_width=114):
    """构造三市成交总额/量比行；数据不足时返回 None。"""
    if not info or info.get('total_yi') is None or info.get('ratio') is None:
        return None
    label = '三市总额/量比 '
    amount_str = str(info['total_yi'])
    value = f"{amount_str} / {info['ratio']}"
    if stealth:
        # 与 stealth 指数行 "change / pct%" 的斜杠对齐（0-based 显示列 32）
        spaces = 32 - display_width(label) - display_width(amount_str)
        line = label + ' ' * max(0, spaces) + value
    else:
        line = label + value
    return pad_right(line, table_width)


def print_market_total(info, table_width=114):
    """在指数方块下方打印三市成交总额与量比。"""
    line = build_market_total_line(info, table_width=table_width)
    if line:
        print(line)


def build_index_lines(rows, table_width=114):
    """构造指数行情方块行（与 ps1 Print-IndexRows 普通模式一致）。"""
    lines = ['-' * table_width]

    per_row = 5
    sep = ' | '
    sep_w = display_width(sep)

    boxes = []
    min_box_w = 0
    for r in rows:
        name = truncate_name(r.get(F_NAME, ''))
        price = fmt_num(r.get(F_PRICE))
        change = fmt_num(r.get(F_CHG))
        pct = fmt_num(r.get(F_PCT_CHG))
        right2 = f"{change} / {pct}%"
        boxes.append((name, price, right2))
        min_box_w = max(
            min_box_w,
            display_width(name) + display_width(price),
            display_width(right2),
        )

    box_w = (table_width - (per_row - 1) * sep_w) // per_row
    if box_w < min_box_w:
        box_w = min_box_w

    def fmt_top(name, price):
        pad = max(0, box_w - display_width(name) - display_width(price))
        return name + ' ' * pad + price

    def fmt_bottom(right2):
        pad = max(0, box_w - display_width(right2))
        return ' ' * pad + right2

    for i in range(0, len(boxes), per_row):
        parts1 = []
        parts2 = []
        for j in range(per_row):
            if i + j >= len(boxes):
                break
            name, price, right2 = boxes[i + j]
            parts1.append(fmt_top(name, price))
            parts2.append(fmt_bottom(right2))
        line1 = sep.join(parts1)
        line2 = sep.join(parts2)
        pad = table_width - display_width(line1)
        if pad > 0:
            line1 += ' ' * pad
        pad = table_width - display_width(line2)
        if pad > 0:
            line2 += ' ' * pad
        lines.append(line1)
        lines.append(line2)
    return lines


def print_indices(rows, table_width=114):
    """以方块形式打印指数行情。"""
    for line in build_index_lines(rows, table_width):
        print(line)

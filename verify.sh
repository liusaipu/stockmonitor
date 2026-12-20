#!/bin/sh
# macOS / Linux 自检：编码、核心逻辑单元自测，以及一次真实行情获取。
set -u

SOURCE=$0
while [ -h "$SOURCE" ]; do
    DIR=$(cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)
    SOURCE=$(readlink "$SOURCE")
    case $SOURCE in
        /*) ;;
        *) SOURCE=$DIR/$SOURCE ;;
    esac
done
ROOT=$(cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)

if command -v python3 >/dev/null 2>&1; then
    PY=python3
else
    PY=python
fi

echo "[1/3] 检查 watch_quotes.ps1 的 UTF-8 BOM"
BOM=$(head -c 3 "$ROOT/watch_quotes.ps1" | od -An -tx1 | tr -d ' \n')
if [ "$BOM" != "efbbbf" ]; then
    echo "[FAIL] watch_quotes.ps1 缺少 UTF-8 BOM" >&2
    exit 1
fi
echo "[PASS] watch_quotes.ps1 BOM 正常"

echo "[2/3] Python 语法与核心逻辑自测（离线）"
"$PY" -m py_compile "$ROOT/quotes_core.py" "$ROOT/watch_quotes.py" || exit 1
(cd "$ROOT" && "$PY" - <<'PYEOF'
import quotes_core as qc
import watch_quotes as wq

# secid <-> 新浪代码
assert qc.secid_to_sina_code('1.600519') == 'sh600519'
assert qc.secid_to_sina_code('1.000001') == 's_sh000001'
assert qc.secid_to_sina_code('0.399001') == 's_sz399001'
assert qc.secid_to_sina_code('0.300750') == 'sz300750'

# 新浪个股解析
sample = 'var hq_str_sh600519="贵州茅台,1700.00,1690.00,1705.50,1710.00,1688.00,1705.00,1706.00,1234567,2100000000,100,1705.40,200,1705.30,300,1705.20,400,1705.10,500,1705.00,600,1706.10,700,1706.20,800,1706.30,900,1706.40,1000,1706.50,2026-12-15,15:00:00,00,";'
rows = qc.parse_sina_quote_response(sample)
assert len(rows) == 1 and rows[0][qc.F_CODE] == '600519', rows
assert rows[0][qc.F_PRICE] == '1705.50' and rows[0][qc.F_PREV_CLOSE] == '1690.00'
assert rows[0][qc.F_MARKET] == '1'

# 新浪指数解析
sample_idx = 'var hq_str_s_sh000001="上证指数,3627.56,-5.02,-0.14,123456,789012345";'
rows = qc.parse_sina_quote_response(sample_idx)
assert len(rows) == 1 and rows[0][qc.F_PRICE] == '3627.56', rows

# 新浪盘口解析（五档）
depth = qc.parse_sina_depth_response(sample, 'sh600519', '贵州茅台')
assert depth['name'] == '贵州茅台' and depth['code'] == '600519'
assert depth['bids'][0] == (1705.40, 1) and depth['asks'][0] == (1706.10, 6)
assert depth['volume'] == 12345 and depth['prev_close'] == 1690.00

# 涨跌停比例
assert qc._limit_ratio_for_code('600519') == 0.10
assert qc._limit_ratio_for_code('688981') == 0.20
assert qc._limit_ratio_for_code('300750') == 0.20
assert qc._limit_ratio_for_code('002598', 'ST章鼓') == 0.05
assert qc._limit_ratio_for_code('899050') == 0.30

# 封板金额：涨停时取买一价量
d = {'price': 100.0, 'prev_close': 100.0 / 1.1, 'name': '测试', 'code': '600001',
     'bids': [(100.0, 50)], 'asks': [(100.01, 10)]}
label, amount = wq._calc_seal_amount(d)
assert label == '封板' and abs(amount - 100.0 * 50 * 100) < 1e-6, (label, amount)

# 排序：缺失值固定排最后
rows = [{qc.F_PCT_CHG: '1.0'}, {qc.F_PCT_CHG: '-'}, {qc.F_PCT_CHG: '3.0'}]
sorted_rows = wq.get_sorted_rows(rows, {'c': 1, 'v': 0})
assert sorted_rows[0][qc.F_PCT_CHG] == '3.0' and sorted_rows[-1][qc.F_PCT_CHG] == '-'

# 均线格式行
hdr, vals = wq.format_ma_lines({'ma5': 10.0, 'ma250': 9.0}, 2)
assert '5日' in hdr and '10.00' in vals and '250日' in hdr

# 三市总额行
line = qc.build_market_total_line({'total_yi': 13606.41, 'ratio': 0.86}, stealth=True, table_width=64)
assert line and '13606.41 / 0.86' in line
assert qc.build_market_total_line(None) is None

print('[PASS] 核心逻辑自测通过')
PYEOF
) || exit 1

echo "[3/3] 真实行情 --once"
"$PY" "$ROOT/watch_quotes.py" --once || exit 1

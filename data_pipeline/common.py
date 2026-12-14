"""
Deep-Risk-OPP — 数据管道共享层 (P1-2 合并 gor_daily/weekly_data_pull)
数据源: FRED + akshare + yfinance + Web备用
"""
import json, os, datetime, sys, re
import urllib.request, ssl
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))


def now_bj_str():
    return datetime.datetime.now(BJ_TZ).strftime('%Y-%m-%d %H:%M')
DATA_DIR = BASE_DIR / "看板日志" / "data"
LOG_FILE = BASE_DIR / "看板日志" / "data" / "update_log.txt"

_fred = None

def log(msg):
    """带时间戳的日志输出（兼容Windows GBK控制台）"""
    ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f"[{ts}] {msg}"
    try:
        print(line)
    except UnicodeEncodeError:
        safe = line.encode('ascii', errors='replace').decode('ascii')
        print(safe)
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except:
        pass


def _init_fred():
    """Lazy-init FRED client from .env"""
    global _fred
    if _fred is not None:
        return _fred
    try:
        from fredapi import Fred
        from dotenv import load_dotenv
        load_dotenv(BASE_DIR / '.env')
        api_key = os.getenv('FRED_API_KEY')
        if api_key:
            _fred = Fred(api_key=api_key)
            log("  FRED: connected")
        else:
            _fred = False
            log("  FRED: API key not found (set FRED_API_KEY in .env)")
    except ImportError:
        _fred = False
        log("  FRED: pip install fredapi python-dotenv")
    except Exception as e:
        _fred = False
        log(f"  FRED init ERROR: {e}")
    return _fred


def fred_get(series_id):
    """Fetch latest value from FRED series. Returns float or None."""
    fred = _init_fred()
    if not fred:
        return None
    try:
        series = fred.get_series(series_id)
        val = float(series.dropna().iloc[-1])
        return val
    except Exception as e:
        log(f"  FRED {series_id}: {e}")
        return None


def fred_get_last(series_id):
    """Latest FRED observation + its date. Returns (value, 'YYYY-MM-DD') or (None, None)."""
    fred = _init_fred()
    if not fred:
        return None, None
    try:
        series = fred.get_series(series_id).dropna()
        if series.empty:
            return None, None
        return float(series.iloc[-1]), series.index[-1].strftime("%Y-%m-%d")
    except Exception as e:
        log(f"  FRED {series_id}: {e}")
        return None, None


BRENT_SOURCE_LABELS = {
    "yahoo": "Yahoo BZ=F",
    "tencent": "腾讯 BZ",
    "fred-spot": "EIA Brent 现货 (FRED, 滞后)",
    "akshare": "akshare B00Y",
    "estimated": "WTI×1.06 合成",
}


def fetch_brent_price(wti=None):
    """Brent front-month price, real sources first.

    Chain: Yahoo BZ=F -> Tencent hf_BZ -> EIA spot via FRED (lagged)
           -> akshare B00Y -> WTI×1.06 (explicit synthetic last resort).

    Returns (price, source, asof).  Source is persisted in gor_latest.json so the
    card never silently presents a synthetic Brent as a real quote.
    """
    try:
        from data_pipeline.quotes import _yahoo
        q = _yahoo("BZ=F")
        return round(float(q["price"]), 2), "yahoo", q.get("time")
    except Exception as e:
        log(f"  Brent Yahoo failed: {e}")

    try:
        from data_pipeline.quotes import _tencent
        q = _tencent("hf_BZ")
        return round(float(q["price"]), 2), "tencent", q.get("time")
    except Exception as e:
        log(f"  Brent Tencent failed: {e}")

    # EIA Brent spot (DCOILBRENTEU) — real, but typically 1–3 days lagged.
    val, asof = fred_get_last("DCOILBRENTEU")
    if val is not None:
        return round(float(val), 2), "fred-spot", asof

    try:
        import akshare as ak
        df = ak.futures_global_hist_em(symbol="B00Y")
        last = df.tail(1).iloc[0]
        asof = str(last.iloc[0]) if len(last) else None
        return round(float(last.iloc[3]), 2), "akshare", asof
    except Exception as e:
        log(f"  Brent akshare failed: {e}")

    if wti:
        return round(float(wti) * 1.06, 2), "estimated", None
    return None, None, None


def fetch_all():
    """拉取所有市场数据"""
    import akshare as ak
    data = {}
    ssl._create_default_https_context = ssl._create_unverified_context

    # 1. 黄金期货 (GC) — akshare
    try:
        df = ak.futures_foreign_hist(symbol='GC')
        last = df.tail(1).iloc[0]
        data['gold'] = round(float(last['close']), 2)
        data['_q_gold'] = 'akshare GC'
        log(f"  Gold: ${data['gold']}/oz")
    except Exception as e:
        log(f"  Gold ERROR: {e}"); data['gold'] = None

    # 2. WTI原油 (CL) — akshare
    try:
        df = ak.futures_foreign_hist(symbol='CL')
        last = df.tail(1).iloc[0]
        data['wti'] = round(float(last['close']), 2)
        data['_q_wti'] = 'akshare CL'
        log(f"  WTI: ${data['wti']}/bbl")
    except Exception as e:
        log(f"  WTI ERROR: {e}"); data['wti'] = None

    # 3. 布伦特原油 — real feed chain (Yahoo -> Tencent -> EIA/FRED -> akshare -> synthetic)
    brent, brent_src, brent_asof = fetch_brent_price(data.get('wti'))
    data['brent'] = brent
    data['_q_brent'] = brent_src
    data['_brent_time'] = brent_asof
    if brent_src == 'estimated':
        log(f"  Brent: ${brent}/bbl (WTI*1.06 — SYNTHETIC)")
    elif brent:
        extra = f", asof {brent_asof}" if brent_asof else ""
        log(f"  Brent: ${brent}/bbl ({brent_src}{extra})")

    # 4. COMEX铜 (HG) — akshare
    try:
        df = ak.futures_foreign_hist(symbol='HG')
        last = df.tail(1).iloc[0]
        data['copper'] = round(float(last['close']) / 100, 4)
        data['_q_copper'] = 'akshare HG'
        log(f"  Copper: ${data['copper']}/lb")
    except Exception as e:
        log(f"  Copper ERROR: {e}"); data['copper'] = None

    # 5. 10Y美债 — FRED primary, akshare fallback
    us10y = fred_get('DGS10')
    if us10y:
        data['us10y'] = round(us10y, 2)
        data['_q_us10y'] = 'FRED'
        log(f"  10Y: {data['us10y']}% (FRED)")
    else:
        # Fallback: akshare
        try:
            df = ak.bond_zh_us_rate()
            col_name = None
            for c in df.columns:
                if '美国国债收益率10年' in c or ('10' in c and '美国' in c):
                    col_name = c; break
            if col_name is None:
                col_name = '美国国债收益率10年'
            valid = df[df[col_name].notna()]
            if len(valid) > 0:
                last = valid.tail(1).iloc[0]
                data['us10y'] = round(float(last[col_name]), 2)
                data['_q_us10y'] = 'akshare'
                log(f"  10Y: {data['us10y']}% (akshare fallback)")
            else:
                raise ValueError("No valid data")
        except Exception as e:
            log(f"  10Y ERROR: {e}"); data['us10y'] = None

    # 6. DXY — yfinance primary (matches ICE DXY), web fallback
    try:
        import yfinance as yf
        ticker = yf.Ticker("DX-Y.NYB")
        hist = ticker.history(period="5d")
        if len(hist) > 0:
            data['dxy'] = round(float(hist['Close'].iloc[-1]), 2)
            data['_q_dxy'] = 'yfinance'
            log(f"  DXY: {data['dxy']} (yfinance)")
        else:
            raise ValueError("No yfinance data")
    except:
        try:
            url = 'https://tradingeconomics.com/united-states/currency'
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            resp = urllib.request.urlopen(req, timeout=15)
            html = resp.read().decode('utf-8', errors='ignore')
            m = re.search(r'DXY.*?exchange rate.*?(\d{2,3}\.\d{2})', html)
            data['dxy'] = float(m.group(1)) if m else None
            if data['dxy'] is not None:
                data['_q_dxy'] = 'web'
            log(f"  DXY: {data['dxy']} (web fallback)")
        except Exception as e:
            log(f"  DXY ERROR: {e}"); data['dxy'] = None

    # 7. VIX — CBOE delayed quote primary; TradingView/CBOE web/FRED fallback
    data['vix'] = None
    try:
        from data_pipeline.quotes import _cboe_vix
        q = _cboe_vix()
        data['vix'] = round(float(q['price']), 2)
        data['_q_vix'] = 'cboe'
        log(f"  VIX: {data['vix']} (CBOE)")
    except Exception as e:
        log(f"  VIX CBOE failed: {e}")

    if data.get('vix') is None:
        try:
            url = 'https://scanner.tradingview.com/america/scan'
            req_body = json.dumps({"symbols":{"tickers":["CBOE:VIX"]},"columns":["close"]}).encode()
            req = urllib.request.Request(url, data=req_body, headers={'Content-Type':'application/json','User-Agent':'Mozilla/5.0'})
            resp = urllib.request.urlopen(req, timeout=10)
            tv_data = json.loads(resp.read())
            if tv_data.get('data') and len(tv_data['data'])>0:
                data['vix'] = round(float(tv_data['data'][0]['d'][0]),2)
                data['_q_vix'] = 'tradingview'
                log(f"  VIX: {data['vix']} (TradingView)")
            else:
                raise ValueError("Empty")
        except Exception:
            pass

    if data.get('vix') is None:
        try:
            url = 'https://www.cboe.com/tradable-products/vix/'
            req = urllib.request.Request(url, headers={'User-Agent':'Mozilla/5.0'})
            resp = urllib.request.urlopen(req, timeout=15)
            html = resp.read().decode('utf-8',errors='ignore')
            for pat in [r'VIX Spot Price.*?(\d{1,2}\.\d{2})', r'"price":\s*(\d{1,2}\.\d{2})']:
                m = re.search(pat, html, re.DOTALL)
                if m: data['vix'] = float(m.group(1)); break
            if data.get('vix') is not None:
                data['_q_vix'] = 'cboe'
            log(f"  VIX: {data.get('vix')} (CBOE web)")
        except Exception as e2:
            log(f"  VIX CBOE web failed: {e2}")

    if data.get('vix') is None:
        vix_fred = fred_get('VIXCLS')
        if vix_fred:
            data['vix'] = round(vix_fred, 2)
            data['_q_vix'] = 'fred'
            log(f"  VIX: {data['vix']} (FRED fallback)")

    # ─── NEW: FRED-only macro indicators ───

    # 8. 30Y美债收益率
    data['us30y'] = fred_get('DGS30')
    log(f"  30Y: {data['us30y']}% (FRED)" if data['us30y'] else "  30Y: N/A")

    # 9. 联邦基金利率
    data['fed_rate'] = fred_get('DFF')
    log(f"  Fed Rate: {data['fed_rate']}% (FRED)" if data['fed_rate'] else "  Fed Rate: N/A")

    # 10. 美联储总资产（百万美元 → 万亿美元）
    walcl = fred_get('WALCL')
    if walcl:
        data['fed_balance'] = round(walcl / 1_000_000, 2)  # 转换为万亿
        log(f"  Fed BS: ${data['fed_balance']}T (FRED)")
    else:
        data['fed_balance'] = None

    # 11. M2货币供应（十亿美元 → 万亿美元）
    m2 = fred_get('M2SL')
    if m2:
        data['m2'] = round(m2 / 1_000, 2)
        log(f"  M2: ${data['m2']}T (FRED)")
    else:
        data['m2'] = None

    return data


def _apply_dynamic_hard_stop(w, gor_w, v, wti_history, alerts):
    """v2.1 动态硬止损。需求冲击触发时返回油气上限 5，否则 None。告警写入 alerts。

    回归注记（2026-09-22）：此处曾 `from run import check_dynamic_hard_stop`——P1-1 重构
    把该函数移入 modes/common.py 后，ImportError 被 except 静默吞掉，动态规则实际从未
    生效（一直走静态 $75 回退）。修复 + 回归测试见 tests/test_core.py::TestDailyPipelineWiring。
    """
    try:
        sys.path.insert(0, str(BASE_DIR))
        from modes.common import check_dynamic_hard_stop
        is_hs, hs_reason, shock_type = check_dynamic_hard_stop(
            w, gor_w, vix=v, wti_history=wti_history
        )
        if is_hs:
            alerts.append({"level": "critical", "title": f"动态硬止损触发 ({shock_type})", "detail": hs_reason})
            return 5
        if shock_type == "supply_shock":
            alerts.append({"level": "info", "title": "供给冲击 — 硬止损被覆盖", "detail": hs_reason})
        return None
    except Exception as e:
        # Fallback to legacy static rule（保持可用性，但必须留痕，不再静默）
        log(f"  Dynamic hard stop unavailable ({e!r}) — static fallback")
        if w and w < 75:
            alerts.append({"level": "critical", "title": f"WTI ${w} < $75 硬止损触发!", "detail": "油气仓位强制降至5%（静态回退）"})
            return 5
        return None


def _overlay_screener(oil_alloc, base_oil, hs_cap, screener, alerts):
    """机制筛选器 v2.3 叠加：硬止损与筛选器同为“上限”，取更紧者。

    回归注记（2026-09-22）：原实现直接以 base_oil×cap 覆盖 oil_alloc，硬止损触发后会被
    筛选器抬回（如绿→25%）。改为 min()——筛选器只能收紧、不能放宽硬止损。
    """
    if not screener or screener.get("oil_cap_factor") is None:
        return oil_alloc
    cap = screener["oil_cap_factor"]
    oil_cap_target = int(round(base_oil * cap))
    oil_final = min(oil_alloc, oil_cap_target)
    if oil_final != oil_alloc:
        detail = ("拆腿=" + ("油腿" if screener.get("s1") else "金腿/缺失")
                  + "｜恐慌=" + ("✓" if screener.get("s2") else "✗")
                  + f"（VIX {screener.get('vix')} vs 阈值 {screener.get('vix_thr')}）"
                  + f"｜油分位={screener.get('oil_pctl')}"
                  + f"。基线油气 {base_oil}% → {oil_final}%"
                  + ("（与硬止损取更紧者）" if hs_cap is not None and oil_final < oil_cap_target else "")
                  + "（详见 frameworks/01-GOR方向框架.md）")
        alerts.append({
            "level": "info",
            "title": f"机制筛选器：{screener.get('verdict')}（{screener.get('npass')}/3）→ 油气腿上限 {int(round(cap * 100))}%",
            "detail": detail,
        })
        return oil_final
    if hs_cap is not None and oil_cap_target > oil_alloc:
        alerts.append({
            "level": "info",
            "title": f"机制筛选器：{screener.get('verdict')}（{screener.get('npass')}/3）→ 上限 {int(round(cap * 100))}%，但硬止损优先",
            "detail": f"筛选器目标 {oil_cap_target}% > 硬止损上限 {oil_alloc}% → 维持 {oil_alloc}%。",
        })
    return oil_alloc


def compute_gor(data):
    """GOR计算+仓位分配"""
    g, w, b = data.get('gold'), data.get('wti'), data.get('brent')
    d, y = data.get('dxy'), data.get('us10y')
    v = data.get('vix')  # 2026-09-22 修复：原 v 未定义（动态止损调用点曾引用未定义变量）

    gor_b = round(g / b, 2) if g and b else None
    gor_w = round(g / w, 2) if g and w else None

    # GOR区间判定 — 优先Brent，失败时用WTI
    gor_use = gor_b if gor_b else gor_w
    if gor_use and gor_use >= 45:
        regime = "原油极端低估"
        base_pos, base_oil, base_gold = 70, 25, 20
    elif gor_use and gor_use >= 30:
        regime = "修复周期"
        base_pos, base_oil, base_gold = 50, 20, 15
    elif gor_use and gor_use >= 20:
        regime = "估值均衡"
        base_pos, base_oil, base_gold = 30, 10, 15
    else:
        regime = "原油泡沫"
        base_pos, base_oil, base_gold = 10, 0, 7

    # 风险修正
    dxy_corr = -10 if d and d > 99 else (10 if d and d < 98 else 0)
    yld_corr = -10 if y and y > 4.3 else (10 if y and y < 4.2 else 0)
    final_pos = max(5, min(80, base_pos + dxy_corr + yld_corr))

    # 硬规则
    oil_alloc = base_oil
    alerts = []

    # Dynamic hard stop (v2.1)
    # Load history for context
    hist_path = BASE_DIR / "wti_history.json"
    wti_history = None
    if hist_path.exists():
        try:
            with open(hist_path, 'r', encoding='utf-8') as f:
                wti_history = json.load(f)
        except Exception:
            pass

    # v2.1 动态硬止损（回归修复 2026-09-22：见 _apply_dynamic_hard_stop 注记）
    hs_cap = _apply_dynamic_hard_stop(w, gor_w, v, wti_history, alerts)
    if hs_cap is not None:
        oil_alloc = hs_cap

    if d and d > 99:
        alerts.append({"level": "warning", "title": f"DXY={d} > 99 强美元压制", "detail": "仓位-10%"})
    if y and y > 4.3:
        alerts.append({"level": "warning", "title": f"10Y={y}% > 4.3% 高利率压制", "detail": "仓位-10%"})

    # ─── 机制筛选器 v2.3（2026-09 · 延伸研究 #01/#02）—— GOR≥45 不再「触发即配油」 ───
    screener = None
    try:
        from data_pipeline.screener import load_and_compute
        screener = load_and_compute(current_gold=g, current_oil=w, current_vix=data.get('vix'))
        if regime == "原油极端低估":
            oil_alloc = _overlay_screener(oil_alloc, base_oil, hs_cap, screener, alerts)
    except Exception as e:
        log(f"  Screener skipped: {e}")

    cash = 100 - oil_alloc - base_gold - 7

    return {
        "gor_brent": gor_b, "gor_wti": gor_w, "regime": regime,
        "final_position": final_pos,
        "allocation": {"油气": oil_alloc, "黄金": base_gold, "现金": max(0, cash), "A股": 7, "铜": 0},
        "alerts": alerts,
        "screener": screener
    }


def build_data_quality(data):
    """生成数据质量报告：哪些字段缺失、哪些走了兜底源、每个字段的源。"""
    labels = {
        'gold': '黄金期货', 'wti': 'WTI原油', 'brent': '布伦特原油', 'copper': 'COMEX铜',
        'us10y': '10Y美债收益率', 'dxy': '美元指数DXY', 'vix': 'VIX恐慌指数',
        'us30y': '30Y美债收益率', 'fed_rate': '联邦基金利率',
        'fed_balance': '美联储资产负债表', 'm2': 'M2货币供应',
    }
    degraded = [lab for key, lab in labels.items() if data.get(key) is None]

    sources = {}
    for key, lab in [('_q_gold', '黄金'), ('_q_wti', 'WTI'), ('_q_brent', '布伦特'),
                     ('_q_copper', '铜'), ('_q_us10y', '10Y'), ('_q_dxy', 'DXY'),
                     ('_q_vix', 'VIX')]:
        if data.get(key):
            value = data[key]
            if key == '_q_brent':
                value = BRENT_SOURCE_LABELS.get(value, value)
            sources[lab] = value

    fallbacks = {}
    if data.get('_q_brent') in ('estimated', 'fred-spot'):
        fallbacks['布伦特'] = BRENT_SOURCE_LABELS[data['_q_brent']]
    if data.get('_q_us10y') == 'akshare':
        fallbacks['10Y'] = 'akshare'
    if data.get('_q_dxy') == 'web':
        fallbacks['DXY'] = 'web'
    if data.get('_q_vix') in ('tradingview', 'fred'):
        fallbacks['VIX'] = data['_q_vix']

    warnings = []
    if data.get('_q_brent') == 'estimated':
        warnings.append('布伦特为合成值（WTI×1.06），GOR(Brent) 仅作参考')
    elif data.get('_q_brent') == 'fred-spot':
        warnings.append('布伦特为 EIA 现货（FRED）滞后值，非盘中报价')

    ok = len(degraded) == 0 and data.get('_q_brent') != 'estimated'
    if ok and not warnings:
        note = "全部数据源正常"
    elif ok:
        note = "；".join(warnings)
    else:
        note = "部分数据源缺失或降级，相关判断可能不可靠"
    return {
        "ok": ok,
        "degraded_fields": degraded,
        "fallbacks": fallbacks,
        "sources": sources,
        "warnings": warnings,
        "note": note,
    }


def save_gor_json(data, gor):
    """保存gor_latest.json"""
    today = datetime.date.today().strftime('%Y-%m-%d')

    # 三流判定加 None 保护——数据缺失时不得输出误导性信号
    fb = data.get('fed_balance')
    dx = data.get('dxy')
    vx = data.get('vix')
    fr = data.get('fed_rate')
    total_s = ("收缩" if fb < 7.5 else "扩张") if fb is not None else "数据缺失"
    direction_s = ("向心坍缩" if dx > 99 else ("离心扩散" if dx < 98 else "中性")) if dx is not None else "数据缺失"
    speed_s = ("加速中" if vx > 20 else "放缓") if vx is not None else "数据缺失"
    warsh_s = (fr > 3.5) if fr is not None else None

    output = {
        "updated": now_bj_str(),
        "gor_brent": gor['gor_brent'], "gor_wti": gor['gor_wti'],
        "brent_source": data.get('_q_brent'),
        "brent_asof": data.get('_brent_time'),
        "regime": gor['regime'], "final_position": gor['final_position'],
        "allocation": gor['allocation'], "alerts": gor['alerts'],
        "screener": gor.get("screener"),
        "data": {
            "黄金期货": {"price": data.get('gold'), "change_pct": 0.0},
            "WTI原油": {"price": data.get('wti'), "change_pct": 0.0},
            "布伦特原油": {"price": data.get('brent'), "change_pct": 0.0},
            "美元指数DXY": {"price": data.get('dxy'), "change_pct": 0.0},
            "10Y美债收益率": {"price": data.get('us10y'), "change_pct": 0.0},
            "VIX恐慌指数": {"price": data.get('vix'), "change_pct": 0.0},
            "COMEX铜": {"price": data.get('copper'), "change_pct": 0.0}
        },
        "capital_three_flows": {
            "total": total_s,
            "direction": direction_s,
            "speed": speed_s,
            "dxy": dx, "vix": vx,
            "tenyear": data.get('us10y'), "thirtyyear": data.get('us30y'),
            "fed_balance": fb, "m2": data.get('m2'),
            "fed_rate": fr,
            "warsh_alert": warsh_s
        },
        "ashare_hedge": {"enabled": False, "position_pct": 7, "trigger": "A股<10%无需对冲"},
        "data_quality": build_data_quality(data)
    }

    gor_path = BASE_DIR / "gor_latest.json"
    with open(gor_path, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    log(f"  Saved: gor_latest.json")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path = DATA_DIR / f"{today}-gor-data.json"
    with open(log_path, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    log(f"  Saved: 看板日志/data/{today}-gor-data.json")
    return output


def save_capital_flows_json(data):
    """保存capital_flows_latest.json —— FRED实时数据驱动

    Preserve manual/aux fields from the existing file so a pipeline refresh
    does not wipe out fields that FRED does not provide (2Y/5Y, HY/CCC,
    ECB/BOJ/PBOC, SPR, notes, etc.). Stale hardcoded text is no longer written.
    """
    today = datetime.date.today().strftime('%Y-%m-%d')
    cf_path = BASE_DIR / "capital_flows_latest.json"
    prev = {}
    try:
        if cf_path.exists():
            prev = json.load(open(cf_path, encoding='utf-8'))
    except Exception:
        prev = {}

    prev_bonds = prev.get('bonds') or {}
    prev_macro = prev.get('macro_fred') or {}
    prev_cb = prev.get('central_banks') or {}
    prev_fed = prev_cb.get('fed') or {}

    dxy_val = data.get('dxy')
    vix_val = data.get('vix')
    fed_bs = data.get('fed_balance')
    m2_val = data.get('m2')
    fed_rate = data.get('fed_rate')
    us30y = data.get('us30y')
    us10y = data.get('us10y')

    # FRED cross-checks / new fields (fall back to the existing file)
    us2y = fred_get('DGS2')
    us5y = fred_get('DGS5')
    t10y2y = fred_get('T10Y2Y')
    hy = fred_get('BAMLH0A0HYM2')
    ccc = fred_get('BAMLH0A3HYC')

    # Fed trend: compare with the previous file instead of a hardcoded rule
    prev_bs = prev_macro.get('fed_balance_trillion')
    if fed_bs:
        fed_bs_str = f"${fed_bs:.2f}万亿"
        if isinstance(prev_bs, (int, float)):
            delta_b = (fed_bs - prev_bs) * 1000
            if delta_b > 5:
                fed_trend = f"QT停滞/小幅回升（较上次 +${delta_b:.0f}B）"
            elif delta_b < -5:
                fed_trend = f"QT收缩中（较上次 −${abs(delta_b):.0f}B）"
            else:
                fed_trend = "QT平稳（资产负债表基本不变）"
        else:
            fed_trend = "QT停滞" if fed_bs < 7.5 else "扩表中"
    else:
        fed_bs_str = prev_fed.get('balance_sheet', "$6.8万亿（沿用）")
        fed_trend = prev_fed.get('trend', "待更新")

    if fed_rate:
        fed_rate_str = f"{fed_rate:.2f}%"
    else:
        fed_rate_str = prev_fed.get('rate', "待更新")

    # DXY signal
    if dxy_val and dxy_val > 101:
        dxy_signal = f"DXY={dxy_val:.1f}>101=向心坍缩加速"
    elif dxy_val and dxy_val > 99:
        dxy_signal = f"DXY={dxy_val:.1f}>99=向心坍缩区间"
    else:
        dxy_signal = f"DXY={dxy_val:.1f}" if dxy_val else prev.get('currency_flows', {}).get('dxy_signal', "N/A")

    # Yield curve: 30Y-10Y and 10Y-2Y
    spread = round(us30y - us10y, 2) if (us30y and us10y) else prev_bonds.get('spread_30y_10y')
    if t10y2y is not None:
        spread_2s10s = round(t10y2y, 2)
    elif us2y is not None and us10y is not None:
        spread_2s10s = round(us10y - us2y, 2)
    else:
        spread_2s10s = prev_bonds.get('spread_10y_2y')
    parts = []
    if spread_2s10s is not None:
        parts.append(f"2s10s {spread_2s10s * 100:.0f}bp")
    if spread is not None:
        parts.append(f"30s10s {spread * 100:.0f}bp")
    if spread_2s10s is not None and spread_2s10s < 0.25:
        yc_label = "平坦化"
    elif spread is not None and spread > 0:
        yc_label = "陡峭化"
    else:
        yc_label = "倒挂"
    yc_status = yc_label + ("（" + "；".join(parts) + "）" if parts else "")

    # FX + net interest (for live charts)
    net_int = fred_get('A091RC1Q027SBEA')
    fx_prev = prev.get('fx_rates') or {}
    fx_rates = {
        "usdjpy": fred_get('DEXJPUS') or fx_prev.get('usdjpy'),
        "usdkrw": fred_get('DEXKOUS') or fx_prev.get('usdkrw'),
        "usdcnh": fred_get('DEXCHUS') or fx_prev.get('usdcnh'),
        "usdeur": fred_get('DEXUSEU') or fx_prev.get('usdeur'),
    }

    # Seesaw
    credit_txt = (f"HY {hy * 100:.0f}bp / CCC {ccc * 100:,.0f}bp：未破 400/1,500"
                  if (hy and ccc) else prev_bonds.get('seesaw', {}).get('credit_spread_warning', "正常"))
    seesaw = {
        "treasury_vs_stocks": "美股波动→资金涌入国债（避险）" if (vix_val and vix_val > 18) else "正常",
        "treasury_vs_gold": "国债与黄金同向回落·现金为王信号增强" if (us10y and us10y > 4.3) else "正常",
        "credit_spread_warning": credit_txt,
    }

    # Preserve central-bank blocks the pipeline does not fetch
    def _cb(name):
        old = prev_cb.get(name) or {}
        return {
            "balance_sheet": old.get("balance_sheet", "待更新"),
            "trend": old.get("trend", "待更新"),
            "rate": old.get("rate", "待更新"),
            "gold_reserves": old.get("gold_reserves", "待更新"),
        }

    gold_prev = prev.get('gold_flows') or {}
    oil_prev = prev.get('oil_flows') or {}
    comm_prev = prev.get('commodity_index') or {}

    output = {
        "updated": now_bj_str(),
        "week_of": today,
        "data_source": "FRED (DGS10/DGS30/DGS5/DGS2/T10Y2Y/DTWEXBGS/VIXCLS/DFF/WALCL/M2SL/BAMLH0A0HYM2/BAMLH0A3HYC/DEX*/A091RC1Q027SBEA) + akshare (commodities)",
        "bonds": {
            "us_10y": us10y,
            "us_30y": us30y,
            "us_5y": us5y if us5y is not None else prev_bonds.get('us_5y'),
            "us_2y": us2y if us2y is not None else prev_bonds.get('us_2y'),
            "spread_30y_10y": spread,
            "spread_10y_2y": spread_2s10s,
            "yield_curve": yc_status,
            "seesaw": seesaw,
        },
        "central_banks": {
            "fed": {
                "balance_sheet": fed_bs_str,
                "trend": fed_trend,
                "rate": fed_rate_str,
                "next_meeting": prev_fed.get('next_meeting', "待确认"),
                "gold_reserves": prev_fed.get('gold_reserves', "8,133吨"),
            },
            "ecb": _cb("ecb"),
            "boj": _cb("boj"),
            "pboc": _cb("pboc"),
        },
        "macro_fred": {
            "fed_balance_trillion": fed_bs if fed_bs is not None else prev_macro.get('fed_balance_trillion'),
            "m2_trillion": m2_val if m2_val is not None else prev_macro.get('m2_trillion'),
            "fed_rate_pct": fed_rate if fed_rate is not None else prev_macro.get('fed_rate_pct'),
            "dgs30_pct": us30y if us30y is not None else prev_macro.get('dgs30_pct'),
            "net_interest_trillion": round(net_int / 1000, 2) if net_int else prev_macro.get('net_interest_trillion'),
        },
        "gold_flows": gold_prev if gold_prev else {"central_bank_purchases": {"trend": "待更新"}, "etf_flows": {"trend": "待更新"}},
        "oil_flows": {
            "wti_price": data.get('wti') if data.get('wti') is not None else oil_prev.get('wti_price'),
            "spr_level": oil_prev.get('spr_level', "待更新"),
            "producer_discipline": oil_prev.get('producer_discipline', "待更新"),
        },
        "commodity_index": comm_prev if comm_prev else {"trend": "待更新"},
        "fx_rates": {k: (round(v, 3) if isinstance(v, (int, float)) else v) for k, v in fx_rates.items()},
        "currency_flows": {
            "dxy_signal": dxy_signal,
            "dxy": dxy_val if dxy_val is not None else prev.get('currency_flows', {}).get('dxy'),
        },
    }
    if prev.get('notes'):
        output['notes'] = prev['notes']

    with open(cf_path, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    log(f"  Saved: capital_flows_latest.json")
    return output


def update_html_data_blocks(gor_output, cf_output):
    """将最新JSON数据注入三个HTML看板的数据块中"""

    gor_block = 'window.__GOR_DATA__ = ' + json.dumps(gor_output, ensure_ascii=False, indent=2) + ';'
    cf_block = 'window.__CAPITAL_FLOWS__ = ' + json.dumps(cf_output, ensure_ascii=False, indent=2) + ';'

    gor_files = ['📊 投资决策看板.html', '🛡️ 对冲作战手册.html']
    cf_files = ['🌊 资本三流观测站.html']

    for fname in gor_files:
        path = BASE_DIR / fname
        if not path.exists(): continue
        with open(path, 'r', encoding='utf-8') as f:
            html = f.read()
        start_idx = html.find('window.__GOR_DATA__ = {')
        if start_idx == -1: continue
        depth = 0; end_idx = start_idx
        for i in range(start_idx, len(html)):
            if html[i] == '{': depth += 1
            elif html[i] == '}':
                depth -= 1
                if depth == 0: end_idx = i + 2; break
        if end_idx > start_idx:
            html = html[:start_idx] + gor_block + html[end_idx:]
            with open(path, 'w', encoding='utf-8') as f: f.write(html)
            log(f"  Updated GOR block: {fname}")

    for fname in cf_files:
        path = BASE_DIR / fname
        if not path.exists(): continue
        with open(path, 'r', encoding='utf-8') as f:
            html = f.read()
        start_idx = html.find('window.__CAPITAL_FLOWS__ = {')
        if start_idx == -1: continue
        depth = 0; end_idx = start_idx
        for i in range(start_idx, len(html)):
            if html[i] == '{': depth += 1
            elif html[i] == '}':
                depth -= 1
                if depth == 0: end_idx = i + 2; break
        if end_idx > start_idx:
            html = html[:start_idx] + cf_block + html[end_idx:]
            with open(path, 'w', encoding='utf-8') as f: f.write(html)
            log(f"  Updated CF block: {fname}")


def generate_weekly_content(gor_output):
    """根据最新数据生成HTML文本内容（本周新闻、金转油逻辑等）"""
    d = gor_output['data']
    a = gor_output['allocation']
    ctf = gor_output['capital_three_flows']
    gb = gor_output['gor_brent']
    gw = gor_output['gor_wti']
    gold = d['黄金期货']['price']
    wti = d['WTI原油']['price']
    brent = d['布伦特原油']['price']
    vix = d['VIX恐慌指数']['price']
    dxy_val = d['美元指数DXY']['price']
    us10y = d['10Y美债收益率']['price']

    week_label = datetime.date.today().strftime('%Y年%m月第') + str((datetime.date.today().day - 1) // 7 + 1) + '周'
    today_str = datetime.date.today().strftime('%m月%d日')

    wti_below = wti < 75
    vix_below = vix < 17
    gor_extreme = gw >= 60 if gw else False

    content = f'''<div class="card" style="margin-bottom:24px;padding:28px 32px;background:linear-gradient(135deg,rgba(240,96,48,.04),rgba(232,180,28,.04));border-color:rgba(240,96,48,.2)">
  <div style="font-size:12px;font-weight:700;color:var(--oil);text-transform:uppercase;letter-spacing:2px;margin-bottom:8px">📡 本周资本三流观察 · {week_label}（数据截至{today_str}）{"⚠️ GOR破60！" if gor_extreme else ""}{"⚠️ WTI<$75硬止损！" if wti_below else ""}{"✅ VIX<17 Straddle窗口！" if vix_below else ""}</div>
  <div style="font-size:16px;color:var(--tx);line-height:1.9">
    <p><b style="color:var(--rd)">{'🔴🔴 GOR(WTI)=' + str(gw) + ' 突破历史极值！' if gor_extreme else '🔴 GOR在高位运行'}</b>黄金${gold:.0f}/oz，WTI ${wti:.2f}/bbl。{"GOR(WTI)突破60——1986年以来首次。金涨油跌使极端程度进一步加剧。" if gor_extreme else ""} 均值回归方向明确但时机高度不确定——伊朗和平协议+OPEC+减产博弈使油价失去方向。{"WTI已连续2周+低于$75硬止损线——油气仓位强制维持5%。" if wti_below else ""}</p>
    <p style="margin-top:8px"><b style="color:{'var(--rd)' if wti_below else 'var(--gold)'}">{'🔴 WTI在$68-70区间挣扎' if wti_below else '🟡 油价运行中'}</b>{"美伊临时和平备忘录持续生效——阿联酋出口恢复至战前85%，伊朗获60天豁免期出口石油。OPEC+维持减产但效果被伊朗增量抵消。Cushing库存处于临界水平但市场更关注伊朗供应回归。$68-70区间可能接近底部。" if wti_below else "油价运行正常。"}</p>
    <p style="margin-top:8px"><b style="color:var(--gold)">{'🟡 黄金运行中' if not gor_extreme else '🟡 黄金V型反弹'}</b>{"金价从近期低点反弹，央行购金锁死下跌空间（Q1净购244吨·PBoC连续19月增持·45%央行计划增持）。黄金底仓20%锁死不动。高盛目标$5,400/oz。"}</p>
    <p style="margin-top:8px"><b style="color:var(--gn)">{'✅ VIX=' + str(vix) + ' < 17——SPY Straddle建仓窗口！' if vix_below else '🟡 VIX=' + str(vix) + ' 偏高等待'}</b>{"低波动率时买入Straddle=典型的凸性交易。WTI<$75+Warsh FOMC+明斯基9月=三重不确定→波动率终将扩张。成本降至组合2-3%。" if vix_below else "等待VIX回落<17或突破25后采取对应策略。"}</p>
    <p style="margin-top:8px"><b style="color:var(--bl)">🔵 DXY={dxy_val}·10Y={us10y}%·FOMC临近</b>DXY{"维持>99向心坍缩区间" if dxy_val > 99 else "回落至98以下"}。10Y在{us10y}%{"高位压制" if us10y > 4.3 else "正常区间"}。Warsh 7月FOMC(7/15-16)临近——市场聚焦9月加息信号。全球央行利率分化：欧美日加息、中国降息。</p>
    <p style="margin-top:8px"><b style="color:var(--pp)">🟣 三流综合判定：</b>总量收缩+方向向心+流速{"放缓" if vix < 18 else "加速"}。当前配置：油气{a['油气']}%+黄金{a['黄金']}%+现金{a['现金']}%。{"<b>GOR突破60=历史级极端。纪律优先：WTI<$75→油气≤5%。等WTI回$75上方重新激活。</b>" if wti_below else ""}</p>
  </div>
</div>'''
    return content


def generate_alerts(gor_output):
    """检查熔断器触发条件，写入ALERT.md"""
    data = gor_output['data']
    alloc = gor_output['allocation']
    wti = data.get('WTI原油', {}).get('price')
    vix = data.get('VIX恐慌指数', {}).get('price')
    dxy = data.get('美元指数DXY', {}).get('price')
    us10y = data.get('10Y美债收益率', {}).get('price')

    alerts = []
    today = datetime.date.today().strftime('%Y-%m-%d')

    if wti and wti < 75:
        alerts.append(("🔴 CRITICAL", f"WTI ${wti:.2f} < $75 — Hard stop active. Oil forced ≤ 5%."))
    if wti and wti < 70:
        alerts.append(("🔴🔴 BREAKER", f"WTI ${wti:.2f} < $70 — Circuit breaker escalation. Check liquidity."))
    if vix and vix > 25:
        alerts.append(("🔴 CRITICAL", f"VIX {vix:.2f} > 25 — Vol explosion. Risk positions -50%."))
    if vix and vix > 20:
        alerts.append(("🟠 WARNING", f"VIX {vix:.2f} > 20 — Elevated volatility. Tighten stops."))
    if us10y and us10y > 4.5:
        alerts.append(("🟠 WARNING", f"10Y {us10y:.2f}% > 4.5% — Rate pressure escalating."))
    if dxy and dxy > 101:
        alerts.append(("🟠 WARNING", f"DXY {dxy:.2f} > 101 — Centripetal collapse accelerating."))
    if vix and vix < 17:
        alerts.append(("🟢 OPPORTUNITY", f"VIX {vix:.2f} < 17 — SPY Straddle window. Cost = 2-3% of portfolio."))

    if alerts:
        alert_path = BASE_DIR / "看板日志" / "data" / f"ALERT_{today}.md"
        lines = [f"# 🚨 Deep-Risk-OPP Alert · {today}", ""]
        lines.append(f"GOR(WTI)={gor_output['gor_wti']} | GOR(Brent)={gor_output['gor_brent']}")
        lines.append(f"Oil={alloc['油气']}% | Gold={alloc['黄金']}% | Cash={alloc['现金']}%")
        lines.append("")
        for level, msg in alerts:
            lines.append(f"- {level}: {msg}")
        lines.append("")
        lines.append("---")
        lines.append("*Auto-generated by gor_daily.py. Research framework, not investment advice.*")
        with open(alert_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines))
        log(f"  ALERT: {len(alerts)} triggers written to {alert_path.name}")
    return alerts


def redraw_gor_chart():
    """Re-render GOR snapshot chart after data pull. (P2: 委托统一图表入口)"""
    try:
        from data_pipeline.charts import snapshot_chart
        snapshot_chart()
    except Exception as e:
        log(f"  CHART error: {e}")
def update_wti_history(gor_output):
    """Append today's data to rolling 60-day WTI history for dynamic hard stop."""
    today = datetime.date.today().strftime('%Y-%m-%d')
    hist_path = BASE_DIR / "wti_history.json"

    # Load existing history
    history = []
    if hist_path.exists():
        try:
            with open(hist_path, 'r', encoding='utf-8') as f:
                history = json.load(f)
        except Exception:
            history = []

    # Check if today already exists (avoid duplicates)
    for entry in history:
        if entry.get("date") == today:
            log(f"  WTI history: today already recorded, skipping")
            return history

    # Append today's data
    wti = gor_output['data']['WTI原油']['price']
    gold = gor_output['data']['黄金期货']['price']
    vix = gor_output['data']['VIX恐慌指数']['price']
    gor_w = gor_output['gor_wti']
    gor_b = gor_output['gor_brent']

    history.append({
        "date": today,
        "wti": wti,
        "gold": gold,
        "vix": vix,
        "gor_wti": gor_w,
        "gor_brent": gor_b,
    })

    # Keep only last 90 days (60 for SMA buffer)
    if len(history) > 90:
        history = history[-90:]

    with open(hist_path, 'w', encoding='utf-8') as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    log(f"  WTI history: {len(history)} days recorded ({history[0]['date']} → {today})")
    return history

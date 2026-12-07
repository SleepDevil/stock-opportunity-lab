from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dt_time
import json
import math
import os
from pathlib import Path
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

from app.config import AppConfig
from app.services.notifications import send_feishu_tip
from app.services.stock_quotes import (
    SHANGHAI_TZ,
    eastmoney_quote_row,
    fetch_tencent_raw_quotes,
    optional_number,
    parse_tencent_quote_lines,
    read_json_response,
    read_json_with_curl,
)

# 仅对白名单内用户开启盘中实时卖出信号飞书私信推送。
# 支持配置邮箱前缀（如 sunfangjie.sidemercy）或完整邮箱；也支持通过环境变量 STOCK_LAB_SELL_ALERT_WHITELIST 追加。
DEFAULT_SELL_ALERT_WHITELIST: tuple[str, ...] = ("sunfangjie.sidemercy",)

BENCHMARK_CACHE_SECONDS = 15.0
DAILY_CONTEXT_CACHE_MAX_SIZE = 128
MARKET_CSI1000_SECID = "1.000852"
BENCHMARK_SECIDS: dict[str, tuple[str, str]] = {
    "000852": (MARKET_CSI1000_SECID, "中证1000"),
    "562500": ("1.562500", "机器人ETF"),
    "512480": ("1.512480", "半导体ETF"),
}

_BENCHMARK_CACHE: tuple[float, dict[str, dict[str, Any]]] | None = None
_BENCHMARK_CACHE_LOCK = threading.Lock()
_DAILY_CONTEXT_CACHE: dict[tuple[str, str], dict[str, float | bool]] = {}
_DAILY_CONTEXT_LOCK = threading.Lock()
_SENT_SIGNALS_LOCK = threading.Lock()
_SENT_SIGNALS_MEM: set[tuple[str, str, str, str]] = set()
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_USERS: set[str] = set()


@dataclass(frozen=True)
class StockSellProfile:
    """单只股票的盘中卖出策略画像配置。"""

    code: str
    name: str
    archetype: str  # "theme_momentum" | "institutional_trend" | "general"
    sector_code: str
    sector_name: str
    hard_stop_price: float | None = None


@dataclass(frozen=True)
class SellSignalDecision:
    """盘中实时卖出信号判定结果。"""

    code: str
    name: str
    signal_key: str
    scenario_title: str
    action_label: str
    reason: str
    price: float
    vwap: float | None
    high: float | None
    pct_change: float | None
    pullback_from_high_pct: float | None
    sector_name: str
    sector_pct_change: float | None
    market_pct_change: float | None
    forbid_buyback: bool


# 基于 260 日多因子归因与 64 日 15 分钟实盘回测固化的重点监控标的画像。
STOCK_SELL_PROFILES: dict[str, StockSellProfile] = {
    "605488": StockSellProfile(
        code="605488",
        name="福莱新材",
        archetype="theme_momentum",
        sector_code="562500",
        sector_name="机器人ETF",
        hard_stop_price=44.00,
    ),
    "001309": StockSellProfile(
        code="001309",
        name="德明利",
        archetype="institutional_trend",
        sector_code="512480",
        sector_name="半导体ETF",
        hard_stop_price=176.50,
    ),
}


def configured_sell_alert_whitelist() -> set[str]:
    """返回合并默认常量与环境变量后的卖出提醒白名单集合（全小写）。"""
    entries = {item.strip().lower() for item in DEFAULT_SELL_ALERT_WHITELIST if item.strip()}
    env_raw = os.getenv("STOCK_LAB_SELL_ALERT_WHITELIST", "")
    for item in env_raw.split(","):
        cleaned = item.strip().lower()
        if cleaned:
            entries.add(cleaned)
    return entries


def is_sell_alert_whitelisted(user_email: str | None) -> bool:
    """判断给定用户邮箱是否命中盘中卖出提醒白名单（支持完整邮箱或 @ 前缀匹配）。"""
    cleaned = (user_email or "").strip().lower()
    if not cleaned:
        return False
    whitelist = configured_sell_alert_whitelist()
    if cleaned in whitelist:
        return True
    prefix = cleaned.split("@", 1)[0].strip()
    return bool(prefix and prefix in whitelist)


def resolve_stock_profile(code: str, name: str = "") -> StockSellProfile:
    """按股票代码返回专属画像；未单独配置的自选股回退为中证1000通用画像。"""
    normalized = str(code).strip().zfill(6)
    profile = STOCK_SELL_PROFILES.get(normalized)
    if profile is not None:
        return profile
    return StockSellProfile(
        code=normalized,
        name=name or normalized,
        archetype="general",
        sector_code="000852",
        sector_name="中证1000",
        hard_stop_price=None,
    )


def is_continuous_trading_time(now: datetime) -> bool:
    """判断当前时间是否处于 A 股连续竞价交易时段（工作日 09:30-11:30、13:00-15:00）。"""
    local_now = now.astimezone(SHANGHAI_TZ) if now.tzinfo else now.replace(tzinfo=SHANGHAI_TZ)
    if local_now.weekday() >= 5:
        return False
    current = local_now.time()
    return (dt_time(9, 30) <= current <= dt_time(11, 30)) or (dt_time(13, 0) <= current <= dt_time(15, 0))


def is_intraday_vwap_signal_window(now: datetime) -> bool:
    """判断是否处于冲高回落破均价线有效判定窗口（09:45-11:30、13:00-14:45，避开开盘前15分钟毛刺）。"""
    local_now = now.astimezone(SHANGHAI_TZ) if now.tzinfo else now.replace(tzinfo=SHANGHAI_TZ)
    if local_now.weekday() >= 5:
        return False
    current = local_now.time()
    return (dt_time(9, 45) <= current <= dt_time(11, 30)) or (dt_time(13, 0) <= current <= dt_time(14, 45))


def estimate_intraday_vwap(quote: dict[str, Any]) -> float | None:
    """基于实时报价中的成交额（元）与成交量（手）计算当日实时分时均价线 VWAP。"""
    explicit = optional_number(quote.get("vwap")) or optional_number(quote.get("average"))
    if explicit is not None and explicit > 0:
        return explicit
    amount = optional_number(quote.get("amount"))
    volume_lots = optional_number(quote.get("volume"))
    if amount is None or volume_lots is None or amount <= 0 or volume_lots <= 0:
        return None
    vwap = amount / (volume_lots * 100.0)
    price = optional_number(quote.get("price"))
    # 校验单位一致性，避免异常数据导致数量级偏差。
    if price is not None and price > 0 and not (0.5 * price <= vwap <= 1.5 * price):
        return None
    return round(vwap, 4)


def compute_daily_context_from_klines(klines: list[list[Any]], trade_date: str) -> dict[str, float | bool] | None:
    """严格使用 trade_date 之前（T-1 及更早）的历史日线计算昨日涨跌、量比与均线状态。"""
    target_iso = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:8]}" if len(trade_date) == 8 else trade_date
    historical = [row for row in klines if len(row) >= 6 and str(row[0]) < target_iso]
    if len(historical) < 10:
        return None

    closes = [float(row[2]) for row in historical]
    vols = [float(row[5]) for row in historical]
    prev_c = closes[-1]
    prev_prev_c = closes[-2]
    if prev_c <= 0 or prev_prev_c <= 0:
        return None

    ma5 = sum(closes[-5:]) / 5.0
    ma10 = sum(closes[-10:]) / 10.0
    ma20 = sum(closes[-20:]) / 20.0 if len(closes) >= 20 else ma10
    vol_window = vols[-6:-1] if len(vols) >= 6 else vols[:-1]
    vol_ma5 = sum(vol_window) / len(vol_window) if vol_window else vols[-1]
    prev_chg = (prev_c / prev_prev_c - 1.0) * 100.0
    prev_vol_ratio5 = (vols[-1] / vol_ma5) if vol_ma5 > 0 else 1.0

    return {
        "prev_close": round(prev_c, 4),
        "prev_chg": round(prev_chg, 2),
        "prev_is_limit_up": prev_c >= prev_prev_c * 1.095,
        "prev_vol_ratio5": round(prev_vol_ratio5, 2),
        "ma5": round(ma5, 4),
        "ma10": round(ma10, 4),
        "ma20": round(ma20, 4),
        "above_ma5": prev_c >= ma5,
        "above_ma10": prev_c >= ma10,
        "above_ma20": prev_c >= ma20,
    }


def fetch_tencent_daily_klines(code: str, count: int = 35, timeout: float = 5.0) -> list[list[Any]]:
    """拉取腾讯财经前复权日线数据用于计算 T-1 均线、量比及趋势位置。"""
    normalized = str(code).strip().zfill(6)
    prefix = "sh" if normalized.startswith(("5", "6")) else "sz"
    tencent_code = f"{prefix}{normalized}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tencent_code},day,,,{count},qfq"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 StockOpportunityLab/0.1"},
    )
    payload = read_json_response(request, timeout=timeout)
    stock_node = payload.get("data", {}).get(tencent_code, {})
    klines = stock_node.get("qfqday") or stock_node.get("day") or []
    return klines if isinstance(klines, list) else []


def load_daily_context(
    code: str,
    trade_date: str,
    fetcher: Callable[[str], list[list[Any]]] | None = None,
) -> dict[str, float | bool] | None:
    """加载并按交易日缓存单只股票的 T-1 历史日线技术指标，避免盘中重复请求。"""
    normalized = str(code).strip().zfill(6)
    cache_key = (normalized, trade_date)
    with _DAILY_CONTEXT_LOCK:
        cached = _DAILY_CONTEXT_CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        klines = (fetcher or fetch_tencent_daily_klines)(normalized)
        context = compute_daily_context_from_klines(klines, trade_date)
    except Exception:
        return None
    if context is None:
        return None

    with _DAILY_CONTEXT_LOCK:
        _DAILY_CONTEXT_CACHE[cache_key] = context
        if len(_DAILY_CONTEXT_CACHE) > DAILY_CONTEXT_CACHE_MAX_SIZE:
            oldest_key = next(iter(_DAILY_CONTEXT_CACHE))
            _DAILY_CONTEXT_CACHE.pop(oldest_key, None)
    return context


def fetch_benchmark_quotes(secids: list[str] | None = None, timeout: float = 4.0) -> dict[str, dict[str, Any]]:
    """一次性拉取中证1000及核心行业 ETF（机器人ETF、半导体ETF）的实时报价。"""
    target_secids = secids or [item[0] for item in BENCHMARK_SECIDS.values()]
    params = urllib.parse.urlencode(
        {
            "fltt": "2",
            "invt": "2",
            "np": "1",
            "ut": "bd1d9ddb04089700cf9c27f6f7426281",
            "fields": "f2,f3,f4,f5,f6,f12,f13,f14,f15,f16,f17,f18,f124",
            "secids": ",".join(target_secids),
        }
    )
    urls = [
        f"https://{host}/api/qt/ulist.np/get?{params}"
        for host in ("push2delay.eastmoney.com", "push2.eastmoney.com")
    ]
    last_error: Exception | None = None
    for url in urls:
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json,text/plain,*/*",
                "Referer": "https://quote.eastmoney.com/",
                "User-Agent": "Mozilla/5.0 StockOpportunityLab/0.1",
            },
        )
        try:
            payload = read_json_response(request, timeout=timeout)
            rows = payload.get("data", {}).get("diff") or []
            return {
                str(row.get("f12") or "").zfill(6): eastmoney_quote_row(row)
                for row in rows
                if isinstance(row, dict)
            }
        except Exception as exc:
            last_error = exc

    for url in urls:
        try:
            payload = read_json_with_curl(url, timeout=int(timeout))
            rows = payload.get("data", {}).get("diff") or []
            return {
                str(row.get("f12") or "").zfill(6): eastmoney_quote_row(row)
                for row in rows
                if isinstance(row, dict)
            }
        except Exception as exc:
            last_error = exc

    try:
        tencent_symbols = [
            f"{'sh' if secid.startswith('1.') else 'sz'}{secid.split('.', 1)[1]}"
            for secid in target_secids
            if "." in secid
        ]
        raw_text = fetch_tencent_raw_quotes(tencent_symbols, timeout=timeout)
        parsed = parse_tencent_quote_lines(raw_text)
        if parsed:
            return {str(row.get("code") or "").zfill(6): row for row in parsed}
    except Exception as exc:
        last_error = exc
    raise RuntimeError(f"Benchmark quotes unavailable: {last_error}") from last_error


def load_benchmark_quotes(
    fetcher: Callable[[], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, dict[str, Any]]:
    """带 15 秒内存缓存地获取核心板块 ETF 与中证1000实时报价。"""
    global _BENCHMARK_CACHE
    now_mono = time.monotonic()
    with _BENCHMARK_CACHE_LOCK:
        if fetcher is None and _BENCHMARK_CACHE is not None and now_mono - _BENCHMARK_CACHE[0] < BENCHMARK_CACHE_SECONDS:
            return _BENCHMARK_CACHE[1]
    try:
        quotes = (fetcher or fetch_benchmark_quotes)()
    except Exception:
        with _BENCHMARK_CACHE_LOCK:
            return _BENCHMARK_CACHE[1] if _BENCHMARK_CACHE is not None else {}
    if fetcher is None:
        with _BENCHMARK_CACHE_LOCK:
            _BENCHMARK_CACHE = (time.monotonic(), quotes)
    return quotes


def evaluate_quote_sell_signal(
    quote: dict[str, Any],
    daily_ctx: dict[str, float | bool] | None,
    benchmarks: dict[str, dict[str, Any]],
    now: datetime,
) -> SellSignalDecision | None:
    """结合个股画像、T-1均线量能、盘中VWAP及核心板块共振，评估是否触发高胜率卖出信号。"""
    code = str(quote.get("code") or "").strip().zfill(6)
    name = str(quote.get("name") or "").strip()
    profile = resolve_stock_profile(code, name)
    display_name = name or profile.name

    price = optional_number(quote.get("price"))
    prev_close = optional_number(quote.get("previous_close"))
    if prev_close is None and daily_ctx is not None:
        prev_close = optional_number(daily_ctx.get("prev_close"))
    if price is None or price <= 0 or prev_close is None or prev_close <= 0:
        return None

    open_px = optional_number(quote.get("open"))
    high_px = optional_number(quote.get("high"))
    pct_change = optional_number(quote.get("pct_change"))
    if pct_change is None:
        pct_change = round((price / prev_close - 1.0) * 100.0, 2)
    open_chg = ((open_px / prev_close - 1.0) * 100.0) if (open_px is not None and open_px > 0) else 0.0
    peak_chg = ((high_px / prev_close - 1.0) * 100.0) if (high_px is not None and high_px > 0) else pct_change
    pullback_pct = ((price / high_px - 1.0) * 100.0) if (high_px is not None and high_px > 0) else 0.0
    vwap = estimate_intraday_vwap(quote)

    sector_quote = benchmarks.get(profile.sector_code) or {}
    market_quote = benchmarks.get("000852") or {}
    sector_pct = optional_number(sector_quote.get("pct_change"))
    market_pct = optional_number(market_quote.get("pct_change"))

    above_ma10 = bool(daily_ctx.get("above_ma10")) if daily_ctx else True
    above_ma20 = bool(daily_ctx.get("above_ma20")) if daily_ctx else True
    prev_chg = float(daily_ctx.get("prev_chg", 0.0)) if daily_ctx else 0.0
    prev_is_limit_up = bool(daily_ctx.get("prev_is_limit_up")) if daily_ctx else False
    prev_vol_ratio5 = float(daily_ctx.get("prev_vol_ratio5", 1.0)) if daily_ctx else 1.0
    forbid_buyback = not (above_ma10 and above_ma20)

    # 1. 硬止损底线检查：只要在连续交易时段有效跌破设定止损位，立刻预警，不等待 VWAP 窗口。
    if profile.hard_stop_price is not None and price <= profile.hard_stop_price:
        return SellSignalDecision(
            code=code,
            name=display_name,
            signal_key="hard_stop_loss",
            scenario_title="硬止损破位警报",
            action_label="立即止损清仓（严禁补仓/接回）",
            reason=(
                f"现价 {price:.2f} 已跌破预设硬止损底线 {profile.hard_stop_price:.2f}（当日 {pct_change:+.2f}%），"
                f"防止继续深套引发二次崩塌，请按纪律果断止损离场。"
            ),
            price=price,
            vwap=vwap,
            high=high_px,
            pct_change=pct_change,
            pullback_from_high_pct=round(pullback_pct, 2),
            sector_name=profile.sector_name,
            sector_pct_change=sector_pct,
            market_pct_change=market_pct,
            forbid_buyback=True,
        )

    # 2. 盘中冲高回落红灯信号：避开开盘前 15 分钟毛刺与封涨停板状态。
    if not is_intraday_vwap_signal_window(now):
        return None
    if vwap is None or price >= vwap:
        return None
    if pct_change >= 9.5 or not math.isfinite(pullback_pct):
        return None

    sector_text = f"{profile.sector_name} {sector_pct:+.2f}%" if sector_pct is not None else f"{profile.sector_name} 暂无数据"
    market_text = f"中证1000 {market_pct:+.2f}%" if market_pct is not None else "中证1000 暂无数据"

    if profile.archetype == "theme_momentum":
        # 绿灯保护：题材妖股强转强高开 >= +3% 时，除非大幅砸盘回落超 -3.5%，否则不轻易洗出涨停板。
        if open_chg >= 3.0 and pullback_pct > -3.5:
            return None

        # S1：破位反抽触压破 VWAP（260日/64日实证高胜率红灯，零误卖涨停）。
        if (not above_ma10 or prev_chg <= -3.0) and peak_chg >= 3.5 and pullback_pct <= -2.0:
            return SellSignalDecision(
                code=code,
                name=display_name,
                signal_key="s1_broken_rebound_vwap",
                scenario_title="红灯 S1：破位反抽触压砸破分时均价线",
                action_label="建议逢高卖出 / 逃命减仓（破位严禁尾盘接回）",
                reason=(
                    f"个股昨日处于破位弱势（昨涨 {prev_chg:+.2f}%，{'跌破' if not above_ma10 else '临近'}MA10），"
                    f"今日冲高至 {high_px:.2f}（{peak_chg:+.2f}%）后回落 {pullback_pct:.2f}% 并有效跌破分时均价线 VWAP（{vwap:.2f}），"
                    f"同期 {sector_text}、{market_text}，符合主力反抽派发特征。"
                ),
                price=price,
                vwap=vwap,
                high=high_px,
                pct_change=pct_change,
                pullback_from_high_pct=round(pullback_pct, 2),
                sector_name=profile.sector_name,
                sector_pct_change=sector_pct,
                market_pct_change=market_pct,
                forbid_buyback=True,
            )

        # S2：板块走弱孤拉 OR 强板块逆势出货背离。
        sector_weak_dump = sector_pct is not None and sector_pct < 0.5 and pullback_pct <= -2.5
        strong_sector_divergence = sector_pct is not None and sector_pct >= 1.0 and pullback_pct <= -3.0
        if peak_chg >= 4.0 and (sector_weak_dump or strong_sector_divergence):
            divergence_desc = "板块大涨但个股率先砸破均价线（强市出货背离）" if strong_sector_divergence else "核心板块未形成共振、个股孤军拉升后回落"
            return SellSignalDecision(
                code=code,
                name=display_name,
                signal_key="s2_divergence_vwap",
                scenario_title="红灯 S2：冲高背离砸破分时均价线",
                action_label="建议高抛兑现利润" + ("（破位严禁接回）" if forbid_buyback else "（仅保留极轻底仓观望）"),
                reason=(
                    f"盘中冲高至 {high_px:.2f}（{peak_chg:+.2f}%）后已回落 {pullback_pct:.2f}%，现价 {price:.2f} 跌破分时均价线 {vwap:.2f}；"
                    f"同期 {sector_text}、{market_text}，判定为{divergence_desc}。"
                ),
                price=price,
                vwap=vwap,
                high=high_px,
                pct_change=pct_change,
                pullback_from_high_pct=round(pullback_pct, 2),
                sector_name=profile.sector_name,
                sector_pct_change=sector_pct,
                market_pct_change=market_pct,
                forbid_buyback=forbid_buyback,
            )
        return None

    if profile.archetype == "institutional_trend":
        # 绿灯保护：半导体板块史诗级暴涨 (>= +3%) 且个股未过度高开时，保护主升封板。
        if sector_pct is not None and sector_pct >= 3.0 and open_chg < 5.0 and pullback_pct > -3.5:
            return None

        # S1：高开 >= 3% / 昨日涨停 / 昨日放巨量 次日冲高兑现破 VWAP。
        high_risk_triggers: list[str] = []
        if open_chg >= 3.0:
            high_risk_triggers.append(f"今日高开 {open_chg:+.2f}%")
        if prev_is_limit_up:
            high_risk_triggers.append("昨日涨停次日兑现压力")
        if prev_vol_ratio5 >= 1.35:
            high_risk_triggers.append(f"昨日放巨量（5日量比 {prev_vol_ratio5:.2f}）")

        if high_risk_triggers and peak_chg >= 3.0 and pullback_pct <= -1.8:
            return SellSignalDecision(
                code=code,
                name=display_name,
                signal_key="s1_overgap_or_volume_dump",
                scenario_title="红灯 S1：高开/放量次日冲高兑现破均价线",
                action_label="建议果断高抛卖出" + ("（破位严禁接回）" if forbid_buyback else "（规避高开低走大面）"),
                reason=(
                    f"触发高危兑现前置条件（{'、'.join(high_risk_triggers)}），盘中冲高至 {high_px:.2f}（{peak_chg:+.2f}%）后"
                    f"回落 {pullback_pct:.2f}%，现价 {price:.2f} 跌破分时均价线 VWAP（{vwap:.2f}）；"
                    f"同期 {sector_text}、{market_text}，符合机构趋势股次日派发特征。"
                ),
                price=price,
                vwap=vwap,
                high=high_px,
                pct_change=pct_change,
                pullback_from_high_pct=round(pullback_pct, 2),
                sector_name=profile.sector_name,
                sector_pct_change=sector_pct,
                market_pct_change=market_pct,
                forbid_buyback=forbid_buyback,
            )

        # S2：板块走弱 (< +0.5%) 或中证1000转绿 (< 0%) 时，个股孤拉破 VWAP。
        env_weak = (sector_pct is not None and sector_pct < 0.5) or (market_pct is not None and market_pct < 0.0)
        if env_weak and peak_chg >= 3.5 and pullback_pct <= -2.0:
            return SellSignalDecision(
                code=code,
                name=display_name,
                signal_key="s2_sector_weak_vwap",
                scenario_title="红灯 S2：板块/大盘转弱孤拉破均价线",
                action_label="建议果断高抛卖出" + ("（破位严禁接回）" if forbid_buyback else ""),
                reason=(
                    f"盘中冲高至 {high_px:.2f}（{peak_chg:+.2f}%）后已回落 {pullback_pct:.2f}%，现价 {price:.2f} 跌破分时均价线 {vwap:.2f}；"
                    f"同期 {sector_text}、{market_text}，无板块共振支撑，易回吐全部涨幅。"
                ),
                price=price,
                vwap=vwap,
                high=high_px,
                pct_change=pct_change,
                pullback_from_high_pct=round(pullback_pct, 2),
                sector_name=profile.sector_name,
                sector_pct_change=sector_pct,
                market_pct_change=market_pct,
                forbid_buyback=forbid_buyback,
            )
        return None

    # 通用自选股红灯：趋势走弱或大盘转绿，盘中冲高 >= +4% 后跌破均价线且回落 >= 2.5%。
    general_weak = (not above_ma10) or (market_pct is not None and market_pct < 0.0)
    if general_weak and peak_chg >= 4.0 and pullback_pct <= -2.5:
        return SellSignalDecision(
            code=code,
            name=display_name,
            signal_key="general_surge_break_vwap",
            scenario_title="红灯预警：冲高大幅回落并跌破分时均价线",
            action_label="建议高抛锁定利润 / 控制回撤",
            reason=(
                f"盘中冲高至 {high_px:.2f}（{peak_chg:+.2f}%）后已回落 {pullback_pct:.2f}%，现价 {price:.2f} 跌破分时均价线 {vwap:.2f}；"
                f"同期 {market_text}，{'昨日已跌破MA10，注意反抽风险' if not above_ma10 else '大盘偏弱谨防冲高回落'}。"
            ),
            price=price,
            vwap=vwap,
            high=high_px,
            pct_change=pct_change,
            pullback_from_high_pct=round(pullback_pct, 2),
            sector_name=profile.sector_name,
            sector_pct_change=sector_pct,
            market_pct_change=market_pct,
            forbid_buyback=forbid_buyback,
        )
    return None


def format_sell_signal_feishu_message(decision: SellSignalDecision, now: datetime) -> str:
    """将卖出信号决策格式化为清晰、可立即执行的飞书私信文案。"""
    local_now = now.astimezone(SHANGHAI_TZ) if now.tzinfo else now.replace(tzinfo=SHANGHAI_TZ)
    vwap_text = f"{decision.vwap:.2f}" if decision.vwap is not None else "--"
    high_text = f"{decision.high:.2f}" if decision.high is not None else "--"
    pct_text = f"{decision.pct_change:+.2f}%" if decision.pct_change is not None else "--"
    pb_text = f"{decision.pullback_from_high_pct:.2f}%" if decision.pullback_from_high_pct is not None else "--"
    sec_text = f"{decision.sector_name} {decision.sector_pct_change:+.2f}%" if decision.sector_pct_change is not None else f"{decision.sector_name} --"
    mkt_text = f"中证1000 {decision.market_pct_change:+.2f}%" if decision.market_pct_change is not None else "中证1000 --"
    buyback_note = "严禁尾盘接回/补仓，先落袋止血。" if decision.forbid_buyback else "请结合仓位控制风险，勿情绪化追回。"

    return (
        f"【盘中卖出信号提醒】{decision.name}（{decision.code}）\n"
        f"触发场景：{decision.scenario_title}\n"
        f"操作建议：{decision.action_label}\n"
        f"实时盘口：现价 {decision.price:.2f}（{pct_text}）｜日内最高 {high_text}（较顶回落 {pb_text}）｜分时均价线 {vwap_text}\n"
        f"环境共振：{sec_text} ｜ {mkt_text}\n"
        f"卖出原因：{decision.reason}\n"
        f"风控提示：{buyback_note}\n"
        f"触发时间：{local_now.strftime('%Y-%m-%d %H:%M:%S')}"
    )


def sent_signal_state_path(config: AppConfig, trade_date: str) -> Path:
    """返回当日已发送卖出信号的本地去重状态文件路径。"""
    return config.raw_dir / f"sell_signal_sent_{trade_date}.json"


def has_sent_sell_signal(config: AppConfig, user_email: str, trade_date: str, code: str, signal_key: str) -> bool:
    """检查同一用户、同一交易日、同一股票及同一信号是否已推送过，防止盘中重复刷屏。"""
    dedup_key = (user_email.strip().lower(), trade_date, code, signal_key)
    with _SENT_SIGNALS_LOCK:
        if dedup_key in _SENT_SIGNALS_MEM:
            return True
        path = sent_signal_state_path(config, trade_date)
        if not path.exists():
            return False
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if isinstance(records, list):
            for item in records:
                if isinstance(item, list) and len(item) == 4:
                    _SENT_SIGNALS_MEM.add((str(item[0]), str(item[1]), str(item[2]), str(item[3])))
        return dedup_key in _SENT_SIGNALS_MEM


def mark_sell_signal_sent(config: AppConfig, user_email: str, trade_date: str, code: str, signal_key: str) -> None:
    """持久化记录已成功推送的卖出信号键，确保服务重启后同日不重复推送。"""
    dedup_key = (user_email.strip().lower(), trade_date, code, signal_key)
    with _SENT_SIGNALS_LOCK:
        _SENT_SIGNALS_MEM.add(dedup_key)
        try:
            config.ensure_dirs()
            path = sent_signal_state_path(config, trade_date)
            existing: set[tuple[str, str, str, str]] = {dedup_key}
            if path.exists():
                raw_items = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw_items, list):
                    for item in raw_items:
                        if isinstance(item, list) and len(item) == 4:
                            existing.add((str(item[0]), str(item[1]), str(item[2]), str(item[3])))
            path.write_text(
                json.dumps([list(item) for item in sorted(existing)], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass


def process_realtime_sell_signals(
    config: AppConfig,
    quote_payload: dict[str, Any],
    user_email: str | None,
    *,
    now: datetime | None = None,
    benchmark_fetcher: Callable[[], dict[str, dict[str, Any]]] | None = None,
    daily_fetcher: Callable[[str], list[list[Any]]] | None = None,
    sender: Callable[..., bool] | None = None,
) -> list[SellSignalDecision]:
    """同步评估一批实时报价，对命中白名单的用户触发飞书 Bot 私信卖出提醒。"""
    if not is_sell_alert_whitelisted(user_email):
        return []
    recipient = (user_email or "").strip()
    if quote_payload.get("is_stale"):
        return []

    current_time = now or datetime.now(SHANGHAI_TZ)
    if not is_continuous_trading_time(current_time):
        return []

    quotes = quote_payload.get("quotes") or []
    if not isinstance(quotes, list) or not quotes:
        return []

    trade_date = str(quote_payload.get("trade_date") or current_time.strftime("%Y%m%d"))
    benchmarks = load_benchmark_quotes(fetcher=benchmark_fetcher)
    notify = sender or send_feishu_tip
    triggered: list[SellSignalDecision] = []

    for quote in quotes:
        if not isinstance(quote, dict):
            continue
        code = str(quote.get("code") or "").strip().zfill(6)
        if not code:
            continue
        daily_ctx = load_daily_context(code, trade_date, fetcher=daily_fetcher)
        decision = evaluate_quote_sell_signal(quote, daily_ctx, benchmarks, current_time)
        if decision is None:
            continue
        if has_sent_sell_signal(config, recipient, trade_date, decision.code, decision.signal_key):
            continue
        message = format_sell_signal_feishu_message(decision, current_time)
        if notify(message, recipient, config=config):
            mark_sell_signal_sent(config, recipient, trade_date, decision.code, decision.signal_key)
            triggered.append(decision)
    return triggered


def schedule_realtime_sell_signal_check(
    config: AppConfig,
    quote_payload: dict[str, Any],
    user_email: str | None,
) -> bool:
    """在后台守护线程中异步执行盘中卖出信号检测，避免阻塞实时行情接口响应。"""
    if not is_sell_alert_whitelisted(user_email):
        return False
    if quote_payload.get("is_stale"):
        return False
    if not is_continuous_trading_time(datetime.now(SHANGHAI_TZ)):
        return False

    user_key = (user_email or "").strip().lower()
    with _INFLIGHT_LOCK:
        if user_key in _INFLIGHT_USERS:
            return False
        _INFLIGHT_USERS.add(user_key)

    payload_copy = {
        "trade_date": quote_payload.get("trade_date"),
        "is_stale": bool(quote_payload.get("is_stale")),
        "quotes": [dict(item) for item in (quote_payload.get("quotes") or []) if isinstance(item, dict)],
    }

    def worker() -> None:
        """后台执行实时卖出判定并释放同用户并发锁。"""
        try:
            process_realtime_sell_signals(config, payload_copy, user_email)
        except Exception:
            pass
        finally:
            with _INFLIGHT_LOCK:
                _INFLIGHT_USERS.discard(user_key)

    threading.Thread(
        target=worker,
        name=f"sell-signal-{user_key[:16]}",
        daemon=True,
    ).start()
    return True

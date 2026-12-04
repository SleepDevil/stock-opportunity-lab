from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.config import AppConfig, ScreenConfig
import app.main as main_module
from app.services import realtime_sell_signals as svc
from app.services.stock_quotes import SHANGHAI_TZ


def build_test_config(tmp_path: Path) -> AppConfig:
    """构造隔离的测试用 AppConfig，避免污染项目真实数据目录。"""
    data_dir = tmp_path / "data"
    (data_dir / "raw").mkdir(parents=True, exist_ok=True)
    return AppConfig(
        project_root=tmp_path,
        data_dir=data_dir,
        feishu_app_id="cli_test",
        feishu_app_secret="secret_test",
        screen=ScreenConfig(),
    )


def reset_signal_caches() -> None:
    """重置卖出信号模块的内存缓存与去重状态，保证测试间完全独立。"""
    svc._DAILY_CONTEXT_CACHE.clear()
    svc._SENT_SIGNALS_MEM.clear()
    svc._BENCHMARK_CACHE = None
    svc._INFLIGHT_USERS.clear()


def make_klines(closes: list[float], volumes: list[float] | None = None, start_day: int = 1) -> list[list[Any]]:
    """按给定收盘价序列构造符合腾讯日线格式的测试 K 线列表。"""
    vols = volumes or [100_000.0] * len(closes)
    rows: list[list[Any]] = []
    for idx, (close_px, vol) in enumerate(zip(closes, vols)):
        day_str = f"2026-11-{start_day + idx:02d}"
        rows.append([day_str, f"{close_px:.2f}", f"{close_px:.2f}", f"{close_px * 1.02:.2f}", f"{close_px * 0.98:.2f}", f"{vol:.1f}"])
    return rows


def test_whitelist_only_allows_configured_user(monkeypatch) -> None:
    """验证白名单仅允许 sunfangjie.sidemercy（前缀或完整邮箱），并严格屏蔽其他用户。"""
    monkeypatch.delenv("STOCK_LAB_SELL_ALERT_WHITELIST", raising=False)
    assert svc.is_sell_alert_whitelisted("sunfangjie.sidemercy") is True
    assert svc.is_sell_alert_whitelisted("sunfangjie.sidemercy@bytedance.com") is True
    assert svc.is_sell_alert_whitelisted("SUNFANGJIE.SIDEMERCY@example.com") is True

    assert svc.is_sell_alert_whitelisted("other.user@bytedance.com") is False
    assert svc.is_sell_alert_whitelisted("sunfangjie@bytedance.com") is False
    assert svc.is_sell_alert_whitelisted("") is False
    assert svc.is_sell_alert_whitelisted(None) is False


def test_non_whitelisted_user_never_triggers_feishu_push(tmp_path: Path) -> None:
    """验证非白名单用户即使行情满足卖出条件，也绝不触发飞书私信推送。"""
    reset_signal_caches()
    config = build_test_config(tmp_path)
    sent_messages: list[tuple[str, str]] = []
    quote_payload = {
        "trade_date": "20261204",
        "is_stale": False,
        "quotes": [
            {
                "code": "605488",
                "name": "福莱新材",
                "price": 43.80,
                "open": 48.96,
                "high": 52.05,
                "previous_close": 49.00,
                "pct_change": -10.61,
                "amount": 500_000_000.0,
                "volume": 100_000.0,
            }
        ],
    }

    triggered = svc.process_realtime_sell_signals(
        config,
        quote_payload,
        "stranger@bytedance.com",
        now=datetime(2026, 12, 4, 10, 0, tzinfo=SHANGHAI_TZ),
        benchmark_fetcher=lambda: {"562500": {"pct_change": 1.62}, "000852": {"pct_change": 0.98}},
        daily_fetcher=lambda _: make_klines([54.0] * 10 + [49.0]),
        sender=lambda msg, email, **_: sent_messages.append((email, msg)) or True,
    )

    assert triggered == []
    assert sent_messages == []


def test_fulai_dec04_broken_rebound_triggers_s1_and_deduplicates(tmp_path: Path) -> None:
    """还原福莱新材 2026-12-04 破位反抽砸破 VWAP 场景，验证精准推送且同日去重。"""
    reset_signal_caches()
    config = build_test_config(tmp_path)
    sent_messages: list[tuple[str, str]] = []
    # 12-03 昨跌 -9.5% 且收盘 49.00 远低于 MA10 (~53.0)
    klines = make_klines([53.5, 54.0, 54.5, 55.0, 56.0, 56.5, 57.0, 55.5, 54.14, 49.00])
    # 10:00 冲高 52.05 (+6.22%) 后回落至 50.27 (-3.42%) 且低于 VWAP 50.38
    quote_payload = {
        "trade_date": "20261204",
        "is_stale": False,
        "quotes": [
            {
                "code": "605488",
                "name": "福莱新材",
                "price": 50.27,
                "open": 48.96,
                "high": 52.05,
                "previous_close": 49.00,
                "pct_change": 2.59,
                "amount": 50_380_000.0,
                "volume": 10_000.0,  # VWAP = 50.38
            }
        ],
    }

    now = datetime(2026, 12, 4, 10, 0, tzinfo=SHANGHAI_TZ)
    first = svc.process_realtime_sell_signals(
        config,
        quote_payload,
        "sunfangjie.sidemercy@bytedance.com",
        now=now,
        benchmark_fetcher=lambda: {"562500": {"pct_change": 1.62}, "000852": {"pct_change": 0.98}},
        daily_fetcher=lambda _: klines,
        sender=lambda msg, email, **_: sent_messages.append((email, msg)) or True,
    )

    assert len(first) == 1
    assert first[0].signal_key == "s1_broken_rebound_vwap"
    assert first[0].forbid_buyback is True
    assert len(sent_messages) == 1
    assert sent_messages[0][0] == "sunfangjie.sidemercy@bytedance.com"
    assert "福莱新材（605488）" in sent_messages[0][1]
    assert "严禁尾盘接回" in sent_messages[0][1]

    # 模拟服务重启（清空内存集合）后再次收到同日实时报价，本地去重文件应阻止重复刷屏。
    svc._SENT_SIGNALS_MEM.clear()
    second = svc.process_realtime_sell_signals(
        config,
        quote_payload,
        "sunfangjie.sidemercy@bytedance.com",
        now=datetime(2026, 12, 4, 10, 1, tzinfo=SHANGHAI_TZ),
        benchmark_fetcher=lambda: {"562500": {"pct_change": 1.62}, "000852": {"pct_change": 0.98}},
        daily_fetcher=lambda _: klines,
        sender=lambda msg, email, **_: sent_messages.append((email, msg)) or True,
    )
    assert second == []
    assert len(sent_messages) == 1


def test_fulai_strong_gap_up_is_protected_from_false_sell(tmp_path: Path) -> None:
    """验证福莱新材强转强高开 >= +3% 且仅轻微回踩时触发绿灯保护，不误卖涨停板。"""
    reset_signal_caches()
    config = build_test_config(tmp_path)
    sent_messages: list[str] = []
    klines = make_klines([45.0, 46.0, 47.0, 48.0, 49.0, 50.0, 51.0, 52.0, 53.0, 56.0])
    quote_payload = {
        "trade_date": "20261110",
        "is_stale": False,
        "quotes": [
            {
                "code": "605488",
                "name": "福莱新材",
                "price": 58.20,
                "open": 58.00,  # +3.57% 强转强高开
                "high": 59.10,  # 自顶仅回落 -1.52%
                "previous_close": 56.00,
                "pct_change": 3.93,
                "amount": 58_500_000.0,
                "volume": 10_000.0,  # VWAP = 58.50
            }
        ],
    }

    triggered = svc.process_realtime_sell_signals(
        config,
        quote_payload,
        "sunfangjie.sidemercy@bytedance.com",
        now=datetime(2026, 11, 10, 9, 55, tzinfo=SHANGHAI_TZ),
        benchmark_fetcher=lambda: {"562500": {"pct_change": 2.40}, "000852": {"pct_change": 1.10}},
        daily_fetcher=lambda _: klines,
        sender=lambda msg, *_, **__: sent_messages.append(msg) or True,
    )

    assert triggered == []
    assert sent_messages == []


def test_demingli_dec04_overgap_dump_triggers_s1_and_sector_boom_protects(tmp_path: Path) -> None:
    """验证德明利 2026-12-04 高开 +3.3% 破 VWAP 触发 S1 卖出，但板块暴涨日触发绿灯保护。"""
    reset_signal_caches()
    config = build_test_config(tmp_path)
    klines = make_klines([175.0, 176.0, 178.0, 180.0, 182.0, 185.0, 190.17, 192.12, 195.06, 191.56])

    # 1) 12-04 高开 +3.33% 冲高 201.77 后砸破 VWAP 198.82 至 198.02（回落 -1.86%）-> 触发 S1
    sent_messages: list[str] = []
    payload_dump = {
        "trade_date": "20261204",
        "is_stale": False,
        "quotes": [
            {
                "code": "001309",
                "name": "德明利",
                "price": 198.02,
                "open": 197.94,
                "high": 201.77,
                "previous_close": 191.56,
                "pct_change": 3.37,
                "amount": 198_820_000.0,
                "volume": 10_000.0,  # VWAP = 198.82
            }
        ],
    }
    triggered = svc.process_realtime_sell_signals(
        config,
        payload_dump,
        "sunfangjie.sidemercy@bytedance.com",
        now=datetime(2026, 12, 4, 10, 10, tzinfo=SHANGHAI_TZ),
        benchmark_fetcher=lambda: {"512480": {"pct_change": 2.25}, "000852": {"pct_change": 0.98}},
        daily_fetcher=lambda _: klines,
        sender=lambda msg, *_, **__: sent_messages.append(msg) or True,
    )
    assert len(triggered) == 1
    assert triggered[0].signal_key == "s1_overgap_or_volume_dump"
    assert "德明利（001309）" in sent_messages[0]

    # 2) 半导体 ETF 暴涨 +4.5%（绿灯保护）且回落未超 -3.5% -> 豁免不误卖
    reset_signal_caches()
    sent_boom: list[str] = []
    triggered_boom = svc.process_realtime_sell_signals(
        config,
        payload_dump,
        "sunfangjie.sidemercy@bytedance.com",
        now=datetime(2026, 12, 4, 10, 10, tzinfo=SHANGHAI_TZ),
        benchmark_fetcher=lambda: {"512480": {"pct_change": 4.50}, "000852": {"pct_change": 2.10}},
        daily_fetcher=lambda _: klines,
        sender=lambda msg, *_, **__: sent_boom.append(msg) or True,
    )
    assert triggered_boom == []
    assert sent_boom == []


def test_hard_stop_loss_and_outside_trading_hours(tmp_path: Path) -> None:
    """验证硬止损在开盘即刻生效，但非交易时段或过期缓存绝不误发提醒。"""
    reset_signal_caches()
    config = build_test_config(tmp_path)
    sent: list[str] = []
    quote_stop = {
        "trade_date": "20261207",
        "is_stale": False,
        "quotes": [
            {
                "code": "605488",
                "name": "福莱新材",
                "price": 43.95,
                "open": 45.00,
                "high": 45.20,
                "previous_close": 45.50,
                "pct_change": -3.41,
            }
        ],
    }

    # 非交易时段（晚上 22:00）不推送
    night = svc.process_realtime_sell_signals(
        config,
        quote_stop,
        "sunfangjie.sidemercy@bytedance.com",
        now=datetime(2026, 12, 7, 22, 0, tzinfo=SHANGHAI_TZ),
        benchmark_fetcher=lambda: {},
        daily_fetcher=lambda _: make_klines([48.0] * 10),
        sender=lambda msg, *_, **__: sent.append(msg) or True,
    )
    assert night == []

    # 交易时段 09:35 跌破硬止损 44.00 立即推送
    morning = svc.process_realtime_sell_signals(
        config,
        quote_stop,
        "sunfangjie.sidemercy@bytedance.com",
        now=datetime(2026, 12, 7, 9, 35, tzinfo=SHANGHAI_TZ),
        benchmark_fetcher=lambda: {},
        daily_fetcher=lambda _: make_klines([48.0] * 10),
        sender=lambda msg, *_, **__: sent.append(msg) or True,
    )
    assert len(morning) == 1
    assert morning[0].signal_key == "hard_stop_loss"
    assert len(sent) == 1


def test_stock_quotes_endpoint_passes_user_email_to_sell_signal_scheduler(monkeypatch) -> None:
    """验证 /api/stock-quotes 接口透传 user_email 并触发后台卖出信号调度，同时保持原响应不变。"""
    captured: list[tuple[dict[str, Any], str | None]] = []
    fake_payload = {
        "trade_date": "20261204",
        "updated_at": "2026-12-04T10:00:00+08:00",
        "source": "eastmoney:qt/ulist.np/get",
        "is_stale": False,
        "message": None,
        "quotes": [
            {
                "code": "605488",
                "name": "福莱新材",
                "price": 50.27,
                "pct_change": 2.59,
                "previous_close": 49.00,
            }
        ],
    }
    monkeypatch.setattr(main_module, "load_stock_quotes", lambda *args, **kwargs: fake_payload)
    monkeypatch.setattr(
        main_module,
        "schedule_realtime_sell_signal_check",
        lambda config, payload, user_email: captured.append((payload, user_email)) or True,
    )

    client = TestClient(main_module.app)
    resp = client.get("/api/stock-quotes?symbols=605488&user_email=sunfangjie.sidemercy@bytedance.com")
    assert resp.status_code == 200
    assert resp.json()["quotes"][0]["code"] == "605488"
    assert len(captured) == 1
    assert captured[0][1] == "sunfangjie.sidemercy@bytedance.com"


def test_send_feishu_tip_falls_back_to_email_receive_id_when_contact_scope_missing(monkeypatch) -> None:
    """验证缺少 contact:user.id:readonly 权限导致 batch_get_id 失败时，自动降级按 email 发送私信。"""
    import json as json_lib
    import urllib.error
    from app.services import notifications as notify_svc

    calls: list[dict[str, Any]] = []

    class FakeResponse:
        status = 200

        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload

        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json_lib.dumps(self.payload).encode("utf-8")

    def fake_urlopen(request: Any, timeout: float) -> FakeResponse:
        body = json_lib.loads(request.data.decode("utf-8"))
        calls.append({"url": request.full_url, "body": body, "timeout": timeout})
        if request.full_url.endswith("/auth/v3/tenant_access_token/internal"):
            return FakeResponse({"code": 0, "tenant_access_token": "tok-123"})
        if "/contact/v3/users/batch_get_id" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, None)
        if "receive_id_type=email" in request.full_url:
            return FakeResponse({"code": 0, "data": {"message_id": "om_fallback"}})
        raise AssertionError(f"unexpected url: {request.full_url}")

    monkeypatch.setattr("app.services.notifications.urllib.request.urlopen", fake_urlopen)
    config = AppConfig(feishu_app_id="cli_test", feishu_app_secret="sec_test")

    ok = notify_svc.send_feishu_tip("卖出提醒测试", "sunfangjie.sidemercy@bytedance.com", config=config, timeout=5)
    assert ok is True
    assert len(calls) == 3
    assert "receive_id_type=email" in calls[2]["url"]
    assert calls[2]["body"]["receive_id"] == "sunfangjie.sidemercy@bytedance.com"


"""Multi-channel webhook notification adapters (Phase 4).

Supports Discord, Slack, and Telegram via environment variables:
  - DISCORD_WEBHOOK_URL
  - SLACK_WEBHOOK_URL
  - TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
"""

from __future__ import annotations

import html
import logging
import math
import os
from typing import Any, Optional

import requests

import config

logger = logging.getLogger(__name__)

_LEVEL_COLORS = {
    "red": 0xE11D48,
    "yellow": 0xD97706,
    "green": 0x16A34A,
}


def _fmt_opt(val: Any, decimals: int = 0, prefix: str = "", suffix: str = "") -> str:
    if val is None:
        return "N/A"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "N/A"
    if math.isnan(num) or math.isinf(num):
        return "N/A"
    if decimals == 0:
        return f"{prefix}{num:,.0f}{suffix}"
    return f"{prefix}{num:,.{decimals}f}{suffix}"


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def get_configured_webhook_channels() -> list[str]:
    """Return list of configured webhook channels ('discord', 'slack', 'telegram')."""
    channels: list[str] = []
    if os.getenv("DISCORD_WEBHOOK_URL", "").strip():
        channels.append("discord")
    if os.getenv("SLACK_WEBHOOK_URL", "").strip():
        channels.append("slack")

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        channels.append("telegram")
    elif tg_token or tg_chat:
        logger.warning(
            "Incomplete Telegram configuration: set both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."
        )
    return channels


def _summarize_core_kpis(
    housing_summary: dict[str, Any],
    mortgage_summary: dict[str, Any],
) -> list[str]:
    metrics = housing_summary["metrics"]
    rate = mortgage_summary["rate"]
    p2a = metrics.get("pending_to_active_ratio")
    be = metrics.get("break_even_years")
    be_text = (
        _fmt_opt(be.latest, 1, suffix=" 年")
        if be is not None and be.latest is not None
        else "> 30 年"
    )
    lines = [
        f"• **MOI**: {_fmt_opt(metrics['months_of_supply'].latest, 1, suffix=' 月')}",
        f"• **Pending**: {_fmt_opt(metrics['pending_sales'].latest, 0, suffix=' 套')}",
        f"• **Median DOM**: {_fmt_opt(metrics['median_dom'].latest, 0, suffix=' 天')}",
        f"• **30Y 利率**: {_fmt_opt(rate.latest, 2, suffix='%')}",
        f"• **中位成交价**: {_fmt_opt(metrics['median_sale_price'].latest, 0, prefix='$')}",
    ]
    if p2a is not None:
        lines.append(f"• **吸收速度**: {_fmt_opt(p2a.latest, 1, suffix='%')}")
    if be is not None:
        lines.append(f"• **盈亏平衡**: {be_text}")
    return lines


def _summarize_zips(
    zip_summaries: Optional[dict[str, dict[str, Any]]],
    zip_decisions: Optional[dict[str, Any]],
) -> list[str]:
    if not zip_summaries:
        return []
    lines: list[str] = []
    for zc in config.TARGET_ZIPS:
        if zc not in zip_summaries:
            continue
        zm = zip_summaries[zc]["metrics"]
        zd = zip_decisions.get(zc) if zip_decisions else None
        emoji = zd.overall_emoji if zd else "•"
        label = config.TARGET_ZIPS[zc]
        lines.append(
            f"{emoji} `{zc}` {label}: "
            f"MOI {_fmt_opt(zm['months_of_supply'].latest, 1)} | "
            f"DOM {_fmt_opt(zm['median_dom'].latest, 0)} | "
            f"{_fmt_opt(zm['median_sale_price'].latest, 0, prefix='$')}"
        )
    return lines


def _summarize_listings(
    listings_payload: Optional[dict[str, Any]], max_items: int = 5
) -> list[str]:
    if not isinstance(listings_payload, dict):
        return []
    summary = listings_payload.get("summary") or {}
    items = listings_payload.get("listings") or []
    lines = [
        f"匹配 {summary.get('total_matching', len(items))} 套 · "
        f"新盘 {summary.get('new_count', 0)} 套 · "
        f"降价 {summary.get('price_drop_count', 0)} 套"
    ]
    for item in items[:max_items]:
        tag = (
            f"降价 -${item['price_drop_amount']:,}"
            if item.get("is_price_drop") and item.get("price_drop_amount")
            else ("新盘" if item.get("is_new") else "在售")
        )
        lines.append(
            f"• [{tag}] {item.get('zip_code')} {item.get('address')} — "
            f"{_fmt_opt(item.get('list_price'), 0, prefix='$')} "
            f"({item.get('beds')}bd/{item.get('sqft'):,}sf)"
        )
    return lines


def build_discord_payload(
    subject: str,
    housing_summary: dict[str, Any],
    mortgage_summary: dict[str, Any],
    decision: Any,
    *,
    zip_summaries: Optional[dict[str, dict[str, Any]]] = None,
    zip_decisions: Optional[dict[str, Any]] = None,
    listings_payload: Optional[dict[str, Any]] = None,
    dashboard_url: str = "",
) -> dict[str, Any]:
    """Build a Discord webhook payload using a single formatted embed."""
    desc_lines = [decision.overall_summary]
    if decision.alerts:
        desc_lines.append("")
        for alert in decision.alerts:
            desc_lines.append(f"{alert.emoji} **{alert.label}**: {alert.detail}")

    fields: list[dict[str, Any]] = [
        {
            "name": "核心指标 (County)",
            "value": _truncate(
                "\n".join(_summarize_core_kpis(housing_summary, mortgage_summary)),
                1024,
            ),
            "inline": False,
        }
    ]

    zip_lines = _summarize_zips(zip_summaries, zip_decisions)
    if zip_lines:
        fields.append(
            {
                "name": "10 分学区 ZIP 对比 (3M rolling)",
                "value": _truncate("\n".join(zip_lines), 1024),
                "inline": False,
            }
        )

    listing_lines = _summarize_listings(listings_payload)
    if listing_lines:
        fields.append(
            {
                "name": "精选新盘与降价房源",
                "value": _truncate("\n".join(listing_lines), 1024),
                "inline": False,
            }
        )

    embed: dict[str, Any] = {
        "title": _truncate(subject, 256),
        "description": _truncate("\n".join(desc_lines), 2048),
        "color": _LEVEL_COLORS.get(decision.overall_level, 0x4F46E5),
        "fields": fields,
        "footer": {
            "text": (
                f"Redfin: {housing_summary['period_begin']} | "
                f"FRED: {mortgage_summary['date']}"
            )
        },
    }
    if dashboard_url:
        embed["url"] = dashboard_url

    return {"embeds": [embed]}


def build_slack_payload(
    subject: str,
    housing_summary: dict[str, Any],
    mortgage_summary: dict[str, Any],
    decision: Any,
    *,
    zip_summaries: Optional[dict[str, dict[str, Any]]] = None,
    zip_decisions: Optional[dict[str, Any]] = None,
    listings_payload: Optional[dict[str, Any]] = None,
    dashboard_url: str = "",
) -> dict[str, Any]:
    """Build a Slack Block Kit webhook payload."""
    kpi_text = "\n".join(_summarize_core_kpis(housing_summary, mortgage_summary)).replace(
        "**", "*"
    )
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": _truncate(subject, 150)},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": _truncate(f"{decision.overall_summary}\n\n{kpi_text}", 2900),
            },
        },
    ]

    zip_lines = _summarize_zips(zip_summaries, zip_decisions)
    if zip_lines:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": _truncate(
                        "*10 分学区 ZIP 对比 (3M rolling)*\n" + "\n".join(zip_lines),
                        2900,
                    ),
                },
            }
        )

    listing_lines = _summarize_listings(listings_payload)
    if listing_lines:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": _truncate(
                        "*精选新盘与降价房源*\n" + "\n".join(listing_lines),
                        2900,
                    ),
                },
            }
        )

    if dashboard_url:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"<{dashboard_url}|打开在线趋势看板 (GitHub Pages)>",
                },
            }
        )

    return {"text": subject, "blocks": blocks}


def build_telegram_payload(
    chat_id: str,
    subject: str,
    housing_summary: dict[str, Any],
    mortgage_summary: dict[str, Any],
    decision: Any,
    *,
    zip_summaries: Optional[dict[str, dict[str, Any]]] = None,
    zip_decisions: Optional[dict[str, Any]] = None,
    listings_payload: Optional[dict[str, Any]] = None,
    dashboard_url: str = "",
) -> dict[str, Any]:
    """Build a Telegram sendMessage payload using escaped HTML formatting."""
    esc = html.escape
    metrics = housing_summary["metrics"]
    rate = mortgage_summary["rate"]

    p2a = metrics.get("pending_to_active_ratio")
    be = metrics.get("break_even_years")
    lines = [
        f"<b>{esc(subject)}</b>",
        esc(decision.overall_summary),
        "",
        "<b>核心指标 (County)</b>",
        f"• MOI: {esc(_fmt_opt(metrics['months_of_supply'].latest, 1, suffix=' 月'))}",
        f"• Pending: {esc(_fmt_opt(metrics['pending_sales'].latest, 0, suffix=' 套'))}",
        f"• Median DOM: {esc(_fmt_opt(metrics['median_dom'].latest, 0, suffix=' 天'))}",
        f"• 30Y 利率: {esc(_fmt_opt(rate.latest, 2, suffix='%'))}",
        f"• 中位价: {esc(_fmt_opt(metrics['median_sale_price'].latest, 0, prefix='$'))}",
    ]
    if p2a is not None:
        lines.append(f"• 吸收速度: {esc(_fmt_opt(p2a.latest, 1, suffix='%'))}")
    if be is not None:
        be_str = (
            _fmt_opt(be.latest, 1, suffix=" 年")
            if be.latest is not None
            else "> 30 年"
        )
        lines.append(f"• 盈亏平衡: {esc(be_str)}")

    if decision.alerts:
        lines.append("")
        lines.append("<b>已触发预警</b>")
        for alert in decision.alerts:
            lines.append(
                f"{esc(alert.emoji)} <b>{esc(alert.label)}</b>: {esc(alert.detail)}"
            )

    if zip_summaries:
        lines.append("")
        lines.append("<b>10 分学区 ZIP (3M rolling)</b>")
        for zc in config.TARGET_ZIPS:
            if zc not in zip_summaries:
                continue
            zm = zip_summaries[zc]["metrics"]
            zd = zip_decisions.get(zc) if zip_decisions else None
            emoji = zd.overall_emoji if zd else "•"
            lines.append(
                f"{esc(emoji)} <code>{esc(zc)}</code> {esc(config.TARGET_ZIPS[zc])}: "
                f"MOI {esc(_fmt_opt(zm['months_of_supply'].latest, 1))} | "
                f"DOM {esc(_fmt_opt(zm['median_dom'].latest, 0))} | "
                f"{esc(_fmt_opt(zm['median_sale_price'].latest, 0, prefix='$'))}"
            )

    if isinstance(listings_payload, dict):
        summary = listings_payload.get("summary") or {}
        items = listings_payload.get("listings") or []
        lines.append("")
        lines.append("<b>精选新盘与降价房源</b>")
        lines.append(
            f"匹配 {summary.get('total_matching', len(items))} 套 · "
            f"新盘 {summary.get('new_count', 0)} 套 · "
            f"降价 {summary.get('price_drop_count', 0)} 套"
        )
        for item in items[:5]:
            tag = (
                f"降价 -${item['price_drop_amount']:,}"
                if item.get("is_price_drop") and item.get("price_drop_amount")
                else ("新盘" if item.get("is_new") else "在售")
            )
            addr_text = esc(f"{item.get('zip_code', '')} {item.get('address', '')}")
            if item.get("property_url"):
                addr_html = f'<a href="{esc(str(item["property_url"]), quote=True)}">{addr_text}</a>'
            else:
                addr_html = addr_text
            lines.append(
                f"• [{esc(tag)}] {addr_html} — "
                f"{esc(_fmt_opt(item.get('list_price'), 0, prefix='$'))}"
            )

    if dashboard_url:
        lines.append("")
        lines.append(
            f'<a href="{esc(dashboard_url, quote=True)}">打开在线趋势看板 (GitHub Pages)</a>'
        )

    return {
        "chat_id": chat_id,
        "text": _truncate("\n".join(lines), 4000),
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }


def dispatch_webhooks(
    subject: str,
    housing_summary: dict[str, Any],
    mortgage_summary: dict[str, Any],
    decision: Any,
    *,
    zip_summaries: Optional[dict[str, dict[str, Any]]] = None,
    zip_decisions: Optional[dict[str, Any]] = None,
    listings_payload: Optional[dict[str, Any]] = None,
    dashboard_url: str = "",
    dry_run: bool = False,
    session: Optional[requests.Session] = None,
) -> dict[str, str]:
    """Send notifications to all configured webhook channels with fault isolation."""
    channels = get_configured_webhook_channels()
    if not channels:
        return {}

    if dry_run:
        logger.info("DRY_RUN=true — skipping webhook delivery for: %s", ", ".join(channels))
        return {ch: "dry_run" for ch in channels}

    own_session = session is None
    sess = session or requests.Session()
    results: dict[str, str] = {}

    try:
        for ch in channels:
            try:
                if ch == "discord":
                    url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
                    payload = build_discord_payload(
                        subject,
                        housing_summary,
                        mortgage_summary,
                        decision,
                        zip_summaries=zip_summaries,
                        zip_decisions=zip_decisions,
                        listings_payload=listings_payload,
                        dashboard_url=dashboard_url,
                    )
                    resp = sess.post(
                        url, json=payload, timeout=config.WEBHOOK_TIMEOUT_SECONDS
                    )
                    resp.raise_for_status()
                elif ch == "slack":
                    url = os.getenv("SLACK_WEBHOOK_URL", "").strip()
                    payload = build_slack_payload(
                        subject,
                        housing_summary,
                        mortgage_summary,
                        decision,
                        zip_summaries=zip_summaries,
                        zip_decisions=zip_decisions,
                        listings_payload=listings_payload,
                        dashboard_url=dashboard_url,
                    )
                    resp = sess.post(
                        url, json=payload, timeout=config.WEBHOOK_TIMEOUT_SECONDS
                    )
                    resp.raise_for_status()
                elif ch == "telegram":
                    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
                    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
                    url = f"https://api.telegram.org/bot{token}/sendMessage"
                    payload = build_telegram_payload(
                        chat_id,
                        subject,
                        housing_summary,
                        mortgage_summary,
                        decision,
                        zip_summaries=zip_summaries,
                        zip_decisions=zip_decisions,
                        listings_payload=listings_payload,
                        dashboard_url=dashboard_url,
                    )
                    resp = sess.post(
                        url, json=payload, timeout=config.WEBHOOK_TIMEOUT_SECONDS
                    )
                    resp.raise_for_status()
                results[ch] = "sent"
                logger.info("Webhook notification sent via %s.", ch)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Webhook notification failed for %s: %s", ch, exc)
                results[ch] = f"error: {exc}"
    finally:
        if own_session:
            sess.close()

    return results

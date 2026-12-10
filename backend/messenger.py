"""
BidScouter - Messaging / reporting (Telegram + WhatsApp share).
"""
from __future__ import annotations

import io
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Optional

import httpx
from sqlalchemy.orm import Session
from sqlalchemy import or_

from .database import Bid

logger = logging.getLogger("bidscouter.messenger")
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS_PATH = os.path.join(BASE_DIR, "config", "settings.json")


def load_settings() -> dict:
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def get_messaging_settings() -> dict:
    s = load_settings()
    m = s.get("messaging", {}) or {}
    m.setdefault("telegram", {})
    m.setdefault("whatsapp", {})
    tg = m["telegram"]
    tg.setdefault("enabled", False)
    tg.setdefault("bot_token", "")
    tg.setdefault("chat_id", "")
    tg.setdefault("auto_send_new_bids", False)
    wa = m["whatsapp"]
    wa.setdefault("enabled", True)  # link mode is always useful
    wa.setdefault("mode", "link")  # link | cloud
    wa.setdefault("phone_number_id", "")
    wa.setdefault("access_token", "")
    wa.setdefault("to", "")  # phone number in international format
    wa.setdefault("auto_send_new_bids", False)
    return m


def build_bids_report_summary(db: Session, *, days: int = 0, show_expired: bool = False,
                              deadline_from: str = "", deadline_to: str = "") -> str:
    now = datetime.utcnow()
    q = db.query(Bid)
    df = None
    dt = None
    try:
        if deadline_from:
            df = datetime.strptime(deadline_from.strip()[:10], "%Y-%m-%d")
        if deadline_to:
            dt = datetime.strptime(deadline_to.strip()[:10], "%Y-%m-%d")
    except Exception:
        df = df; dt = dt
    if df:
        q = q.filter(Bid.deadline != None, Bid.deadline >= df)
    if dt:
        end = dt + timedelta(days=1) - timedelta(seconds=1)
        q = q.filter(Bid.deadline != None, Bid.deadline <= end)
    if not df and not dt:
        if not show_expired:
            q = q.filter(or_(Bid.deadline == None, Bid.deadline >= now))
        if days > 0:
            q = q.filter(or_(Bid.deadline == None, Bid.deadline <= now + timedelta(days=days)))
    bids = q.order_by(Bid.deadline.asc().nullslast()).limit(20).all()
    total = q.count()
    lines = [
        "BidScouter - Garment Tender Report",
        f"Generated: {now.strftime('%Y-%m-%d %H:%M')} UTC",
        f"Matching bids: {total}",
        "",
    ]
    for i, b in enumerate(bids, 1):
        dl = b.deadline.strftime('%Y-%m-%d %H:%M') if b.deadline else "No deadline"
        lines.append(f"{i}. {b.title or '-'}")
        lines.append(f"   Org: {b.company or '-'} | Deadline: {dl}")
        if b.source_url:
            lines.append(f"   Link: {b.source_url}")
    if total > len(bids):
        lines.append(f"... and {total - len(bids)} more.")
    lines.append("")
    lines.append("Powered by GarmentFlow 2026 | Created by Enquzer Getachew")
    return "\n".join(lines)


def build_new_bids_message(new_count: int, site_name: str, bids: list[Bid] | None = None) -> str:
    lines = [
        f"BidScouter Alert: {new_count} new garment bid(s) found",
        f"Source: {site_name}",
        f"Time: {datetime.utcnow().strftime('%Y-%m-%d %H:%M')} UTC",
        "",
    ]
    for b in (bids or [])[:10]:
        dl = b.deadline.strftime('%Y-%m-%d %H:%M') if b.deadline else "No deadline"
        lines.append(f"- {b.title or '-'} ({dl})")
        if b.source_url:
            lines.append(f"  {b.source_url}")
    lines.append("")
    lines.append("Powered by GarmentFlow 2026")
    return "\n".join(lines)


def send_telegram_message(text: str, *, bot_token: str = "", chat_id: str = "") -> dict:
    cfg = get_messaging_settings()["telegram"]
    token = (bot_token or cfg.get("bot_token") or "").strip()
    chat = (chat_id or cfg.get("chat_id") or "").strip()
    if not token or not chat:
        return {"ok": False, "error": "Telegram bot token/chat_id not configured"}
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    with httpx.Client(timeout=30) as client:
        r = client.post(url, json={"chat_id": chat, "text": text[:4000], "disable_web_page_preview": False})
    try:
        data = r.json()
    except Exception:
        data = {"ok": False, "error": r.text[:500]}
    if r.status_code >= 400 or not data.get("ok"):
        return {"ok": False, "error": data.get("description") or data}
    return {"ok": True, "result": data.get("result")}


def send_telegram_document(file_bytes: bytes, filename: str, caption: str = "", *, bot_token: str = "", chat_id: str = "") -> dict:
    cfg = get_messaging_settings()["telegram"]
    token = (bot_token or cfg.get("bot_token") or "").strip()
    chat = (chat_id or cfg.get("chat_id") or "").strip()
    if not token or not chat:
        return {"ok": False, "error": "Telegram bot token/chat_id not configured"}
    url = f"https://api.telegram.org/bot{token}/sendDocument"
    with httpx.Client(timeout=60) as client:
        r = client.post(
            url,
            data={"chat_id": chat, "caption": caption[:1024]},
            files={"document": (filename, file_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
    try:
        data = r.json()
    except Exception:
        data = {"ok": False, "error": r.text[:500]}
    if r.status_code >= 400 or not data.get("ok"):
        return {"ok": False, "error": data.get("description") or data}
    return {"ok": True, "result": data.get("result")}


def build_whatsapp_link(text: str, to: str = "") -> str:
    from urllib.parse import quote
    msg = quote(text[:4000])
    phone = "".join(ch for ch in (to or "") if ch.isdigit())
    if phone:
        return f"https://wa.me/{phone}?text={msg}"
    return f"https://wa.me/?text={msg}"


def send_whatsapp_cloud_message(text: str, *, to: str = "", access_token: str = "", phone_number_id: str = "") -> dict:
    cfg = get_messaging_settings()["whatsapp"]
    token = (access_token or cfg.get("access_token") or "").strip()
    pnid = (phone_number_id or cfg.get("phone_number_id") or "").strip()
    dest = (to or cfg.get("to") or "").strip()
    if not token or not pnid or not dest:
        return {"ok": False, "error": "WhatsApp Cloud API not configured (access_token, phone_number_id, to)"}
    url = f"https://graph.facebook.com/v20.0/{pnid}/messages"
    headers = {"Authorization": f"Bearer {token}"}
    payload = {"messaging_product": "whatsapp", "to": dest, "type": "text", "text": {"body": text[:4000]}}
    with httpx.Client(timeout=30) as client:
        r = client.post(url, headers=headers, json=payload)
    try:
        data = r.json()
    except Exception:
        data = {"ok": False, "error": r.text[:500]}
    if r.status_code >= 400 or data.get("error"):
        return {"ok": False, "error": data.get("error") or data}
    return {"ok": True, "result": data}


def maybe_auto_notify_new_bids(db: Session, new_count: int, site_name: str):
    """Auto-send summary when new bids are found (if enabled)."""
    cfg = get_messaging_settings()
    tg = cfg.get("telegram", {})
    wa = cfg.get("whatsapp", {})
    if new_count <= 0:
        return
    bids = db.query(Bid).filter(Bid.source_site == site_name).order_by(Bid.created_at.desc()).limit(new_count).all()
    msg = build_new_bids_message(new_count, site_name, bids)

    if tg.get("enabled") and tg.get("auto_send_new_bids"):
        try:
            send_telegram_message(msg)
        except Exception as e:
            logger.warning(f"Telegram auto-send failed: {e}")

    if wa.get("enabled") and wa.get("auto_send_new_bids") and wa.get("mode") == "cloud":
        try:
            send_whatsapp_cloud_message(msg)
        except Exception as e:
            logger.warning(f"WhatsApp auto-send failed: {e}")

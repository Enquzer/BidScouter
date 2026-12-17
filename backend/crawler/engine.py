"""
BidScouter - Crawler Engine
Orchestrates all site crawlers, saves to DB, triggers notifications.
"""
import logging
import json
import os
import re
import threading
from datetime import datetime
from typing import List, Optional

from sqlalchemy.orm import Session
from ..database import SessionLocal, Bid, CrawlLog
from .sites import SITE_CRAWLERS
from .sites.base import BidData
from .sites.generic import GenericNewsCrawler

logger = logging.getLogger("bidscouter.engine")
CRAWL_LOCK = threading.Lock()

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SETTINGS_PATH = os.path.join(BASE_DIR, "config", "settings.json")


def load_settings() -> dict:
    with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def run_all_crawlers(notify_callback=None, *, allow_notifications: bool = True,
                     purge_expired: bool = True) -> dict:
    """Run all enabled site crawlers. Returns summary dict."""
    settings = load_settings()
    crawler_cfg = settings.get("crawler", {})
    credentials_list = settings.get("credentials", {}).get("sites", [])
    creds_map = {c["id"]: c for c in credentials_list}

    total_new = 0
    summary = {"sites": [], "total_new": 0, "errors": []}

    db: Session = SessionLocal()
    try:
        # 0. Clean out legacy/outdated bids from past months/years when requested.
        if purge_expired:
            now = datetime.utcnow()
            current_month_start = datetime(now.year, now.month, 1)
            purged = db.query(Bid).filter(
                Bid.deadline != None,
                Bid.deadline < current_month_start
            ).delete(synchronize_session=False)
            if purged:
                db.commit()
                logger.info(f"Purged {purged} outdated bids from prior periods.")

        # Built-in crawlers + any custom sites added in settings.
        jobs = []
        seen_ids = set()
        for site_id, CrawlerClass in SITE_CRAWLERS.items():
            seen_ids.add(site_id)
            jobs.append((site_id, CrawlerClass, creds_map.get(site_id, {}), CrawlerClass.site_name))
        for cred in credentials_list:
            sid = (cred.get("id") or "").strip()
            if not sid or sid in seen_ids:
                continue
            seen_ids.add(sid)
            jobs.append((sid, None, cred, (cred.get("name") or sid).strip()))

        for site_id, CrawlerClass, cred, site_name in jobs:
            if not cred.get("enabled", True):
                continue
            # Skip custom sites with no URL.
            if CrawlerClass is None and not (cred.get("url") or "").strip():
                continue

            log = CrawlLog(
                site_id=site_id,
                site_name=site_name,
                started_at=datetime.utcnow(),
                status="running",
            )
            db.add(log)
            db.commit()
            db.refresh(log)

            try:
                if CrawlerClass is None:
                    crawler = GenericNewsCrawler(cred, crawler_cfg)
                    crawler.site_id = site_id
                    crawler.site_name = site_name
                    crawler.base_url = (cred.get("url") or "").strip()
                else:
                    crawler = CrawlerClass(cred, crawler_cfg)
                    # Allow overriding URL/name from settings for built-in sites too.
                    if cred.get("url"):
                        crawler.base_url = cred["url"].strip()
                    if cred.get("name"):
                        crawler.site_name = cred["name"].strip()
                bids: List[BidData] = crawler.crawl()
                new_count = _save_bids(db, bids)
                total_new += new_count
                fees_updated = 0
                if site_id == "eprocurement":
                    # Also refresh existing e-GP records: the grouped listing can
                    # omit fee fields, while the public detail endpoint has them.
                    fees_updated = _refresh_existing_eprocurement_fees(db, crawler)

                log.finished_at = datetime.utcnow()
                log.status = "success"
                log.bids_found = len(bids)
                log.new_bids = new_count
                db.commit()

                site_summary = {
                    "site": site_name,
                    "found": len(bids),
                    "new": new_count,
                }
                if site_id == "eprocurement":
                    site_summary["fees_updated"] = fees_updated
                summary["sites"].append(site_summary)
                logger.info(
                    f"[{site_id}] Found {len(bids)} bids, {new_count} new; "
                    f"refreshed fees for {fees_updated} existing bids."
                    if site_id == "eprocurement"
                    else f"[{site_id}] Found {len(bids)} bids, {new_count} new."
                )

                if allow_notifications and new_count > 0 and notify_callback:
                    notify_callback(new_count, site_name)
                if allow_notifications and new_count > 0:
                    try:
                        from backend.messenger import maybe_auto_notify_new_bids
                        maybe_auto_notify_new_bids(db, new_count, site_name)
                    except Exception as me:
                        logger.warning(f"[{site_id}] Auto-message failed: {me}")

            except Exception as e:
                log.finished_at = datetime.utcnow()
                log.status = "error"
                log.error_message = str(e)
                db.commit()
                logger.error(f"[{site_id}] Crawler error: {e}", exc_info=True)
                summary["errors"].append({"site": site_id, "error": str(e)})

        summary["total_new"] = total_new
    finally:
        db.close()

    return summary


def _refresh_existing_eprocurement_fees(db: Session, crawler) -> int:
    """Refresh stored e-GP fee fields from the portal's public detail API."""
    bids = db.query(Bid).filter(Bid.source_site_id == "eprocurement").all()
    updated = 0
    try:
        with crawler.get_client() as client:
            for bid in bids:
                match = re.search(
                    r"/egp/bids/all/[^/]+/([0-9a-fA-F-]{36})/", bid.source_url or ""
                )
                if not match:
                    continue
                reg_fee, sec_amount, detail_desc = crawler._fetch_detail_info(client, "", match.group(1))
                changed = False
                if reg_fee is not None and bid.registration_fee != reg_fee:
                    bid.registration_fee = reg_fee
                    changed = True
                if sec_amount is not None and bid.bid_security_amount != sec_amount:
                    bid.bid_security_amount = sec_amount
                    changed = True
                if detail_desc and (not bid.description or len(detail_desc) > len(bid.description)):
                    bid.description = detail_desc
                    changed = True
                if changed:
                    updated += 1
        if updated:
            db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("Failed refreshing existing e-GP fee details: %s", exc)
    return updated


def _save_bids(db: Session, bids: List[BidData]) -> int:
    """Save bids to DB, return count of newly inserted."""
    new_count = 0
    for bid_data in bids:
        # Check for duplicate by bid_number, source_url, or (title + company)
        existing = None
        if bid_data.bid_number:
            existing = db.query(Bid).filter(Bid.bid_number == bid_data.bid_number).first()
        if not existing and bid_data.source_url:
            existing = db.query(Bid).filter(Bid.source_url == bid_data.source_url).first()
        if not existing and bid_data.title:
            existing = db.query(Bid).filter(
                Bid.title == bid_data.title,
                Bid.company == bid_data.company,
            ).first()

        if existing:
            changed = False
            # Update deadline if changed
            if bid_data.deadline and existing.deadline != bid_data.deadline:
                existing.deadline = bid_data.deadline
                changed = True
            # Update source_url to latest Angular route
            if bid_data.source_url and existing.source_url != bid_data.source_url:
                existing.source_url = bid_data.source_url
                existing.link_status = "ok"
                changed = True
            # Update fee fields when newly populated or corrected (fixes previously wrong/empty values)
            if bid_data.registration_fee and existing.registration_fee != bid_data.registration_fee:
                existing.registration_fee = bid_data.registration_fee
                changed = True
            if bid_data.bid_security_amount and existing.bid_security_amount != bid_data.bid_security_amount:
                existing.bid_security_amount = bid_data.bid_security_amount
                changed = True
            if bid_data.bid_security_type and existing.bid_security_type != bid_data.bid_security_type:
                existing.bid_security_type = bid_data.bid_security_type
                changed = True
            if bid_data.description and existing.description != bid_data.description:
                existing.description = bid_data.description
                changed = True
            if changed:
                db.commit()
            continue

        # Insert new bid
        new_bid = Bid(**bid_data.to_dict(), is_new=True, reminder_sent=False, link_status="valid")
        db.add(new_bid)
        new_count += 1

    if new_count > 0:
        db.commit()

    return new_count


def check_reminders(notify_callback=None):
    """Check for bids whose deadline is within 30 hours and send reminder."""
    from datetime import timedelta
    db: Session = SessionLocal()
    try:
        settings = load_settings()
        hours = settings.get("notifications", {}).get("reminder_hours_before", 30)
        now = datetime.utcnow()
        threshold = now + timedelta(hours=hours)

        due_bids = db.query(Bid).filter(
            Bid.deadline != None,
            Bid.deadline <= threshold,
            Bid.deadline >= now,
            Bid.reminder_sent == False,
        ).all()

        for bid in due_bids:
            if notify_callback:
                hours_left = (bid.deadline - now).total_seconds() / 3600
                notify_callback(bid, hours_left)
            bid.reminder_sent = True

        if due_bids:
            db.commit()
    finally:
        db.close()

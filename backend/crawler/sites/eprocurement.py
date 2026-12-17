"""
BidScouter - Ethiopian Electronic Government Procurement (e-GP) Crawler
Portal: https://production.egp.gov.et/egp/home
API: https://production.egp.gov.et/po-gw/cms-v2/api/sourcing/get-grouped-sourcing
Auth: https://production.egp.gov.et/auth/connect/token
"""
import logging
import re
from datetime import datetime
from typing import List, Optional
import httpx
from .base import (
    BaseCrawler, BidData, is_garment_related, detect_category,
    extract_amount, extract_amount_near_keyword, extract_security_type,
    extract_phones, extract_emails, parse_date
)

logger = logging.getLogger("bidscouter.crawler.eprocurement")


EXCLUDED_LOT_KEYWORDS = [
    "reagent", "chemical", "spare part", "stationery", "stationary",
    "furniture", "office equipment", "cleaning", "sanitary",
    "vehicle", "tyre", "tire", "computer", "printer", "network",
    "rent service", "maintenance service", "drug", "medicine",
    "building", "construction"
]


class EProcurementCrawler(BaseCrawler):
    site_id = "eprocurement"
    site_name = "Ethiopian e-GP Portal (production.egp.gov.et)"
    base_url = "https://production.egp.gov.et"
    api_gateway = "https://production.egp.gov.et/po-gw"
    auth_url = "https://production.egp.gov.et/auth/connect/token"

    def crawl(self) -> List[BidData]:
        results = []
        auth_headers = dict(self.headers)
        auth_headers.update({
            "Origin": "https://production.egp.gov.et",
            "Referer": "https://production.egp.gov.et/egp/home",
            "Accept": "application/json, text/plain, */*",
        })

        client = httpx.Client(
            headers=auth_headers,
            timeout=self.timeout,
            follow_redirects=True,
            verify=False,
        )

        token = None
        self._detail_cache = {}
        try:
            # 1. Login if user credentials provided
            if self.username and self.password:
                token = self._login(client)
                if token:
                    client.headers["Authorization"] = f"Bearer {token}"
                    logger.info(f"[{self.site_id}] Authenticated as {self.username}")
                else:
                    logger.warning(f"[{self.site_id}] Authentication failed for {self.username}")

            # 2. Fetch Published and Active tenders from live e-GP Gateway API
            api_endpoint = f"{self.api_gateway}/cms-v2/api/sourcing/get-grouped-sourcing"
            
            # Target current month and upcoming tenders
            now = datetime.utcnow()
            current_month_start = f"{now.year}-{now.month:02d}-01"
            page_size = 50
            max_pages = 25  # up to 1,250 active tenders

            # Pass 1: Active & upcoming tenders (submissionDeadline >= start of current month)
            # Ordered by newest invitation date first
            for page in range(max_pages):
                skip = page * page_size
                params = {
                    "skip": skip,
                    "top": page_size,
                    "type": "PublishedTender",
                    "orderBy[0].field": "invitationDate",
                    "orderBy[0].direction": "desc",
                    "filter[0][0].field": "submissionDeadline",
                    "filter[0][0].operator": ">=",
                    "filter[0][0].value": current_month_start,
                }
                try:
                    r = client.get(api_endpoint, params=params)
                    if r.status_code != 200:
                        logger.warning(f"[{self.site_id}] e-GP active query page {page} status {r.status_code}")
                        break
                    
                    data = r.json()
                    items = data.get("items", [])
                    if not items:
                        break

                    for pkg in items:
                        bids = self._parse_package(pkg, min_date_str=current_month_start, client=client)
                        results.extend(bids)

                except Exception as ex:
                    logger.warning(f"[{self.site_id}] Error fetching active page {page}: {ex}")
                    break

        finally:
            client.close()

        # Deduplicate
        seen = set()
        unique = []
        for b in results:
            key = (b.bid_number or b.title) + str(b.company)
            if key not in seen:
                seen.add(key)
                unique.append(b)

        logger.info(f"[{self.site_id}] Crawled {len(unique)} garment bids from e-GP.")
        return unique

    def _login(self, client: httpx.Client) -> Optional[str]:
        """Authenticate with e-GP IdentityServer4 endpoint."""
        try:
            data = {
                "grant_type": "password",
                "client_id": "skoruba_identity_admin",
                "client_secret": "skoruba_admin_client_secret",
                "username": self.username,
                "password": self.password,
                "scope": "openid profile",
            }
            r = client.post(self.auth_url, data=data, timeout=12)
            if r.status_code == 200:
                res = r.json()
                return res.get("access_token")
            else:
                logger.warning(f"[{self.site_id}] Login HTTP {r.status_code}: {r.text[:200]}")
                return None
        except Exception as e:
            logger.warning(f"[{self.site_id}] Login exception: {e}")
            return None

    def _parse_package(
        self, pkg: dict, min_date_str: Optional[str] = None, client: Optional[httpx.Client] = None
    ) -> List[BidData]:
        """Extract garment-related BidData from an e-GP sourcing package."""
        bids = []
        pkg_id = pkg.get("packageId", "")
        pkg_inv_date = self._parse_iso_date(pkg.get("invitationDate"))
        
        results = pkg.get("result", [])
        for lot in results:
            lot_name = lot.get("lotName", "") or ""
            lot_desc = lot.get("lotDescription", "") or ""
            proc_cat = lot.get("procurementCategory", "") or ""

            # Skip explicitly non-garment lots
            lot_name_lower = lot_name.lower()
            if any(ex in lot_name_lower for ex in EXCLUDED_LOT_KEYWORDS):
                continue
            
            pkg_info = lot.get("packageInformation") or {}
            pkg_name = pkg_info.get("name", "") or ""
            pkg_desc = pkg_info.get("description", "") or ""

            # Filter garment related: check lot-level text first to avoid multi-lot spillover
            lot_text = f"{lot_name} {lot_desc}"
            if is_garment_related(lot_text):
                full_text = f"{lot_text} {pkg_name} {pkg_desc} {proc_cat}"
            elif is_garment_related(f"{pkg_name} {pkg_desc}") and (lot_name.strip().lower().startswith("lot") or len(lot_name.strip()) <= 10):
                full_text = f"{lot_text} {pkg_name} {pkg_desc} {proc_cat}"
            else:
                continue

            bid = BidData()
            bid.source_site = self.site_name
            bid.source_site_id = self.site_id
            bid.category = detect_category(full_text)
            bid.title = (lot_name or pkg_name or full_text[:120]).strip()
            bid.raw_text = full_text[:3000]

            # Initial description from listing payload (lotDescription / package description)
            lot_desc_clean = self._clean_text(lot_desc)
            pkg_desc_clean = self._clean_text(pkg_desc)
            initial_desc_parts = []
            for part in (lot_desc_clean, pkg_desc_clean):
                if part and part.lower() != bid.title.lower() and part not in initial_desc_parts:
                    initial_desc_parts.append(part)
            bid.description = " — ".join(initial_desc_parts) if initial_desc_parts else (lot_desc_clean or pkg_desc_clean)

            # Reference No
            ref_no = (
                lot.get("procurementReferenceNo") or
                lot.get("lotReferenceNo") or
                pkg_info.get("reference_no") or ""
            )
            bid.bid_number = ref_no

            # Company / Procuring Entity
            entity = (
                lot.get("procuringEntity") or
                pkg_info.get("procuring_entity") or ""
            )
            if not entity:
                branch = pkg_info.get("branch", {}).get("name", {})
                if isinstance(branch, dict):
                    entity = branch.get("en") or branch.get("am") or ""
                elif isinstance(branch, str):
                    entity = branch
            bid.company = entity

            # Posted date
            inv_date = (
                lot.get("invitationDate") or
                pkg_info.get("invitation_date") or
                pkg.get("invitationDate")
            )
            bid.posted_date = self._parse_iso_date(inv_date) or pkg_inv_date

            # Deadline
            deadline_str = (
                lot.get("submissionDeadline") or
                pkg_info.get("submission_deadline")
            )
            bid.deadline = self._parse_iso_date(deadline_str)

            # Enforce current & upcoming month cutoff
            if min_date_str:
                try:
                    cutoff = datetime.fromisoformat(min_date_str)
                    if bid.deadline and bid.deadline < cutoff:
                        continue
                    if not bid.deadline and bid.posted_date and bid.posted_date < cutoff:
                        continue
                except Exception:
                    pass

            # Bid Security Amount — check lot & package level, use keyword-aware parsing
            sec_amt = (
                lot.get("bid_security_amount")
                or lot.get("security_amount")
                or pkg_info.get("bid_security_amount")
                or pkg_info.get("security_amount")
                or ""
            )
            if sec_amt not in (None, ""):
                bid.bid_security_amount = self._coerce_amount(sec_amt)

            # If still missing, try keyword-aware extraction from full text
            if not bid.bid_security_amount:
                bid.bid_security_amount = extract_amount_near_keyword(
                    full_text,
                    ["bid security", "security amount", "bid security amount",
                     "security deposit", "performance security"],
                )

            # Document / Participation Fee (registration_fee) — check both lot & package level
            reg_fee = (
                lot.get("documentFee")
                or lot.get("document_fee")
                or lot.get("participationFee")
                or lot.get("participation_fee")
                or lot.get("registrationFee")
                or lot.get("registration_fee")
                or lot.get("tenderDocumentFee")
                or lot.get("tender_document_fee")
                or lot.get("bidDocumentPrice")
                or lot.get("bid_document_price")
                or lot.get("docFee")
                or lot.get("doc_fee")
                or lot.get("tenderFee")
                or lot.get("tender_fee")
                or pkg_info.get("documentFee")
                or pkg_info.get("document_fee")
                or pkg_info.get("participationFee")
                or pkg_info.get("participation_fee")
                or pkg_info.get("registrationFee")
                or pkg_info.get("registration_fee")
                or pkg_info.get("tenderDocumentFee")
                or pkg_info.get("tender_document_fee")
                or pkg_info.get("bidDocumentPrice")
                or pkg_info.get("bid_document_price")
                or pkg_info.get("docFee")
                or pkg_info.get("doc_fee")
                or pkg_info.get("tenderFee")
                or pkg_info.get("tender_fee")
                or ""
            )
            if reg_fee not in (None, ""):
                bid.registration_fee = self._coerce_amount(reg_fee)

            # If participation fee still missing, try keyword-aware extraction from full text
            if not bid.registration_fee:
                bid.registration_fee = extract_amount_near_keyword(
                    full_text,
                    ["participation fee", "document fee", "registration fee",
                     "bid document price", "tender fee", "tender document fee",
                     "doc fee", "document price", "fee"],
                )

            # The public listing omits fees or rich description on some tenders.
            # Fetch the same detail endpoint used by the portal to enrich fees & description.
            lot_in_pkg_id = lot.get("lotInPackageId") or lot.get("id") or lot.get("lotId") or ""
            detail_reg, detail_sec, detail_desc = self._fetch_detail_info(
                client,
                pkg_id,
                lot_in_pkg_id,
            )
            if detail_reg and not bid.registration_fee:
                bid.registration_fee = detail_reg
            if detail_sec and not bid.bid_security_amount:
                bid.bid_security_amount = detail_sec
            if detail_desc:
                bid.description = self._merge_descriptions(bid.description, detail_desc, bid.title)

            # Ensure description is never empty if we have useful metadata
            if not bid.description:
                meta_parts = [p for p in (proc_cat, lot.get("method"), lot.get("marketPlace")) if p]
                bid.description = " • ".join(str(p).strip() for p in meta_parts) if meta_parts else bid.title

            # Store fee info in raw_text so Excel smart-parser can find it even if DB field was empty before
            fee_notes = []
            if bid.registration_fee and bid.registration_fee > 0:
                fee_notes.append(f"Participation Fee: ETB {bid.registration_fee:,.2f}")
            if bid.bid_security_amount and bid.bid_security_amount > 0:
                fee_notes.append(f"Bid Security: ETB {bid.bid_security_amount:,.2f} ({bid.bid_security_type or 'CPO'})")
            if fee_notes:
                bid.raw_text = (bid.raw_text or "") + " | " + " | ".join(fee_notes)

            # Bid Security Type
            forms = pkg_info.get("bid_security_form") or []
            if isinstance(forms, list) and forms:
                bid.bid_security_type = ", ".join(str(f) for f in forms if f)
            if not bid.bid_security_type:
                bid.bid_security_type = extract_security_type(full_text)
            if not bid.bid_security_type:
                bid.bid_security_type = "CPO / Bank Guarantee"

            # Address & Contact
            addr = pkg_info.get("address") or {}
            town = addr.get("town") or ""
            street = addr.get("street") or ""
            country = addr.get("country") or "Ethiopia"
            bid.location = f"{town}, {street}, {country}".strip(", ")

            tel = addr.get("telephone") or {}
            if isinstance(tel, dict):
                code = tel.get("code") or "+251"
                num = tel.get("number") or ""
                bid.contact_phone = f"{code} {num}".strip() if num else ""
            elif isinstance(tel, str):
                bid.contact_phone = tel

            bid.contact_email = addr.get("email") or ""

            # Direct URL to the bid on production e-GP Angular portal:
            # Route: /egp/bids/all/{sourceApplication}/{id}/{open|closed}
            source_app = (lot.get("sourceApplication") or "Purchasing").strip()
            source_app_slug = {
                "Tendering": "tendering",
                "Purchasing": "purchasing",
                "Auctioning": "auctioning",
                "Prequalification": "prequalification",
            }.get(source_app, source_app.lower())

            if source_app_slug == "purchasing":
                target_id = lot.get("sourceId") or lot.get("lotInPackageId") or lot.get("lotId") or pkg_id
            else:
                target_id = lot.get("lotInPackageId") or lot.get("lotId") or lot.get("sourceId") or pkg_id

            is_submittable = lot.get("isSubmittable")
            if is_submittable is None:
                is_open = (bid.deadline is None or bid.deadline > datetime.utcnow())
            else:
                is_open = bool(is_submittable)
            status_slug = "open" if is_open else "closed"

            if target_id and source_app_slug:
                bid.source_url = f"https://production.egp.gov.et/egp/bids/all/{source_app_slug}/{target_id}/{status_slug}"
            else:
                bid.source_url = "https://production.egp.gov.et/egp/bids/all"

            bids.append(bid)

        return bids

    # ── Detail-page API scraper ─────────────────────────────────────────
    def _fetch_detail_fees(
        self, client: httpx.Client, pkg_id: str, lot_in_package_id: str
    ) -> tuple[Optional[float], Optional[float]]:
        """Backward-compatible wrapper returning (reg_fee, sec_amt)."""
        reg_fee, sec_amt, _ = self._fetch_detail_info(client, pkg_id, lot_in_package_id)
        return reg_fee, sec_amt

    def _fetch_detail_info(
        self, client: httpx.Client, pkg_id: str, lot_in_package_id: str
    ) -> tuple[Optional[float], Optional[float], str]:
        """Fetch the public tender detail payload used by the e-GP Angular page."""
        cache_key = lot_in_package_id or pkg_id
        cache = getattr(self, "_detail_cache", None)
        if cache is not None and cache_key and cache_key in cache:
            return cache[cache_key]

        urls = []
        if lot_in_package_id:
            urls.append(
                f"{self.base_url}/po-gw/tendering-merger/api/packages/"
                f"get-public-packages-by-lot-in-package-id/{lot_in_package_id}"
            )
        # Fallbacks for other e-GP variants.
        if pkg_id:
            urls.append(f"{self.api_gateway}/cms-v2/api/sourcing/get-sourcing-by-id/{pkg_id}")
        if lot_in_package_id:
            urls.extend([
                f"{self.api_gateway}/cms-v2/api/sourcing/get-sourcing-by-id/{lot_in_package_id}",
                f"{self.api_gateway}/cms-v2/api/lot/get-lot-by-id/{lot_in_package_id}",
            ])

        best_reg: Optional[float] = None
        best_sec: Optional[float] = None
        best_desc: str = ""

        for url in urls:
            try:
                r = client.get(url, timeout=10)
                if r.status_code != 200:
                    continue
                data = r.json()
                package_info = data.get("packageInformation", {}) if isinstance(data, dict) else {}
                reg_fee = self._coerce_amount(package_info.get("participationFee"))
                sec_amt = self._coerce_amount(package_info.get("bidSecurityAmount"))
                if reg_fee is None or sec_amt is None:
                    nested_reg, nested_sec = self._extract_fees_from_json(data)
                    reg_fee = reg_fee if reg_fee is not None else nested_reg
                    sec_amt = sec_amt if sec_amt is not None else nested_sec
                if reg_fee is not None and best_reg is None:
                    best_reg = reg_fee
                if sec_amt is not None and best_sec is None:
                    best_sec = sec_amt

                desc = self._extract_detail_description(data, lot_in_package_id)
                if desc and not best_desc:
                    best_desc = desc

                if best_reg is not None or best_sec is not None or best_desc:
                    break
            except Exception as exc:
                logger.debug("e-GP detail request failed for %s: %s", url, exc)

        result = (best_reg, best_sec, best_desc)
        if cache is not None and cache_key:
            cache[cache_key] = result
        return result

    @staticmethod
    def _clean_text(value: object) -> str:
        if not value:
            return ""
        text = re.sub(r"<[^>]+>", " ", str(value))
        text = re.sub(r"\s+", " ", text).strip()
        return text

    def _extract_detail_description(self, data: object, lot_in_package_id: str = "") -> str:
        """Extract structured description from e-GP detail JSON."""
        if not isinstance(data, dict):
            return ""

        parts: list[str] = []
        pkg_info = data.get("packageInformation") or {}
        if isinstance(pkg_info, dict):
            for key in ("packageDescription", "description"):
                val = self._clean_text(pkg_info.get(key))
                if val and val not in parts:
                    parts.append(val)

        # Match the specific lot when possible
        lots = data.get("lots") or []
        target_lot = None
        if isinstance(lots, list) and lots:
            for item in lots:
                if isinstance(item, dict) and lot_in_package_id and item.get("lotInPackageId") == lot_in_package_id:
                    target_lot = item
                    break
            if target_lot is None and isinstance(lots[0], dict):
                target_lot = lots[0]

        if isinstance(target_lot, dict):
            lot_info = target_lot.get("lotInformation") or {}
            if isinstance(lot_info, dict):
                lot_desc = self._clean_text(lot_info.get("description"))
                obj_proc = self._clean_text(lot_info.get("objectOfProcurement"))
                for val in (lot_desc, obj_proc):
                    if val and all(val.lower() not in p.lower() for p in parts):
                        parts.append(val)

        # Procurement classification title (e.g. "Uniforms, Clothing, Bedding")
        classifications = data.get("procurementClassification") or []
        if isinstance(classifications, list):
            for cls_item in classifications[:2]:
                if not isinstance(cls_item, dict):
                    continue
                title_obj = cls_item.get("title")
                cls_title = ""
                if isinstance(title_obj, dict):
                    cls_title = self._clean_text(title_obj.get("en") or title_obj.get("am"))
                elif isinstance(title_obj, str):
                    cls_title = self._clean_text(title_obj)
                if cls_title and all(cls_title.lower() not in p.lower() for p in parts):
                    parts.append(cls_title)

        # Market / Method / Category summary
        if isinstance(pkg_info, dict):
            meta = [
                self._clean_text(pkg_info.get("procurementCategory")),
                self._clean_text(pkg_info.get("procurementMethod")),
                self._clean_text(pkg_info.get("marketType")),
            ]
            meta = [m for m in meta if m]
            if meta:
                meta_str = " / ".join(meta)
                if all(meta_str.lower() not in p.lower() for p in parts):
                    parts.append(meta_str)

        return " • ".join(parts)[:600]

    @staticmethod
    def _merge_descriptions(existing: str, detail: str, title: str = "") -> str:
        """Merge listing & detail descriptions cleanly without duplicating title."""
        if not detail:
            return existing
        if not existing:
            return detail
        # Prefer detail when it adds more info than existing
        if existing.lower() in detail.lower():
            return detail[:600]
        if detail.lower() in existing.lower():
            return existing[:600]
        if title and existing.strip().lower() == title.strip().lower():
            return detail[:600]
        return f"{existing} • {detail}"[:600]

    @staticmethod
    def _coerce_amount(value: object) -> Optional[float]:
        """Convert numeric, formatted, or {amount, currency} fee values to float."""
        if isinstance(value, dict):
            for key in ("amount", "value", "feeAmount", "securityAmount"):
                if key in value:
                    return EProcurementCrawler._coerce_amount(value[key])
            return None
        if value is None or value == "":
            return None
        try:
            return float(str(value).replace(",", "").strip())
        except (ValueError, TypeError):
            return extract_amount(str(value))

    def _extract_fees_from_json(self, obj: object) -> tuple[Optional[float], Optional[float]]:
        """Recursively search JSON for participation fee & bid security amount."""
        reg_fee: Optional[float] = None
        sec_amt: Optional[float] = None
        fee_keywords = {
            "documentfee", "document_fee", "participationfee", "participation_fee",
            "registrationfee", "registration_fee", "tenderdocumentfee", "tender_document_fee",
            "biddocumentprice", "bid_document_price", "docfee", "doc_fee", "tenderfee", "tender_fee",
        }
        sec_keywords = {
            "bidsecurityamount", "bid_security_amount", "securityamount", "security_amount",
        }
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = k.lower()
                if kl in fee_keywords and reg_fee is None:
                    reg_fee = self._coerce_amount(v)
                if kl in sec_keywords and sec_amt is None:
                    sec_amt = self._coerce_amount(v)
                r2, s2 = self._extract_fees_from_json(v)
                if reg_fee is None:
                    reg_fee = r2
                if sec_amt is None:
                    sec_amt = s2
        elif isinstance(obj, list):
            for item in obj:
                r2, s2 = self._extract_fees_from_json(item)
                if reg_fee is None:
                    reg_fee = r2
                if sec_amt is None:
                    sec_amt = s2
        return reg_fee, sec_amt

    def _parse_iso_date(self, s: Optional[str]) -> Optional[datetime]:
        if not s:
            return None
        # Clean ISO date like '2026-10-22T05:30:00Z' or '2022-11-17T10:00:00Z'
        try:
            cleaned = s.replace("Z", "+00:00")
            if "." in cleaned and "+" in cleaned:
                # remove fractional seconds
                base, rest = cleaned.split(".", 1)
                tz = rest[rest.find("+"):]
                cleaned = f"{base}{tz}"
            return datetime.fromisoformat(cleaned).replace(tzinfo=None)
        except Exception:
            return parse_date(str(s)[:10])

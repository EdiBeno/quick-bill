import os
import json
import base64
import secrets
from datetime import datetime
from flask import Blueprint, request, jsonify, render_template, session
from flask_login import login_required, current_user

pos_bp = Blueprint("pos_bp", __name__, url_prefix="/pos")

Z_REPORTS_BASE_DIR = "/data/z_reports"


def _get_pos_models():
    import sys
    if "__main__" in sys.modules and hasattr(sys.modules["__main__"], "Company"):
        return sys.modules["__main__"]
    if "main" in sys.modules:
        return sys.modules["main"]
    import main as m
    return m


def _resolve_active_company_id(m):
    if session.get("owner_access") or getattr(current_user, "role", "") == "owner":
        return int(getattr(m, "OWNER_COMPANY_ID", 1))
    cid = getattr(current_user, "company_id", None)
    return int(cid) if cid else None


def _is_us_region(m, company_id):
    comp = m.db.session.get(m.Company, int(company_id))
    return ((getattr(comp, "app_region", "IL") or "IL").upper() == "US") or (session.get("app_region") == "US")


def _load_company_z_reports(company_id, query_text=""):
    comp_dir = os.path.join(Z_REPORTS_BASE_DIR, str(company_id))
    if not os.path.isdir(comp_dir):
        return []

    q = (query_text or "").strip().lower()
    reports = []

    for fname in sorted(os.listdir(comp_dir), reverse=True):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(comp_dir, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not q or q in json.dumps(data, ensure_ascii=False).lower():
                reports.append(data)
        except Exception:
            continue

    return reports


@pos_bp.route("/api/z_report", methods=["POST"])
def api_ingest_z_report():
    """
    Isolated endpoint for Tabit / Square / Verifone / any POS Z-Report via n8n.
    Saves centralized JSON in /data/z_reports/<company_id>/ and records 1 daily income row.
    """
    m = _get_pos_models()
    try:
        auth_header = (request.headers.get("X-API-Key") or "").strip()
        expected_key = (getattr(m, "N8N_API_KEY", None) or os.environ.get("N8N_API_KEY", "")).strip()
        if not expected_key or not secrets.compare_digest(auth_header, expected_key):
            return jsonify({"error": "Unauthorized API Access"}), 401

        data = request.get_json(silent=True) or {}
        try:
            company_id = int(data.get("company_id") or getattr(m, "OWNER_COMPANY_ID", 1))
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid company_id"}), 400

        company_obj = m.db.session.get(m.Company, company_id)
        if not company_obj:
            return jsonify({"error": "Company not found"}), 404

        is_us = ((getattr(company_obj, "app_region", "IL") or "IL").upper() == "US")
        pos_source = str(data.get("pos_source") or "POS").strip()
        z_block = data.get("z_report") if isinstance(data.get("z_report"), dict) else data
        payments = z_block.get("payments_breakdown") if isinstance(z_block.get("payments_breakdown"), dict) else {}

        z_number = str(z_block.get("z_number") or data.get("z_number") or "").strip()
        if not z_number:
            z_number = f"Z-{datetime.now().strftime('%Y%m%d-%H%M%S')}"

        safe_z_file = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in z_number)
        comp_dir = os.path.join(Z_REPORTS_BASE_DIR, str(company_id))
        os.makedirs(comp_dir, exist_ok=True)
        json_path = os.path.join(comp_dir, f"{safe_z_file}.json")

        # Duplicate guard by Z-number per company
        if os.path.exists(json_path):
            return jsonify({
                "status": "duplicate",
                "z_number": z_number,
                "message": "This Z-Report was already recorded"
            }), 200

        total_with_vat = round(float(z_block.get("total_with_vat") or z_block.get("total") or 0.0), 2)
        vat_amount = round(float(z_block.get("vat_amount") or z_block.get("tax") or 0.0), 2)
        total_before_vat = round(float(z_block.get("total_before_vat") or (total_with_vat - vat_amount)), 2)

        if total_with_vat <= 0 and total_before_vat <= 0:
            return jsonify({"error": "Z-Report total must be greater than 0"}), 400

        raw_date = str(z_block.get("date") or data.get("date") or "").strip()
        parsed_date = None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y", "%m-%d-%Y"):
            try:
                parsed_date = datetime.strptime(raw_date, fmt).date()
                break
            except ValueError:
                continue
        if not parsed_date:
            parsed_date = datetime.today().date()

        cash_amt = round(float(payments.get("cash") or 0.0), 2)
        card_amt = round(float(payments.get("credit_card") or 0.0), 2)
        bit_amt = round(float(payments.get("bit_online") or 0.0), 2)
        wolt_amt = round(float(payments.get("wolt_tenbis") or 0.0), 2)
        receipts_count = int(float(z_block.get("receipts_count") or 0))
        receipt_numbers = data.get("receipt_numbers") if isinstance(data.get("receipt_numbers"), list) else []
        receipts = (
            data.get("receipts") if isinstance(data.get("receipts"), list)
            else (z_block.get("receipts") if isinstance(z_block.get("receipts"), list) else [])
        )
        sold_items = data.get("sold_items") if isinstance(data.get("sold_items"), list) else []

        # Save original PDF/CSV attachment if sent from n8n
        attachment_rel = ""
        file_b64 = str(data.get("file_base64") or "").strip()
        raw_fname = str(data.get("file_name") or "").strip()
        if file_b64:
            try:
                if "," in file_b64 and file_b64.startswith("data:"):
                    file_b64 = file_b64.split(",", 1)[-1]
                fbytes = base64.b64decode(file_b64)
                ext = os.path.splitext(raw_fname)[-1].lower()
                if ext not in (".pdf", ".csv", ".xlsx", ".png", ".jpg", ".jpeg"):
                    ext = ".pdf"
                safe_att = f"z_{safe_z_file}_{secrets.token_hex(3)}{ext}"
                if is_us:
                    up_dir = os.path.join(m.app.root_path, "static", "uploads")
                    os.makedirs(up_dir, exist_ok=True)
                    with open(os.path.join(up_dir, safe_att), "wb") as f:
                        f.write(fbytes)
                    attachment_rel = safe_att
                else:
                    disk_p, rel_p = m.get_transaction_upload_path(safe_att, company_id)
                    with open(disk_p, "wb") as f:
                        f.write(fbytes)
                    attachment_rel = rel_p
            except Exception as att_err:
                print(f"⚠ POS Z-Report attachment skipped: {att_err}")

        # Build clean summary description for ledger search
        if is_us:
            desc_line = (
                f"{pos_source} {z_number} | Cash: ${cash_amt:,.2f} | Card: ${card_amt:,.2f}"
                + (f" | Online: ${bit_amt:,.2f}" if bit_amt > 0 else "")
                + (f" ({receipts_count} receipts)" if receipts_count > 0 else "")
            )
            from us_app.models import USTransaction
            last_us = USTransaction.query.filter_by(company_id=company_id).order_by(USTransaction.local_id.desc()).first()
            next_us_lid = (int(last_us.local_id) if (last_us and last_us.local_id) else 0) + 1
            new_tx = USTransaction(
                company_id=company_id,
                local_id=next_us_lid,
                tx_date=parsed_date.strftime("%m/%d/%Y"),
                tx_type="income",
                category=f"{pos_source} Daily Z-Report",
                description=desc_line,
                amount=total_before_vat if total_before_vat > 0 else total_with_vat,
                payment_method="POS Batch",
                reference=z_number,
                source="pos_z_report",
                attachment_path=attachment_rel,
            )
            m.db.session.add(new_tx)
            m.db.session.commit()
            created_tx_id = new_tx.id
        else:
            desc_line = (
                f"{pos_source} {z_number} | מזומן: ₪{cash_amt:,.2f} | אשראי: ₪{card_amt:,.2f}"
                + (f" | ביט: ₪{bit_amt:,.2f}" if bit_amt > 0 else "")
                + (f" | וולט: ₪{wolt_amt:,.2f}" if wolt_amt > 0 else "")
                + (f" ({receipts_count} קבלות)" if receipts_count > 0 else "")
            )
            max_loc = m.db.session.query(m.db.func.max(m.Transaction.local_id)).filter(
                m.Transaction.company_id == company_id
            ).scalar()
            next_lid = (max_loc or 0) + 1
            new_tx = m.Transaction(
                company_id=company_id,
                local_id=next_lid,
                date=parsed_date,
                description=desc_line,
                amount=total_before_vat if total_before_vat > 0 else total_with_vat,
                vat_amount=vat_amount,
                type="income",
                category_id=None,
                attachment_path=attachment_rel,
                cost_price_at_time=0.0,
                quantity=1,
            )
            m.db.session.add(new_tx)
            m.db.session.commit()
            created_tx_id = new_tx.id

        # Save centralized JSON record for full drill-down & internal receipt search
        central_record = {
            "company_id": company_id,
            "region": "US" if is_us else "IL",
            "pos_source": pos_source,
            "z_number": z_number,
            "date": parsed_date.strftime("%m/%d/%Y" if is_us else "%d/%m/%Y"),
            "transaction_id": created_tx_id,
            "totals": {
                "before_vat": total_before_vat,
                "vat_amount": vat_amount,
                "with_vat": total_with_vat,
                "receipts_count": receipts_count,
            },
            "payments": {
                "cash": cash_amt,
                "credit_card": card_amt,
                "bit_online": bit_amt,
                "wolt_tenbis": wolt_amt,
            },
            "receipt_numbers": receipt_numbers,
            "receipts": receipts,
            "sold_items": sold_items,
            "attachment_path": attachment_rel,
            "created_at": datetime.utcnow().isoformat() + "Z",
        }

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(central_record, f, ensure_ascii=False, indent=2)

        m.db.session.close()
        return jsonify({
            "status": "success",
            "z_number": z_number,
            "pos_source": pos_source,
            "transaction_id": created_tx_id,
            "region": "US" if is_us else "IL",
        }), 201

    except Exception as e:
        m.db.session.rollback()
        return jsonify({"error": str(e)}), 500


@pos_bp.route("/dashboard", methods=["GET"])
@login_required
def pos_dashboard():
    m = _get_pos_models()
    cid = _resolve_active_company_id(m)
    if not cid:
        return "Access Denied", 401

    is_us = _is_us_region(m, cid)
    search_q = (request.args.get("q") or "").strip()
    reports = _load_company_z_reports(cid, search_q)
    company_obj = m.db.session.get(m.Company, cid)

    if is_us:
        return render_template(
            "template_US/pos_reports.html",
            company=company_obj,
            reports=reports,
            search=search_q,
        )

    language = m.get_lang() if hasattr(m, "get_lang") else "he"
    return render_template(
        "pos_reports.html",
        company=company_obj,
        reports=reports,
        search=search_q,
        lang=language,
        language=language,
    )

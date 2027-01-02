import os
import sys
import re
import io
import csv
import json
import base64
import logging
import calendar
import tempfile
import secrets
import shutil
import importlib
import requests
from uuid import uuid4
import time
from markupsafe import escape
from datetime import datetime, timedelta, timezone
from pathlib import Path  
from urllib.parse import parse_qs
from functools import wraps 
import random
import concurrent.futures

from flask import (
    Flask, Blueprint, render_template, request, redirect, url_for, session,
    jsonify, make_response, Response, flash, send_file, send_from_directory, current_app
)
from flask_session import Session
from flask_mail import Mail, Message  
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, Text, text, inspect, event, cast, Column, Integer, String, Numeric, ForeignKey, Date, DateTime, Boolean, Float
from flask_migrate import Migrate
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from flask_jwt_extended import JWTManager, create_access_token, jwt_required, get_jwt_identity
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session as SQLSession
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

from database import (
    db, Company, Employee, Customer, Payment, PaymentLink, Invoice, InvoiceItem,
    Product, Category, Supplier, SupplierPurchase, Transaction, User, OwnerUser,
    EmployeeData, HoursData, OWNER_COMPANY_ID
)
from . import us_bp
from .pdf_filler import fill_official_irs_pdf
from .models import USEmployee, USPaycheck, USContractor, USInvoice, USTransaction, USCustomer
from .tax_engine import (
    calculate_us_paystub,
    calculate_form_1040,
    amount_to_check_words,
    STANDARD_DEDUCTION_2026,
)

SELF_CUSTOMER_NAME_FALLBACK = "Self / Company Invoice"
_US_TABLES_READY = False


def _get_main_module():
    main_mod = sys.modules.get("__main__")
    if main_mod and hasattr(main_mod, "load_company_translated"):
        return main_mod
    return importlib.import_module("main")


def _ensure_us_tables():
    global _US_TABLES_READY
    if not _US_TABLES_READY:
        try:
            db.create_all()
            if db.engine.dialect.name == "postgresql":
                m = _get_main_module()
                if hasattr(m, "sync_sequence"):
                    for model in (USEmployee, USPaycheck, USContractor, USInvoice, USCustomer):
                        m.sync_sequence(model)
            _US_TABLES_READY = True
        except Exception as e:
            db.session.rollback()
            print(f"⚠️ _ensure_us_tables warning: {e}")


@us_bp.route("/clients", methods=["GET", "POST"])
@login_required
def us_clients():
    _ensure_us_tables()
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    comp = db.session.get(Company, cid)

    raw_users = User.query.filter_by(company_id=cid).order_by(User.id.asc()).all()
    us_users = []
    for u in raw_users:
        role_l = (u.role or "").strip().lower()
        # Filter out any Hebrew usernames/emails from the IL app
        if _has_hebrew(u.username) or _has_hebrew(u.email):
            continue
        # When logged in as Owner (cid=1), hide managers belonging to non-US (IL) companies
        if cid == int(OWNER_COMPANY_ID) and role_l == "manager":
            linked_comp = Company.query.filter(
                db.func.lower(db.func.trim(Company.email)) == (u.email or "").strip().lower()
            ).first()
            if linked_comp and getattr(linked_comp, "app_region", "IL") != "US":
                continue
        us_users.append(u)

    return render_template("template_US/clients.html", company=ctx, company_db=comp, users=us_users)


@us_bp.route("/delete_selected_users", methods=["POST"])
@login_required
def us_delete_selected_users():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    ids = request.form.getlist("delete_ids")
    deleted = 0
    for uid in ids:
        if str(uid).isdigit():
            u = User.query.filter_by(id=int(uid), company_id=cid).first()
            if u and (u.role or "").strip().lower() != "owner":
                db.session.delete(u)
                deleted += 1
    db.session.commit()
    flash(f"{deleted} user(s) deleted." if deleted else "No users deleted.", "success")
    return redirect(url_for("us_app.us_clients"))


@us_bp.route("/update_access", methods=["POST"])
@login_required
def us_update_access():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    email = (request.form.get("email") or "").strip().lower()
    status = (request.form.get("status") or "active").strip().lower()
    duration = (request.form.get("duration") or "").strip()

    u = User.query.filter(db.func.lower(User.email) == email, User.company_id == cid).first()
    if not u:
        flash("User not found.", "danger")
        return redirect(url_for("us_app.us_clients"))

    if (u.role or "").strip().lower() == "owner":
        flash("Owner account cannot be modified.", "danger")
        return redirect(url_for("us_app.us_clients"))

    is_active = status in ("active", "approved", "1", "true")
    u.is_active = is_active
    u.is_approved = is_active

    if request.form.get("reset_password") == "1" and is_active:
        u.password_hash = ""

    if duration.isdigit():
        u.access_expires_at = datetime.utcnow() + timedelta(seconds=int(duration))
    else:
        u.access_expires_at = None

    db.session.commit()
    flash("User access updated successfully!", "success")
    return redirect(url_for("us_app.us_clients"))


@us_bp.route("/update_role", methods=["POST"])
@login_required
def us_update_role():
    _ensure_us_tables()
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    email = (request.form.get("email") or "").strip().lower()
    new_role = (request.form.get("role") or "manager").strip().lower()

    if new_role not in ("manager", "customer", "employee"):
        flash("Invalid role selected.", "danger")
        return redirect(url_for("us_app.us_clients"))

    u = User.query.filter(db.func.lower(User.email) == email, User.company_id == cid).first()
    if not u:
        flash("User not found.", "danger")
        return redirect(url_for("us_app.us_clients"))

    if (u.role or "").strip().lower() == "owner":
        flash("Owner role cannot be changed.", "danger")
        return redirect(url_for("us_app.us_clients"))

    u.role = new_role
    u.is_active = True
    u.is_approved = True

    if new_role == "employee":
        emp = USEmployee.query.filter(
            USEmployee.company_id == cid,
            db.func.lower(db.func.trim(USEmployee.email)) == email
        ).first()
        if not emp:
            last_e = USEmployee.query.filter_by(company_id=cid).order_by(USEmployee.local_id.desc()).first()
            next_lid = (int(last_e.local_id) if (last_e and last_e.local_id) else 0) + 1
            parts = (u.username or email.split("@")[0]).strip().split(" ", 1)
            emp = USEmployee(
                company_id=cid,
                local_id=next_lid,
                hire_date=ctx["today_us"],
                first_name=parts[0],
                last_name=parts[1] if len(parts) > 1 else "",
                email=email,
            )
            db.session.add(emp)

    db.session.commit()
    flash("User role updated successfully!", "success")
    return redirect(url_for("us_app.us_clients"))


@us_bp.route("/send_reset_link", methods=["POST"])
@login_required
def us_send_reset_link():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    email = (request.form.get("email") or "").strip().lower()
    m = _get_main_module()

    u = User.query.filter(db.func.lower(User.email) == email, User.company_id == cid).first()
    if u and hasattr(m, "_set_user_password"):
        m._set_user_password(u, "123456")
        u.is_active = True
        u.is_approved = True
        db.session.commit()
        flash(f"Temporary password reset to 123456 for {email}.", "success")
    return redirect(url_for("us_app.us_clients"))


@us_bp.route("/set-password", methods=["GET", "POST"])
@login_required
def us_set_password():
    ctx = _get_us_company_context()
    m = _get_main_module()
    if request.method == "POST":
        new_pw = (request.form.get("password") or request.form.get("new_password") or "").strip()
        if not new_pw or len(new_pw) < 4:
            return render_template("template_US/set_password.html", company=ctx, error_message="Password must be at least 4 characters.")

        if hasattr(current_user, "id") and current_user.id and hasattr(m, "_set_user_password"):
            u_obj = db.session.get(User, int(current_user.id))
            if u_obj:
                m._set_user_password(u_obj, new_pw)
                db.session.commit()
                flash("Password updated successfully!", "success")
                return redirect(url_for("us_app.us_set_password"))

        return render_template("template_US/set_password.html", company=ctx, error_message="Owner password is managed via environment settings.")

    return render_template("template_US/set_password.html", company=ctx)



def _resolve_active_company_id():
    role = (session.get("role") or getattr(current_user, "role", "") or "").lower()
    is_owner_user = bool(session.get("owner_access") or role == "owner")
    if is_owner_user:
        return int(session.get("company_id") or OWNER_COMPANY_ID)
    cid = session.get("company_id") or getattr(current_user, "company_id", None)
    return int(cid) if cid else int(OWNER_COMPANY_ID)


def _has_hebrew(val):
    return any("\u0590" <= ch <= "\u05FF" for ch in str(val or ""))



def _resolve_us_tax_year():
    """Reads selected year from URL/form/JSON (including profit.html), saves it in session, and returns int."""
    raw = (
        request.args.get("tax_year")
        or request.args.get("year")
        or request.form.get("tax_year")
        or request.form.get("year")
        or ((request.get_json(silent=True) or {}).get("tax_year") if request.is_json else None)
        or ((request.get_json(silent=True) or {}).get("year") if request.is_json else None)
    )
    if raw and str(raw).strip().isdigit() and len(str(raw).strip()) == 4:
        session["us_tax_year"] = int(str(raw).strip())
    elif "us_tax_year" not in session:
        session["us_tax_year"] = 2026
    return int(session["us_tax_year"])



def _get_us_company_context():
    _ensure_us_tables()
    company_id = _resolve_active_company_id()

    comp = db.session.get(Company, company_id)
    if not comp:
        comp = Company.query.order_by(Company.id.asc()).first()
        if comp:
            company_id = comp.id

    trans_en = {}
    if comp and getattr(comp, "translations_json", None):
        try:
            raw_t = json.loads(comp.translations_json or "{}")
            if isinstance(raw_t, dict) and isinstance(raw_t.get("en"), dict):
                trans_en = raw_t["en"]
        except Exception:
            db.session.rollback()

    if comp:
        fallback_name = "" if _has_hebrew(comp.name) else (comp.name or "").strip()
        fallback_street = "" if _has_hebrew(comp.address) else (comp.address or "").strip()
        fallback_city = "" if _has_hebrew(comp.city) else (comp.city or "").strip()

        company_name = (trans_en.get("name") or fallback_name).strip()
        company_ein = (comp.company_id_number or "").strip()
        company_street = (trans_en.get("address") or fallback_street).strip()
        company_city = (trans_en.get("city") or fallback_city).strip()
        company_zip = (comp.postal_code or "").strip()
        company_phone = (comp.phone or "").strip()
        company_email = (comp.email or getattr(current_user, "email", "") or "").strip()
        company_withholding = (comp.deduction_file or "").strip()
        company_logo = (comp.logo or "").strip()

        addr_parts = [p for p in (company_street, company_city, company_zip) if p]
        company_address = ", ".join(addr_parts)
    else:
        company_name = ""
        company_ein = ""
        company_street = ""
        company_city = ""
        company_zip = ""
        company_address = ""
        company_email = getattr(current_user, "email", "")
        company_phone = ""
        company_withholding = ""
        company_logo = ""

    return {
        "id": company_id,
        "name": company_name,
        "raw_name": company_name,
        "ein": company_ein,
        "company_id_number": company_ein,
        "deduction_file": company_withholding,
        "withholding_id": company_withholding,
        "street": company_street,
        "city": company_city,
        "postal_code": company_zip,
        "address": company_street,
        "full_address": company_address,
        "email": company_email,
        "phone": company_phone,
        "logo": company_logo,
        "lang": "en",
        "today_us": datetime.today().strftime("%m/%d/%Y"),
        "tax_year": _resolve_us_tax_year(),
    }


@us_bp.route("/company", methods=["GET", "POST"])
@login_required
def us_company():
    ctx = _get_us_company_context()
    comp = db.session.get(Company, ctx["id"])

    if request.method == "POST" and comp:
        old_email = (comp.email or "").strip().lower()
        new_name = (request.form.get("name") or "").strip()
        new_ein = (request.form.get("company_id_number") or request.form.get("ein") or comp.company_id_number or "").strip()
        new_deduction = (request.form.get("deduction_file") or request.form.get("withholding_id") or "").strip()
        new_addr = (request.form.get("address") or "").strip()
        new_city = (request.form.get("city") or "").strip()
        new_zip = (request.form.get("postal_code") or "").strip()
        new_phone = (request.form.get("phone") or "").strip()
        new_email = (request.form.get("email") or "").strip().lower()
        new_logo = (request.form.get("logo") or "").strip()

        # Check email collision if email changed
        if new_email and new_email != old_email:
            taken_user = User.query.filter(
                db.func.lower(User.email) == new_email,
                User.company_id != comp.id
            ).first()
            if taken_user:
                flash("This email is already registered to another company/user.", "danger")
                return redirect(url_for("us_app.us_company"))

        # Sync the manager's User login record (so /us/clients & login page use the new email/name)
        if int(comp.id) != int(OWNER_COMPANY_ID):
            mgr_user = None
            if old_email:
                mgr_user = User.query.filter(
                    User.company_id == comp.id,
                    db.func.lower(User.email) == old_email,
                    db.func.lower(User.role) != "owner"
                ).first()
            if not mgr_user:
                mgr_user = User.query.filter(
                    User.company_id == comp.id,
                    db.func.lower(User.role) != "owner"
                ).order_by(User.id.asc()).first()

            if mgr_user:
                if new_email:
                    mgr_user.email = new_email
                if new_name:
                    mgr_user.username = new_name

        comp.company_id_number = new_ein
        comp.deduction_file = new_deduction
        comp.postal_code = new_zip
        comp.phone = new_phone
        if new_email:
            comp.email = new_email
        comp.logo = new_logo

        try:
            t_dict = json.loads(comp.translations_json or "{}")
            if not isinstance(t_dict, dict):
                t_dict = {}

            if _has_hebrew(comp.name) or _has_hebrew(comp.address) or _has_hebrew(comp.city):
                t_dict.setdefault("he", {
                    "name": (comp.name or "").strip(),
                    "address": (comp.address or "").strip(),
                    "city": (comp.city or "").strip(),
                })
            else:
                if new_name:
                    comp.name = new_name
                comp.address = new_addr
                comp.city = new_city
                comp.app_region = "US"

            t_dict["en"] = {
                "name": new_name,
                "address": new_addr,
                "city": new_city,
            }
            comp.translations_json = json.dumps(t_dict, ensure_ascii=False)
            db.session.commit()
            if new_name:
                session["company_name"] = new_name
            flash("US Company & Manager Login details updated successfully!", "success")
        except Exception as e:
            db.session.rollback()
            flash(f"Error updating US company details: {e}", "danger")

        return redirect(url_for("us_app.us_company"))

    return render_template("template_US/company.html", company=ctx, company_db=ctx)


@us_bp.route("/clear-company-data", methods=["POST"])
@login_required
def us_clear_company_data():
    ctx = _get_us_company_context()
    comp = db.session.get(Company, int(ctx["id"]))

    if not comp:
        flash("No active company found.", "warning")
        return redirect(url_for("us_app.us_company"))

    try:
        old_email = (comp.email or "").strip().lower()

        comp.name = ""
        comp.email = ""
        comp.company_id_number = ""
        comp.deduction_file = ""
        comp.address = ""
        comp.city = ""
        comp.postal_code = ""
        comp.phone = ""
        comp.logo = ""

        # Also clear the manager's display name/email in /us/clients (never touches Owner)
        if int(comp.id) != int(OWNER_COMPANY_ID):
            mgr_user = None
            if old_email:
                mgr_user = User.query.filter(
                    User.company_id == comp.id,
                    db.func.lower(User.email) == old_email,
                    db.func.lower(User.role) != "owner"
                ).first()
            if not mgr_user:
                mgr_user = User.query.filter(
                    User.company_id == comp.id,
                    db.func.lower(User.role) != "owner"
                ).order_by(User.id.asc()).first()

            if mgr_user:
                mgr_user.username = ""
                mgr_user.email = f"pending_{comp.id}@placeholder.local"

        try:
            t_dict = json.loads(comp.translations_json or "{}")
            if isinstance(t_dict, dict):
                t_dict["en"] = {"name": "", "address": "", "city": ""}
                comp.translations_json = json.dumps(t_dict, ensure_ascii=False)
        except Exception:
            pass

        db.session.commit()
        flash("Company profile & manager contact fields cleared (all accounting history kept intact).", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error clearing profile fields: {e}", "danger")

    return redirect(url_for("us_app.us_company"))


@us_bp.route("/")
@us_bp.route("/dashboard")
@login_required
def us_dashboard():
    ctx = _get_us_company_context()
    recent_checks = (
        USPaycheck.query
        .filter_by(company_id=ctx["id"])
        .order_by(USPaycheck.id.desc())
        .all()
    )
    recent_invoices = (
        USInvoice.query
        .filter_by(company_id=ctx["id"])
        .order_by(USInvoice.id.desc())
        .all()
    )
    return render_template(
        "template_US/index.html",
        company=ctx,
        recent_checks=recent_checks,
        recent_invoices=recent_invoices,
    )





@us_bp.route("/invoices", methods=["GET"])
@login_required
def us_invoices_redirect():
    return redirect(url_for("us_app.us_invoice", **request.args))


def _find_us_product_from_item(company_id, item_dict):
    pid = str(item_dict.get("product_id") or "").strip()
    sku_val = str(item_dict.get("sku") or "").strip()
    desc_val = str(item_dict.get("description") or "").strip()

    prod = None
    if pid.isdigit():
        prod = Product.query.filter_by(id=int(pid), company_id=company_id).first()
    if not prod and sku_val:
        prod = Product.query.filter_by(sku=sku_val, company_id=company_id).first()
    if not prod and desc_val:
        prod = Product.query.filter(
            Product.company_id == company_id,
            db.func.lower(Product.name) == desc_val.lower()
        ).first()
    return prod


def _recalculate_us_product_stock(company_id):
    all_active_invs = USInvoice.query.filter(
        USInvoice.company_id == company_id,
        db.func.lower(USInvoice.status) != "canceled"
    ).all()

    sold_by_product_id = {}
    for active_i in all_active_invs:
        try:
            i_rows = json.loads(active_i.items_json or "[]")
        except Exception:
            i_rows = []
        for r in i_rows:
            r_qty = float(r.get("qty") or r.get("quantity") or 0.0)
            if r_qty <= 0:
                continue
            matched_prod = _find_us_product_from_item(company_id, r)
            if matched_prod:
                sold_by_product_id[matched_prod.id] = sold_by_product_id.get(matched_prod.id, 0.0) + r_qty

    for prod in Product.query.filter_by(company_id=company_id).all():
        if (prod.income_category or "product") != "product":
            continue
        p_lookup = prod.local_id if prod.local_id is not None else prod.id
        batches = _us_load_inventory_batches(company_id, p_lookup)
        if batches:
            total_in = sum(float(b.get("stock_in", 0)) for b in batches)
            total_sold = sold_by_product_id.get(prod.id, 0.0)
            prod.quantity = max(0.0, total_in - total_sold)


@us_bp.route("/invoice", methods=["GET", "POST"])
@login_required
def us_invoice():
    ctx = _get_us_company_context()
    role = (session.get("role") or getattr(current_user, "role", "") or "").lower()
    is_owner_user = bool(session.get("owner_access") or role == "owner")

    if request.method == "POST":
        data = request.form.to_dict()
        items = json.loads(data.get("items_json") or "[]")
        payments = json.loads(data.get("payments_json") or "[]")
        sub_total = round(float(data.get("sub_total") or 0.0), 2)
        tax_rate = round(float(data.get("sales_tax_rate") or 0.0), 4)
        tax_amt = round(sub_total * (tax_rate / 100.0), 2)
        grand_total = round(sub_total + tax_amt, 2)
        status = data.get("status") or "Unpaid"

        inv_id = data.get("invoice_id")
        inv = USInvoice.query.filter_by(id=int(inv_id), company_id=ctx["id"]).first() if inv_id else None

        if not inv:
            raw_num = (data.get("invoice_number") or f"INV-{ctx['tax_year']}-001").strip()
            if USInvoice.query.filter_by(company_id=ctx["id"], invoice_number=raw_num).first():
                last_inv = USInvoice.query.filter_by(company_id=ctx["id"]).order_by(USInvoice.id.desc()).first()
                next_seq = (last_inv.id + 1) if last_inv else 1
                raw_num = f"INV-{ctx['tax_year']}-{next_seq:03d}"

            inv = USInvoice(company_id=ctx["id"])
            inv.invoice_number = raw_num
            db.session.add(inv)
        else:
            inv.invoice_number = (data.get("invoice_number") or inv.invoice_number).strip()

        inv.issue_date = (data.get("issue_date") or ctx["today_us"]).strip()
        inv.terms = (data.get("terms") or "Net 30").strip()
        inv.customer_name = (data.get("customer_name") or "Client LLC").strip()
        inv.customer_address = (data.get("customer_address") or "").strip()
        inv.customer_city_state_zip = (data.get("customer_city_state_zip") or "").strip()
        inv.customer_tin = (data.get("customer_tin") or "").strip()
        inv.customer_phone = (data.get("customer_phone") or "").strip()
        inv.customer_email = (data.get("customer_email") or "").strip()
        inv.items_json = json.dumps(items)
        inv.payments_json = json.dumps(payments)
        inv.sub_total = sub_total
        inv.sales_tax_rate = tax_rate
        inv.sales_tax_amount = tax_amt
        inv.grand_total = grand_total
        inv.status = status
        inv.payment_method = (payments[0].get("method") if payments else data.get("payment_method") or "ACH").upper()
        inv.paid_date = ctx["today_us"] if status == "Paid" and not inv.paid_date else (inv.paid_date if status == "Paid" else "")
        inv.notes = (data.get("notes") or "").strip()

        # Compute COGS for active invoices & sync exact product balances
        total_cogs = 0.0
        if status.lower() != "canceled":
            for it in items:
                qty = float(it.get("qty") or it.get("quantity") or 0.0)
                if qty > 0:
                    prod = _find_us_product_from_item(ctx["id"], it)
                    if prod:
                        c_price = float(prod.cost_price or 0.0)
                        total_cogs += qty * c_price

        db.session.flush()
        _recalculate_us_product_stock(ctx["id"])

        # Sync USTransaction income entry when Paid
        tx_ref = f"US-INV-{inv.id}"
        inv_desc_prefix = f"Invoice {inv.invoice_number}"

        existing_tx = USTransaction.query.filter(
            USTransaction.company_id == ctx["id"],
            db.or_(
                USTransaction.reference == tx_ref,
                USTransaction.description.like(f"{inv_desc_prefix}%")
            )
        ).first()

        extra_dupes = USTransaction.query.filter(
            USTransaction.company_id == ctx["id"],
            db.or_(
                USTransaction.reference == tx_ref,
                USTransaction.description.like(f"{inv_desc_prefix}%")
            ),
            USTransaction.id != (existing_tx.id if existing_tx else -1)
        ).all()
        for dup in extra_dupes:
            db.session.delete(dup)

        if status == "Paid":
            if not existing_tx:
                last_tx = USTransaction.query.filter_by(company_id=ctx["id"]).order_by(USTransaction.local_id.desc()).first()
                next_lid = (int(last_tx.local_id) if (last_tx and last_tx.local_id) else 0) + 1

                new_tx = USTransaction(
                    company_id=ctx["id"],
                    local_id=next_lid,
                    tx_date=inv.paid_date or inv.issue_date,
                    tx_type="income",
                    category="Sales Revenue",
                    description=f"Invoice {inv.invoice_number} - {inv.customer_name}",
                    amount=grand_total,
                    payment_method=inv.payment_method or "ACH",
                    reference=tx_ref,
                    source="invoice",
                )
                if hasattr(new_tx, "cost_price_at_time"):
                    new_tx.cost_price_at_time = round(total_cogs, 2)
                db.session.add(new_tx)
            else:
                existing_tx.amount = grand_total
                existing_tx.tx_date = inv.paid_date or inv.issue_date
                existing_tx.tx_type = "income"
                existing_tx.category = "Sales Revenue"
                existing_tx.description = f"Invoice {inv.invoice_number} - {inv.customer_name}"
                existing_tx.payment_method = inv.payment_method or "ACH"
                existing_tx.reference = tx_ref
                existing_tx.source = "invoice"
                if hasattr(existing_tx, "cost_price_at_time"):
                    existing_tx.cost_price_at_time = round(total_cogs, 2)
        elif existing_tx:
            db.session.delete(existing_tx)

        db.session.commit()
        flash("US Invoice saved and inventory synchronized!", "success")
        return redirect(url_for("us_app.us_invoice", id=inv.id, saved=1))

    inv_id = request.args.get("id")
    active_inv = USInvoice.query.filter_by(id=int(inv_id), company_id=ctx["id"]).first() if inv_id else None

    if active_inv and not getattr(active_inv, "customer_phone", ""):
        matched_c = USCustomer.query.filter_by(company_id=ctx["id"], customer_name=active_inv.customer_name).first()
        if matched_c:
            active_inv.customer_phone = matched_c.phone or ""
            active_inv.customer_email = matched_c.email or ""

    if active_inv:
        items = json.loads(active_inv.items_json or "[]")
        saved_payments = json.loads(getattr(active_inv, "payments_json", "[]") or "[]")
        next_num = active_inv.invoice_number
        default_tax_rate = active_inv.sales_tax_rate
    else:
        items = []
        saved_payments = []
        last_inv = USInvoice.query.filter_by(company_id=ctx["id"]).order_by(USInvoice.id.desc()).first()
        next_seq = (last_inv.id + 1) if last_inv else 1
        next_num = f"INV-{ctx['tax_year']}-{next_seq:03d}"
        default_tax_rate = last_inv.sales_tax_rate if last_inv else 6.00

    customers_list = []
    if is_owner_user or role != "customer":
        q_customers = (
            USCustomer.query
            .filter(USCustomer.company_id == ctx["id"])
            .order_by(USCustomer.local_id.asc(), USCustomer.id.asc())
            .all()
        )
        for c in q_customers:
            raw_cname = (c.customer_name or "").strip()
            if (
                not raw_cname
                or raw_cname.startswith("__")
                or raw_cname in (ctx["name"], ctx["raw_name"])
            ):
                continue

            c_key = c.local_id if c.local_id is not None else c.id
            city_state = ", ".join(x for x in [c.city, c.state] if x).strip()

            customers_list.append({
                "id": c.id,
                "key": str(c_key),
                "local_id": c_key,
                "customer_name": raw_cname,
                "id_number": (c.id_number or "").strip(),
                "address": (c.address or "").strip(),
                "city": city_state,
                "postal_code": (c.postal_code or "").strip(),
                "email": (c.email or "").strip(),
                "phone": (c.phone or "").strip(),
            })

    categories = Category.query.filter_by(company_id=ctx["id"]).order_by(Category.id.asc()).all()
    business_categories = {str(c.id): (c.name or "") for c in categories if not _has_hebrew(c.name)}

    products = Product.query.filter_by(company_id=ctx["id"]).order_by(Product.name.asc()).all()
    products_json = [
        {
            "id": p.id,
            "local_id": getattr(p, "local_id", p.id),
            "sku": p.sku or str(getattr(p, "local_id", p.id)),
            "name": p.name or "",
            "price": float(p.price or 0.0),
            "cost_price": float(p.cost_price or 0.0),
            "quantity": float(getattr(p, "quantity", 0.0) or 0.0),
            "income_category": p.income_category or "product",
        }
        for p in products
    ]

    # Search & Status filter inside US Invoice list
    search_q = (request.args.get("q") or "").strip().lower()
    selected_status = (request.args.get("status") or "all").strip()

    raw_invoices = USInvoice.query.filter_by(company_id=ctx["id"]).order_by(USInvoice.id.desc()).all()
    all_invoices = []
    for row in raw_invoices:
        if selected_status.lower() != "all" and (row.status or "").lower() != selected_status.lower():
            continue
        if search_q:
            haystack = f"{row.invoice_number or ''} {row.customer_name or ''} {row.issue_date or ''} {row.items_json or ''}".lower()
            if search_q not in haystack:
                continue
        all_invoices.append(row)

    active_list = [r for r in all_invoices if (r.status or "").lower() != "canceled"]
    total_amount = round(sum(float(r.grand_total or 0.0) for r in active_list), 2)

    return render_template(
        "template_US/invoice.html",
        company=ctx,
        inv=active_inv,
        items=items,
        saved_payments=saved_payments,
        next_num=next_num,
        default_tax_rate=default_tax_rate,
        all_invoices=all_invoices,
        total_amount=total_amount,
        total_count=len(active_list),
        search=search_q,
        selected_status=selected_status,
        customers_list=customers_list,
        all_customers_json=customers_list,
        categories=categories,
        business_categories=business_categories,
        products=products,
        products_json=products_json,
        saved=bool(request.args.get("saved")),
    )


@us_bp.route("/invoice/<int:invoice_id>", methods=["GET"])
@login_required
def us_invoice_view(invoice_id):
    return redirect(url_for("us_app.us_invoice", id=invoice_id))


@us_bp.route("/invoice/new", methods=["GET", "POST"])
@login_required
def us_new_invoice():
    return redirect(url_for("us_app.us_invoice"))


@us_bp.route("/invoice/<int:inv_id>/mark-paid", methods=["POST"])
@login_required
def mark_us_invoice_paid(inv_id):
    ctx = _get_us_company_context()
    inv = USInvoice.query.filter_by(id=inv_id, company_id=ctx["id"]).first_or_404()
    inv.status = "Paid"
    inv.payment_method = request.form.get("payment_method") or inv.payment_method or "ACH"
    inv.paid_date = ctx["today_us"]
    db.session.commit()
    return redirect(url_for("us_app.us_dashboard"))


@us_bp.route("/invoice/<int:inv_id>/cancel", methods=["POST"])
@login_required
def cancel_us_invoice(inv_id):
    ctx = _get_us_company_context()
    inv = USInvoice.query.filter_by(id=inv_id, company_id=ctx["id"]).first_or_404()

    if (inv.status or "").lower() == "canceled":
        return redirect(url_for("us_app.us_invoice", id=inv.id))

    reason = (request.form.get("cancel_reason") or "General Cancellation").strip()

    try:
        # 1. Update invoice status & reason first, then recalculate exact stock across all active invoices
        inv.status = "Canceled"
        if hasattr(inv, "cancel_reason"):
            inv.cancel_reason = reason
        if hasattr(inv, "cancellation_reason"):
            inv.cancellation_reason = reason

        db.session.flush()
        _recalculate_us_product_stock(ctx["id"])

        # 2. Zero out linked USTransaction income entry (keep audit trail, do not delete)
        tx_ref = f"US-INV-{inv.id}"
        inv_desc_prefix = f"Invoice {inv.invoice_number}"
        existing_tx = USTransaction.query.filter(
            USTransaction.company_id == ctx["id"],
            db.or_(
                USTransaction.reference == tx_ref,
                USTransaction.description.like(f"{inv_desc_prefix}%")
            )
        ).first()
        if existing_tx:
            existing_tx.amount = 0.0
            if hasattr(existing_tx, "cost_price_at_time"):
                existing_tx.cost_price_at_time = 0.0
            existing_tx.description = f"Invoice {inv.invoice_number} (Canceled: {reason})"

        db.session.commit()
        flash("US Invoice canceled, inventory restored, and ledger updated.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error canceling US invoice: {e}", "danger")

    return redirect(url_for("us_app.us_invoice", id=inv.id))



# -----------------------------
#  Salary US Paid Check And Print
# -----------------------------

@us_bp.route("/paystub", methods=["GET", "POST"])
@login_required
def us_paystub():
    import json
    from sqlalchemy import text

    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    result = None
    saved_check = None
    inputs = {}

    employees = Employee.query.filter_by(company_id=cid).order_by(Employee.local_id.asc()).all()
    is_clear = request.args.get("clear") == "1"
    selected_emp_id = "" if is_clear else (request.values.get("employee_id") or "").strip()
    if not is_clear and not selected_emp_id and employees:
        selected_emp_id = str(employees[0].local_id or employees[0].id)

    selected_year = str(request.values.get("year") or ctx["tax_year"]).strip()
    selected_month = str(request.values.get("month") or str(datetime.today().month).zfill(2)).strip().zfill(2)

    matched_emp = None
    us_emp = None
    emp_lid = int(selected_emp_id) if selected_emp_id.isdigit() else None
    if emp_lid:
        matched_emp = (
            Employee.query.filter_by(local_id=emp_lid, company_id=cid).first()
            or Employee.query.filter_by(id=emp_lid, company_id=cid).first()
        )
        us_emp = USEmployee.query.filter_by(company_id=cid, local_id=emp_lid).first()

    # Helper to load saved monthly hours_table from WorkHours or us_saved_hours
    saved_month_tax = {}
    if emp_lid:
        try:
            from models import WorkHours
            rec = WorkHours.query.filter_by(
                company_id=cid, employee_id=emp_lid, month=selected_month, year=selected_year
            ).first()
            if rec:
                raw = getattr(rec, "data", None) or getattr(rec, "hours_data", None) or getattr(rec, "hours_table", None)
                if raw:
                    parsed = json.loads(raw) if isinstance(raw, str) else raw
                    saved_month_tax = parsed.get("tax") or {}
        except Exception:
            db.session.rollback()

        if not saved_month_tax:
            try:
                row = db.session.execute(text("""
                    SELECT hours_json FROM us_saved_hours
                    WHERE company_id = :cid AND employee_id = :eid AND month = :m AND year = :y
                """), {"cid": cid, "eid": emp_lid, "m": selected_month, "y": selected_year}).fetchone()
                if row and row[0]:
                    parsed = json.loads(row[0])
                    saved_month_tax = parsed.get("tax") or {}
            except Exception:
                db.session.rollback()

    if request.method == "POST":
        inputs = request.form.to_dict()
        emp_name = (inputs.get("employee_name") or (matched_emp.employee_name if matched_emp else "Employee")).strip()

        # Calculate YTD gross before this paycheck (from USPaycheck + prior saved months)
        ytd_checks = (
            db.session.query(func.sum(USPaycheck.gross_pay))
            .filter_by(company_id=cid, employee_name=emp_name)
            .scalar()
        ) or 0.0
        emp_ytd_saved = _get_full_12m_employee_summary(cid, selected_year, emp_lid) if emp_lid else {"gross_wages": 0.0}
        ytd_before = max(float(ytd_checks), float(emp_ytd_saved.get("gross_wages", 0.0)))

        result = calculate_us_paystub(
            gross_pay=inputs.get("gross_pay", 0),
            pay_frequency=inputs.get("pay_frequency", "monthly"),
            filing_status=inputs.get("filing_status", "single"),
            step2_multiple_jobs=bool(inputs.get("step2_multiple_jobs")),
            step3_dependents_credit=inputs.get("step3_dependents_credit", 0),
            step4a_other_income=inputs.get("step4a_other_income", 0),
            step4b_deductions=inputs.get("step4b_deductions", 0),
            step4c_extra_withholding=inputs.get("step4c_extra_withholding", 0),
            state_tax_rate=inputs.get("state_tax_rate", 0),
            pretax_401k=inputs.get("pretax_401k", 0),
            pretax_health=inputs.get("pretax_health", 0),
            ytd_gross_before=ytd_before,
        )

        # Next check number for this company
        last_check = (
            USPaycheck.query
            .filter_by(company_id=cid)
            .order_by(USPaycheck.check_number.desc())
            .first()
        )
        next_check_num = (last_check.check_number + 1) if last_check else 1001

        saved_check = USPaycheck(
            company_id=cid,
            employee_name=emp_name,
            check_number=next_check_num,
            pay_date=ctx["today_us"],
            pay_frequency=inputs.get("pay_frequency", "monthly"),
            payment_method="Check",
            memo=f"Payroll ({selected_month}/{selected_year})",
            gross_pay=result["gross_pay"],
            pretax_401k=result["pretax_401k"],
            pretax_health=result["pretax_health"],
            federal_withholding=result["federal_withholding"],
            social_security=result["social_security"],
            medicare=result["medicare"],
            state_tax=result["state_tax"],
            total_taxes=result["total_taxes"],
            net_pay=result["net_pay"],
            net_pay_words=amount_to_check_words(result["net_pay"]),
        )
        db.session.add(saved_check)
        db.session.commit()

        if inputs.get("action") == "save_and_print_check":
            return redirect(url_for("us_app.print_check", check_id=saved_check.id))
    else:
        # Auto-fill inputs from selected Employee + USEmployee + saved monthly timesheet
        emp_name = (matched_emp.employee_name if matched_emp else "").strip()
        gross_val = _parse_us_num(saved_month_tax.get("gross_salary"))
        if gross_val == 0 and us_emp:
            rate = float(getattr(us_emp, "pay_rate", 0.0) or 0.0)
            pay_type = getattr(us_emp, "pay_type", "hourly") or "hourly"
            gross_val = rate if pay_type == "salary" else round(rate * 160.0, 2)

        k401_val = _parse_us_num(saved_month_tax.get("employee_pension_fund"))
        if k401_val == 0 and us_emp and gross_val > 0:
            k401_val = round(gross_val * (float(getattr(us_emp, "retirement_401k_pct", 0.0) or 0.0) / 100.0), 2)

        health_val = _parse_us_num(saved_month_tax.get("study_fund_deductions"))
        if health_val == 0 and us_emp:
            health_val = float(getattr(us_emp, "health_insurance_deduction", 0.0) or 0.0)

        emp_state = (getattr(us_emp, "state", "NY") or "NY").upper()
        state_rate_val = float(getattr(us_emp, "state_tax_rate_override", 0.0) or 0.0)
        if state_rate_val == 0 and emp_state not in ("AK", "FL", "NV", "NH", "SD", "TN", "TX", "WA", "WY"):
            state_rate_val = 5.0

        filing_val = getattr(us_emp, "filing_status", "single") if us_emp else "single"
        dep_credit_val = float(getattr(us_emp, "dependents_credit", 0.0) or 0.0) if us_emp else 0.0
        extra_wh_val = float(getattr(us_emp, "extra_withholding", 0.0) or 0.0) if us_emp else 0.0

        inputs = {
            "employee_id": selected_emp_id,
            "employee_name": emp_name,
            "gross_pay": f"{gross_val:.2f}" if gross_val > 0 else "",
            "pay_frequency": "monthly",
            "filing_status": filing_val,
            "step3_dependents_credit": f"{dep_credit_val:.2f}" if dep_credit_val > 0 else "",
            "step4c_extra_withholding": f"{extra_wh_val:.2f}" if extra_wh_val > 0 else "",
            "state_tax_rate": f"{state_rate_val:g}",
            "pretax_401k": f"{k401_val:.2f}" if k401_val > 0 else "",
            "pretax_health": f"{health_val:.2f}" if health_val > 0 else "",
        }

        if gross_val > 0:
            emp_ytd_saved = _get_full_12m_employee_summary(cid, selected_year, emp_lid) if emp_lid else {"gross_wages": 0.0}
            ytd_before = max(0.0, float(emp_ytd_saved.get("gross_wages", 0.0)) - gross_val)
            result = calculate_us_paystub(
                gross_pay=gross_val,
                pay_frequency="monthly",
                filing_status=filing_val,
                step2_multiple_jobs=bool(getattr(us_emp, "step2_multiple_jobs", False)) if us_emp else False,
                step3_dependents_credit=dep_credit_val,
                step4a_other_income=float(getattr(us_emp, "step4a_other_income", 0.0) or 0.0) if us_emp else 0.0,
                step4b_deductions=float(getattr(us_emp, "step4b_deductions", 0.0) or 0.0) if us_emp else 0.0,
                step4c_extra_withholding=extra_wh_val,
                state_tax_rate=state_rate_val,
                pretax_401k=k401_val,
                pretax_health=health_val,
                ytd_gross_before=ytd_before,
            )

    return render_template(
        "template_US/paystub.html",
        company=ctx,
        result=result,
        inputs=inputs,
        saved_check=saved_check,
        employees=employees,
        selected_employee_id=selected_emp_id,
        selected_month=selected_month,
        selected_year=selected_year,
    )


@us_bp.route("/check-preview", methods=["GET", "POST"])
@login_required
def preview_check():
    ctx = _get_us_company_context()
    data = request.form.to_dict() if request.method == "POST" else request.args.to_dict()

    emp_name = (data.get("employee_name") or "John M. Doe").strip()
    freq = data.get("pay_frequency", "biweekly")

    calc = calculate_us_paystub(
        gross_pay=data.get("gross_pay", 3500.00),
        pay_frequency=freq,
        filing_status=data.get("filing_status", "single"),
        step2_multiple_jobs=bool(data.get("step2_multiple_jobs")),
        step3_dependents_credit=data.get("step3_dependents_credit", 0),
        step4a_other_income=data.get("step4a_other_income", 0),
        step4b_deductions=data.get("step4b_deductions", 0),
        step4c_extra_withholding=data.get("step4c_extra_withholding", 0),
        state_tax_rate=data.get("state_tax_rate", 0),
        pretax_401k=data.get("pretax_401k", 0),
        pretax_health=data.get("pretax_health", 0),
        ytd_gross_before=0.0,
    )

    preview_obj = {
        "check_number": int(data.get("check_number") or 1001),
        "pay_date": ctx["today_us"],
        "employee_name": emp_name,
        "pay_frequency": freq,
        "memo": f"Payroll ({freq})",
        "gross_pay": calc["gross_pay"],
        "federal_withholding": calc["federal_withholding"],
        "social_security": calc["social_security"],
        "medicare": calc["medicare"],
        "state_tax": calc["state_tax"],
        "net_pay": calc["net_pay"],
        "net_pay_words": amount_to_check_words(calc["net_pay"]),
    }

    return render_template(
        "template_US/check_print.html",
        company=ctx,
        check=preview_obj,
        ytd_gross=calc["gross_pay"],
        ytd_fed=calc["federal_withholding"],
        ytd_ss=calc["social_security"],
        ytd_med=calc["medicare"],
        ytd_state=calc["state_tax"],
        ytd_net=calc["net_pay"],
    )


@us_bp.route("/check/<int:check_id>")
@login_required
def print_check(check_id):
    ctx = _get_us_company_context()
    check = USPaycheck.query.filter_by(id=check_id, company_id=ctx["id"]).first_or_404()

    # YTD sums up to and including this check
    ytd_rows = USPaycheck.query.filter(
        USPaycheck.company_id == ctx["id"],
        USPaycheck.employee_name == check.employee_name,
        USPaycheck.id <= check.id,
    ).all()

    return render_template(
        "template_US/check_print.html",
        company=ctx,
        check=check,
        ytd_gross=sum(r.gross_pay for r in ytd_rows),
        ytd_fed=sum(r.federal_withholding for r in ytd_rows),
        ytd_ss=sum(r.social_security for r in ytd_rows),
        ytd_med=sum(r.medicare for r in ytd_rows),
        ytd_state=sum(r.state_tax for r in ytd_rows),
        ytd_net=sum(r.net_pay for r in ytd_rows),
    )


@us_bp.route("/delete-check/<int:check_id>", methods=["POST"])
@login_required
def delete_us_check(check_id):
    ctx = _get_us_company_context()
    chk = USPaycheck.query.filter_by(id=check_id, company_id=int(ctx["id"])).first()
    if chk:
        db.session.delete(chk)
        db.session.commit()
        flash("Payroll check deleted.", "success")
    return redirect(url_for("us_app.us_dashboard"))


# -----------------------------
#  US Form W4 Full Post And All Helper 
# -----------------------------

@us_bp.route("/form-w4", methods=["GET", "POST"])
@login_required
def form_w4():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    is_clear = request.args.get("clear") == "1"
    selected_emp_id = "" if is_clear else (request.values.get("employee_id") or "").strip()

    main_employees = Employee.query.filter_by(company_id=cid).order_by(Employee.local_id.asc()).all()
    if not is_clear and not selected_emp_id and main_employees:
        selected_emp_id = str(main_employees[0].local_id or main_employees[0].id)

    w4_result = {} if is_clear else None

    if request.method == "POST":
        form_data = request.form.to_dict()
        session["us_w4_profile"] = form_data
        w4_result = form_data

        lid = int(selected_emp_id) if selected_emp_id.isdigit() else None
        full_name = f"{form_data.get('first_name', '').strip()} {form_data.get('last_name', '').strip()}".strip()

        us_emp = USEmployee.query.filter_by(company_id=cid, local_id=lid).first() if lid else None
        if not us_emp:
            us_emp = USEmployee(company_id=cid, local_id=lid)
            db.session.add(us_emp)

        if hasattr(us_emp, "first_name"):
            us_emp.first_name = form_data.get("first_name", "").strip() or "Employee"
        if hasattr(us_emp, "last_name"):
            us_emp.last_name = form_data.get("last_name", "").strip()
        if hasattr(us_emp, "ssn"):
            us_emp.ssn = form_data.get("ssn", "").strip()
        if hasattr(us_emp, "address"):
            us_emp.address = form_data.get("address", "").strip()
        if hasattr(us_emp, "city_state_zip"):
            us_emp.city_state_zip = form_data.get("city_state_zip", "").strip()

        us_emp.filing_status = form_data.get("filing_status", "single")
        if hasattr(us_emp, "step2_multiple_jobs"):
            us_emp.step2_multiple_jobs = bool(form_data.get("step2_multiple_jobs"))
        if hasattr(us_emp, "dependents_credit"):
            us_emp.dependents_credit = float(form_data.get("step3_dependents_credit") or 0)
        if hasattr(us_emp, "step3_dependents_credit"):
            us_emp.step3_dependents_credit = float(form_data.get("step3_dependents_credit") or 0)
        if hasattr(us_emp, "step4a_other_income"):
            us_emp.step4a_other_income = float(form_data.get("step4a_other_income") or 0)
        if hasattr(us_emp, "step4b_deductions"):
            us_emp.step4b_deductions = float(form_data.get("step4b_deductions") or 0)
        if hasattr(us_emp, "extra_withholding"):
            us_emp.extra_withholding = float(form_data.get("step4c_extra_withholding") or 0)
        if hasattr(us_emp, "step4c_extra_withholding"):
            us_emp.step4c_extra_withholding = float(form_data.get("step4c_extra_withholding") or 0)

        # Sync name & SSN back to main Employee record if matched
        if lid:
            main_emp = Employee.query.filter_by(company_id=cid, local_id=lid).first()
            if main_emp:
                if full_name:
                    main_emp.employee_name = full_name
                if form_data.get("ssn", "").strip():
                    main_emp.id_number = form_data.get("ssn", "").strip()
                if form_data.get("address", "").strip():
                    main_emp.address = form_data.get("address", "").strip()

        db.session.commit()
    elif not is_clear:
        # Pre-fill W-4 form from selected Employee + USEmployee profile
        if selected_emp_id.isdigit():
            lid = int(selected_emp_id)
            main_emp = Employee.query.filter_by(company_id=cid, local_id=lid).first()
            us_emp = USEmployee.query.filter_by(company_id=cid, local_id=lid).first()
            if main_emp:
                parts = (main_emp.employee_name or "").strip().split(" ", 1)
                state_code = getattr(us_emp, "state", "NY") or "NY"
                csz = f"{main_emp.city or ''}, {state_code} {main_emp.postal_code or ''}".strip(" ,")
                w4_result = {
                    "employee_id": lid,
                    "first_name": parts[0] if parts else "",
                    "last_name": parts[1] if len(parts) > 1 else "",
                    "ssn": main_emp.id_number or "",
                    "address": main_emp.address or "",
                    "city_state_zip": csz,
                    "filing_status": getattr(us_emp, "filing_status", "single") or "single",
                    "step2_multiple_jobs": getattr(us_emp, "step2_multiple_jobs", False),
                    "step3_dependents_credit": getattr(us_emp, "dependents_credit", 0) or 0,
                    "step4a_other_income": getattr(us_emp, "step4a_other_income", 0) or 0,
                    "step4b_deductions": getattr(us_emp, "step4b_deductions", 0) or 0,
                    "step4c_extra_withholding": getattr(us_emp, "extra_withholding", 0) or 0,
                }
        if not w4_result:
            w4_result = session.get("us_w4_profile")

    employees = USEmployee.query.filter_by(company_id=cid).order_by(USEmployee.id.desc()).all()
    return render_template(
        "template_US/form_w4.html",
        company=ctx,
        w4=w4_result,
        employees=employees,
        main_employees=main_employees,
        selected_emp_id=selected_emp_id,
    )

# -----------------------------
#  US Form W2 Full Post And All Helper 
# -----------------------------

@us_bp.route("/form-w2")
@login_required
def form_w2():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    selected_year = str(request.args.get("year") or ctx["tax_year"]).strip()
    selected_emp = (request.args.get("employee") or "").strip()

    # Load all employees from main Employee + USEmployee tables
    employees = Employee.query.filter_by(company_id=cid).order_by(Employee.local_id.asc()).all()
    employee_names = [e.employee_name for e in employees if e.employee_name]

    if not selected_emp and employee_names:
        selected_emp = employee_names[0]

    matched_emp = next((e for e in employees if (e.employee_name or "").strip() == selected_emp), None)
    emp_lid = int(matched_emp.local_id or matched_emp.id) if matched_emp else None
    us_emp = USEmployee.query.filter_by(company_id=cid, local_id=emp_lid).first() if emp_lid else None

    # 1. Pull 12-month saved payroll totals from WorkHours & us_saved_hours
    emp_ytd = _get_full_12m_employee_summary(cid, selected_year, emp_lid) if emp_lid else {
        "gross_wages": 0.0, "taxable_wages": 0.0, "fed_tax": 0.0,
        "ss_tax": 0.0, "medicare_tax": 0.0, "state_tax": 0.0, "k401": 0.0
    }

    # Count saved months for this employee & year
    saved_months_count = 0
    if emp_lid:
        try:
            from models import WorkHours
            saved_months_count = WorkHours.query.filter_by(
                company_id=cid, employee_id=emp_lid, year=selected_year
            ).count()
        except Exception:
            db.session.rollback()
        if saved_months_count == 0:
            try:
                from sqlalchemy import text
                row = db.session.execute(text("""
                    SELECT COUNT(*) FROM us_saved_hours
                    WHERE company_id = :cid AND employee_id = :eid AND year = :y
                """), {"cid": cid, "eid": emp_lid, "y": selected_year}).fetchone()
                saved_months_count = int(row[0] or 0) if row else 0
            except Exception:
                db.session.rollback()

    # 2. Also include any USPaycheck records if present
    all_checks = USPaycheck.query.filter_by(company_id=cid).all()
    emp_checks = [
        c for c in all_checks
        if str(c.pay_date or "").endswith(selected_year)
        and (c.employee_name or "").strip() == selected_emp
        and str(c.pay_frequency or "") != "1099-NEC"
    ]

    has_db_data = (saved_months_count > 0) or (len(emp_checks) > 0) or (emp_ytd["gross_wages"] > 0)

    box1 = round(emp_ytd["taxable_wages"] + sum(c.gross_pay - c.pretax_401k - c.pretax_health for c in emp_checks), 2)
    box5 = round(emp_ytd["gross_wages"] + sum(c.gross_pay - c.pretax_health for c in emp_checks), 2)
    box3 = round(min(box5, 184500.0), 2)
    box2 = round(emp_ytd["fed_tax"] + sum(c.federal_withholding for c in emp_checks), 2)
    box4 = round(emp_ytd["ss_tax"] + sum(c.social_security for c in emp_checks), 2)
    box6 = round(emp_ytd["medicare_tax"] + sum(c.medicare for c in emp_checks), 2)
    box12 = round(emp_ytd["k401"] + sum(c.pretax_401k for c in emp_checks), 2)
    box16 = box1
    box17 = round(emp_ytd["state_tax"] + sum(c.state_tax for c in emp_checks), 2)

    emp_state = getattr(us_emp, "state", "NY") or "NY"
    emp_csz = f"{matched_emp.city or ''}, {emp_state} {matched_emp.postal_code or ''}".strip(" ,") if matched_emp else ""
    emp_full_addr = f"{matched_emp.address or ''}, {emp_csz}".strip(" ,") if matched_emp else ""

    w2_data = {
        "has_db_data": has_db_data,
        "check_count": saved_months_count + len(emp_checks),
        "selected_year": selected_year,
        "selected_emp": selected_emp,
        "employee_id": emp_lid,
        "employee_names": employee_names,
        "ssn": matched_emp.id_number if matched_emp and matched_emp.id_number else "XXX-XX-XXXX",
        "emp_address": emp_full_addr,
        "box1": box1, "box2": box2, "box3": box3, "box4": box4,
        "box5": box5, "box6": box6, "box12": box12, "box16": box16, "box17": box17,
    }
    return render_template("template_US/form_w2.html", company=ctx, w2=w2_data)


# -----------------------------
#  US Form 941 Full Post And All Helper 
# -----------------------------

@us_bp.route("/form-941")
@login_required
def form_941():
    import json
    from sqlalchemy import text

    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    selected_year = str(request.args.get("year") or ctx["tax_year"]).strip()
    selected_q = int(request.args.get("q") or ((datetime.today().month - 1) // 3 + 1))
    if selected_q not in (1, 2, 3, 4):
        selected_q = 1

    quarter_months = {
        1: ("01", "02", "03"),
        2: ("04", "05", "06"),
        3: ("07", "08", "09"),
        4: ("10", "11", "12"),
    }[selected_q]

    # Collect saved monthly records from WorkHours & us_saved_hours (hours_table["tax"] == form_data)
    q_records = {}
    try:
        from models import WorkHours
        for rec in WorkHours.query.filter_by(company_id=cid, year=selected_year).all():
            m_pad = str(rec.month).strip().zfill(2)
            if m_pad in quarter_months:
                raw = getattr(rec, "data", None) or getattr(rec, "hours_data", None) or getattr(rec, "hours_table", None)
                if raw:
                    q_records[f"{rec.employee_id}_{m_pad}"] = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        db.session.rollback()

    try:
        rows = db.session.execute(text("""
            SELECT employee_id, month, hours_json FROM us_saved_hours
            WHERE company_id = :cid AND year = :y
        """), {"cid": cid, "y": selected_year}).fetchall()
        for row in rows:
            m_pad = str(row[1]).strip().zfill(2)
            key = f"{row[0]}_{m_pad}"
            if m_pad in quarter_months and key not in q_records and row[2]:
                q_records[key] = json.loads(row[2])
    except Exception:
        db.session.rollback()

    # Also include any USPaycheck records for this quarter
    all_checks = USPaycheck.query.filter_by(company_id=cid).all()
    q_checks = [
        c for c in all_checks
        if str(c.pay_date or "").endswith(selected_year)
        and str(c.pay_date or "")[:2] in quarter_months
        and str(c.pay_frequency or "") != "1099-NEC"
    ]

    emp_ids = set()
    line2 = 0.0
    line3 = 0.0
    fica_wages = 0.0
    deposits = 0.0
    w2_record_count = 0

    for key, parsed in q_records.items():
        tax = parsed.get("tax") or {}
        if str(tax.get("contract_status") or "").strip() in ("contract_employment", "1099"):
            continue
        w2_record_count += 1
        emp_ids.add(key.split("_")[0])

        gross = _parse_us_num(tax.get("gross_salary"))
        taxable = _parse_us_num(tax.get("gross_taxable")) or gross
        fed = _parse_us_num(tax.get("income_tax"))
        ss_emp = _parse_us_num(tax.get("national_insurance_deductions"))
        med_emp = _parse_us_num(tax.get("health_insurance_deductions"))

        line2 += taxable
        line3 += fed
        fica_wages += gross
        # Total Form 941 tax liability = Federal Withholding + Employee & Employer FICA (2x SS + 2x Medicare)
        deposits += fed + (ss_emp * 2) + (med_emp * 2)

    for c in q_checks:
        if c.employee_name:
            emp_ids.add(c.employee_name)
        line2 += (c.gross_pay - c.pretax_401k - c.pretax_health)
        line3 += c.federal_withholding
        fica_wages += (c.gross_pay - c.pretax_health)
        deposits += c.federal_withholding + (c.social_security * 2) + (c.medicare * 2)

    has_db_data = (w2_record_count > 0) or (len(q_checks) > 0)

    f941_data = {
        "has_db_data": has_db_data,
        "check_count": w2_record_count + len(q_checks),
        "selected_year": selected_year,
        "selected_q": selected_q,
        "emp_count": len(emp_ids),
        "line2": round(line2, 2),
        "line3": round(line3, 2),
        "fica_wages": round(fica_wages, 2),
        "deposits": round(deposits, 2),
    }
    return render_template("template_US/form_941.html", company=ctx, f941=f941_data)


# -----------------------------
#  US Form 1099 Full Post And All Helper 
# -----------------------------

@us_bp.route("/form-1099", methods=["GET", "POST"])
@login_required
def form_1099():
    ctx = _get_us_company_context()
    selected_year = str(request.args.get("year") or ctx["tax_year"])
    selected_name = (request.args.get("contractor") or "").strip()

    if request.method == "POST":
        data = request.form.to_dict()
        c_name = (data.get("contractor_name") or "Freelance Contractor LLC").strip()
        tin = (data.get("tin") or "").strip()
        addr = (data.get("address") or "").strip()
        pay_amt = round(float(data.get("payment_amount") or 0), 2)
        fed_wh = round(float(data.get("federal_withheld") or 0), 2)
        memo = (data.get("memo") or "1099 Contractor Services").strip()
        action = data.get("action", "save_and_print")

        # Preview Check Only (No DB Save)
        if action == "preview_check":
            preview_obj = {
                "check_number": int(data.get("check_number") or 5001),
                "pay_date": ctx["today_us"],
                "employee_name": c_name,
                "pay_frequency": "1099-NEC Contractor",
                "memo": memo,
                "gross_pay": pay_amt,
                "federal_withholding": fed_wh,
                "social_security": 0.0,
                "medicare": 0.0,
                "state_tax": 0.0,
                "net_pay": round(max(0.0, pay_amt - fed_wh), 2),
                "net_pay_words": amount_to_check_words(max(0.0, pay_amt - fed_wh)),
            }
            return render_template(
                "template_US/check_print.html",
                company=ctx,
                check=preview_obj,
                ytd_gross=pay_amt,
                ytd_fed=fed_wh,
                ytd_ss=0.0,
                ytd_med=0.0,
                ytd_state=0.0,
                ytd_net=preview_obj["net_pay"],
            )

        # Save Contractor Payment to PostgreSQL & Print Check
        contractor = USContractor.query.filter_by(company_id=ctx["id"], contractor_name=c_name).first()
        if not contractor:
            contractor = USContractor(
                company_id=ctx["id"],
                contractor_name=c_name,
                tin=tin,
                address=addr,
                total_paid_ytd=0.0,
                federal_withheld_ytd=0.0,
            )
            db.session.add(contractor)
        else:
            if tin:
                contractor.tin = tin
            if addr:
                contractor.address = addr

        contractor.total_paid_ytd = round((contractor.total_paid_ytd or 0.0) + pay_amt, 2)
        contractor.federal_withheld_ytd = round((contractor.federal_withheld_ytd or 0.0) + fed_wh, 2)

        last_check = (
            USPaycheck.query
            .filter_by(company_id=ctx["id"])
            .order_by(USPaycheck.check_number.desc())
            .first()
        )
        next_check_num = (last_check.check_number + 1) if last_check else 5001
        net_paid = round(max(0.0, pay_amt - fed_wh), 2)

        chk = USPaycheck(
            company_id=ctx["id"],
            employee_name=c_name,
            check_number=next_check_num,
            pay_date=ctx["today_us"],
            pay_frequency="1099-NEC",
            payment_method="Check",
            memo=memo,
            gross_pay=pay_amt,
            federal_withholding=fed_wh,
            social_security=0.0,
            medicare=0.0,
            state_tax=0.0,
            total_taxes=fed_wh,
            net_pay=net_paid,
            net_pay_words=amount_to_check_words(net_paid),
        )
        db.session.add(chk)
        db.session.commit()
        return redirect(url_for("us_app.print_check", check_id=chk.id))


    saved_1099_by_emp = {}
    all_saved = {}
    try:
        from models import WorkHours
        for rec in WorkHours.query.filter_by(company_id=ctx["id"], year=selected_year).all():
            raw = getattr(rec, "data", None) or getattr(rec, "hours_data", None) or getattr(rec, "hours_table", None)
            if raw:
                all_saved[f"{rec.employee_id}_{str(rec.month).zfill(2)}"] = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        db.session.rollback()

    try:
        rows = db.session.execute(text("""
            SELECT employee_id, month, hours_json FROM us_saved_hours
            WHERE company_id = :cid AND year = :y
        """), {"cid": ctx["id"], "y": selected_year}).fetchall()
        for row in rows:
            key = f"{row[0]}_{str(row[1]).zfill(2)}"
            if key not in all_saved and row[2]:
                all_saved[key] = json.loads(row[2])
    except Exception:
        db.session.rollback()

    for key, parsed in all_saved.items():
        tax = parsed.get("tax") or {}
        if str(tax.get("contract_status") or "").strip() not in ("contract_employment", "1099"):
            continue
        emp_lid = int(key.split("_")[0])
        emp_obj = Employee.query.filter_by(company_id=ctx["id"], local_id=emp_lid).first()
        c_name = (emp_obj.employee_name if emp_obj else tax.get("employee_name") or f"Contractor #{emp_lid}").strip()
        if c_name not in saved_1099_by_emp:
            saved_1099_by_emp[c_name] = {
                "contractor_name": c_name,
                "tin": (emp_obj.id_number if emp_obj else tax.get("id_number")) or "",
                "address": (f"{emp_obj.address or ''}, {emp_obj.city or ''} {emp_obj.postal_code or ''}".strip(" ,") if emp_obj else ""),
                "total_paid_ytd": 0.0,
                "federal_withheld_ytd": 0.0,
            }
        saved_1099_by_emp[c_name]["total_paid_ytd"] = round(saved_1099_by_emp[c_name]["total_paid_ytd"] + _parse_us_num(tax.get("gross_salary")), 2)
        saved_1099_by_emp[c_name]["federal_withheld_ytd"] = round(saved_1099_by_emp[c_name]["federal_withheld_ytd"] + _parse_us_num(tax.get("income_tax")), 2)

    contractors = USContractor.query.filter_by(company_id=ctx["id"]).order_by(USContractor.contractor_name).all()
    existing_names = {c.contractor_name for c in contractors}
    for c_name, info in saved_1099_by_emp.items():
        if c_name not in existing_names:
            contractors.append(type("SavedContractor", (), info)())

    active_c = next((c for c in contractors if c.contractor_name == selected_name), contractors[0] if contractors else None)

    return render_template(
        "template_US/form_1099.html",
        company=ctx,
        contractors=contractors,
        active_c=active_c,
        selected_year=selected_year,
    )



# -----------------------------
#  US Form 1040 Full Post And All Helper 
# -----------------------------

def _parse_us_num(val):
    if val is None or val == "":
        return 0.0
    try:
        return float(str(val).replace("$", "").replace(",", "").strip())
    except ValueError:
        return 0.0


def _lookup_employee_1099_income(cid, tax_year_str, matched_emp):
    """
    Checks saved Form 1099-NEC records in USContractor for the selected employee
    by matching SSN/TIN or full name for the given tax year.
    """
    if not matched_emp:
        return 0.0

    emp_ssn = (matched_emp.id_number or "").strip()
    emp_name = (matched_emp.employee_name or "").strip().lower()
    total_1099 = 0.0

    try:
        contractors = USContractor.query.filter_by(company_id=cid, tax_year=int(tax_year_str)).all()
        for c in contractors:
            c_tin = (c.tin or "").strip()
            c_name = (c.contractor_name or "").strip().lower()
            if (emp_ssn and c_tin and emp_ssn == c_tin) or (emp_name and c_name == emp_name):
                total_1099 += float(c.ytd_paid or 0.0)
    except Exception:
        db.session.rollback()

    return round(total_1099, 2)


def _collect_saved_12m_payroll(cid, tax_year_str, employee_id=None):
    """Sums all saved monthly timesheet/payroll records from WorkHours & us_saved_hours for the tax year."""
    import json
    from sqlalchemy import text

    records_by_key = {}

    # 1. Read from WorkHours model if present
    try:
        from models import WorkHours
        q = WorkHours.query.filter_by(company_id=cid, year=tax_year_str)
        if employee_id:
            q = q.filter_by(employee_id=int(employee_id))
        for rec in q.all():
            raw = getattr(rec, "data", None) or getattr(rec, "hours_data", None) or getattr(rec, "hours_table", None)
            if raw:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                key = f"{rec.employee_id}_{str(rec.month).zfill(2)}"
                records_by_key[key] = parsed
    except Exception:
        db.session.rollback()

    # 2. Read from us_saved_hours fallback table
    try:
        if employee_id:
            rows = db.session.execute(text("""
                SELECT employee_id, month, hours_json FROM us_saved_hours
                WHERE company_id = :cid AND year = :y AND employee_id = :eid
            """), {"cid": cid, "y": tax_year_str, "eid": int(employee_id)}).fetchall()
        else:
            rows = db.session.execute(text("""
                SELECT employee_id, month, hours_json FROM us_saved_hours
                WHERE company_id = :cid AND year = :y
            """), {"cid": cid, "y": tax_year_str}).fetchall()

        for row in rows:
            key = f"{row[0]}_{str(row[1]).zfill(2)}"
            if key not in records_by_key and row[2]:
                records_by_key[key] = json.loads(row[2])
    except Exception:
        db.session.rollback()

    w2_wages_total = 0.0
    nec_1099_total = 0.0
    fed_withheld_total = 0.0

    for parsed in records_by_key.values():
        tax = parsed.get("tax") or {}
        contract_status = str(tax.get("contract_status") or "").strip()
        gross = _parse_us_num(tax.get("gross_salary"))
        taxable_gross = _parse_us_num(tax.get("gross_taxable")) or gross
        fed_tax = _parse_us_num(tax.get("income_tax"))

        if contract_status in ("contract_employment", "1099"):
            nec_1099_total += gross
        else:
            w2_wages_total += taxable_gross
            fed_withheld_total += fed_tax

    return round(w2_wages_total, 2), round(nec_1099_total, 2), round(fed_withheld_total, 2)


@us_bp.route("/form-1040", methods=["GET", "POST"])
@login_required
def form_1040():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    tax_year_str = str(request.values.get("tax_year") or ctx["tax_year"])
    result = None
    is_clear = request.args.get("clear") == "1"
    selected_emp_id = "" if is_clear else (request.values.get("employee_id") or "").strip()

    employees = Employee.query.filter_by(company_id=cid).order_by(Employee.local_id.asc()).all()
    if not is_clear and not selected_emp_id and employees:
        selected_emp_id = str(employees[0].local_id or employees[0].id)

    matched_emp = None
    us_emp = None
    default_filing = "single"
    emp_email = ""
    if selected_emp_id.isdigit():
        emp_lid = int(selected_emp_id)
        matched_emp = (
            Employee.query.filter_by(local_id=emp_lid, company_id=cid).first()
            or Employee.query.filter_by(id=emp_lid, company_id=cid).first()
        )
        us_emp = USEmployee.query.filter_by(company_id=cid, local_id=emp_lid).first()
        if us_emp and getattr(us_emp, "filing_status", None):
            default_filing = us_emp.filing_status
        if matched_emp:
            emp_email = (getattr(matched_emp, "email", None) or "").strip()

    if is_clear:
        w2_wages_ytd = 0.0
        w2_fed_withheld_ytd = 0.0
        total_biz_ytd = 0.0
    else:
        # 1. Auto-sum Paid US Invoices for current tax year -> Line 8 (Schedule C Business Income)
        paid_invoices = USInvoice.query.filter_by(company_id=cid, status="Paid").all()
        paid_biz_ytd = round(
            sum(i.sub_total for i in paid_invoices if str(i.issue_date or "").endswith(tax_year_str)),
            2,
        )

        # 2. Auto-sum Saved 12-Month Timesheet/Payroll Records (WorkHours + us_saved_hours)
        saved_w2_wages, saved_1099_income, saved_fed_withheld = _collect_saved_12m_payroll(
            cid, tax_year_str, selected_emp_id if selected_emp_id.isdigit() else None
        )

        # 3. Also lookup any Form 1099-NEC saved for this selected employee (matched by SSN/TIN or Name)
        contractor_1099_income = _lookup_employee_1099_income(cid, tax_year_str, matched_emp)

        # 4. Also include any USPaycheck records if present
        all_checks = USPaycheck.query.filter_by(company_id=cid).all()
        emp_name_filter = (matched_emp.employee_name or "").strip().lower() if matched_emp else ""
        w2_checks = [
            c for c in all_checks
            if str(c.pay_date or "").endswith(tax_year_str)
            and str(c.pay_frequency or "") != "1099-NEC"
            and (not emp_name_filter or str(c.employee_name or "").strip().lower() == emp_name_filter)
        ]
        w2_wages_ytd = round(saved_w2_wages + sum(c.gross_pay - c.pretax_401k - c.pretax_health for c in w2_checks), 2)
        w2_fed_withheld_ytd = round(saved_fed_withheld + sum(c.federal_withholding for c in w2_checks), 2)
        total_biz_ytd = round(paid_biz_ytd + saved_1099_income + contractor_1099_income, 2)

    if request.method == "POST":
        inputs = request.form.to_dict()
        if not (inputs.get("recipient_email") or "").strip():
            inputs["recipient_email"] = emp_email
        biz_1099_val = _parse_us_num(inputs.get("business_income_1099"))
        other_val = _parse_us_num(inputs.get("other_income"))
        combined_other = round(biz_1099_val + other_val, 2)
        total_credits_val = round(
            _parse_us_num(inputs.get("child_tax_credit")) + _parse_us_num(inputs.get("other_credits")),
            2,
        )
        result = calculate_form_1040(
            filing_status=inputs.get("filing_status", default_filing),
            wages_w2=_parse_us_num(inputs.get("wages_w2")),
            interest_income=_parse_us_num(inputs.get("interest_income")),
            dividend_income=_parse_us_num(inputs.get("dividend_income")),
            other_income=combined_other,
            itemized_deductions=_parse_us_num(inputs.get("itemized_deductions")) if inputs.get("deduction_mode") == "itemized" else 0.0,
            federal_tax_withheld=_parse_us_num(inputs.get("federal_tax_withheld")),
            estimated_tax_payments=_parse_us_num(inputs.get("estimated_tax_payments")),
            child_tax_credit=total_credits_val,
            tax_year=int(tax_year_str) if tax_year_str.isdigit() else 2026,
            is_self_employed_1099=(biz_1099_val > 0),
        )
    else:
        inputs = {
            "filing_status": default_filing,
            "wages_w2": f"{w2_wages_ytd:.2f}" if w2_wages_ytd > 0 else "",
            "business_income_1099": f"{total_biz_ytd:.2f}" if total_biz_ytd > 0 else "",
            "federal_tax_withheld": f"{w2_fed_withheld_ytd:.2f}" if w2_fed_withheld_ytd > 0 else "",
            "recipient_email": "" if is_clear else emp_email,
        }
        # Auto-calculate summary immediately on page open when saved payroll/invoices exist
        if not is_clear and (w2_wages_ytd > 0 or total_biz_ytd > 0):
            result = calculate_form_1040(
                filing_status=default_filing,
                wages_w2=w2_wages_ytd,
                other_income=total_biz_ytd,
                federal_tax_withheld=w2_fed_withheld_ytd,
                tax_year=int(tax_year_str) if tax_year_str.isdigit() else 2026,
                is_self_employed_1099=(total_biz_ytd > 0),
            )

    return render_template(
        "template_US/form_1040.html",
        company=ctx,
        result=result,
        inputs=inputs,
        std_deductions=STANDARD_DEDUCTION_2026,
        paid_biz_ytd=total_biz_ytd,
        w2_wages_ytd=w2_wages_ytd,
        w2_fed_withheld_ytd=w2_fed_withheld_ytd,
        employees=employees,
        selected_employee_id=selected_emp_id,
        selected_emp_email="" if is_clear else emp_email,
    )



@us_bp.route("/api/calc-1040", methods=["POST"])
@login_required
def api_calc_1040():
    data = request.get_json(silent=True) or {}
    res = calculate_form_1040(**data)
    return jsonify(res)


def _get_full_12m_employee_summary(cid, tax_year_str, employee_id=None):
    """Collects full 12-month YTD totals (wages, FICA, federal/state tax) from saved timesheets."""
    import json
    from sqlalchemy import text

    records_by_key = {}

    # 1. Read from WorkHours model
    try:
        from models import WorkHours
        q = WorkHours.query.filter_by(company_id=cid, year=tax_year_str)
        if employee_id:
            q = q.filter_by(employee_id=int(employee_id))
        for rec in q.all():
            raw = getattr(rec, "data", None) or getattr(rec, "hours_data", None) or getattr(rec, "hours_table", None)
            if raw:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                records_by_key[f"{rec.employee_id}_{str(rec.month).zfill(2)}"] = parsed
    except Exception:
        db.session.rollback()

    # 2. Read from us_saved_hours fallback table
    try:
        if employee_id:
            rows = db.session.execute(text("""
                SELECT employee_id, month, hours_json FROM us_saved_hours
                WHERE company_id = :cid AND year = :y AND employee_id = :eid
            """), {"cid": cid, "y": tax_year_str, "eid": int(employee_id)}).fetchall()
        else:
            rows = db.session.execute(text("""
                SELECT employee_id, month, hours_json FROM us_saved_hours
                WHERE company_id = :cid AND year = :y
            """), {"cid": cid, "y": tax_year_str}).fetchall()

        for row in rows:
            key = f"{row[0]}_{str(row[1]).zfill(2)}"
            if key not in records_by_key and row[2]:
                records_by_key[key] = json.loads(row[2])
    except Exception:
        db.session.rollback()

    totals = {
        "gross_wages": 0.0,
        "taxable_wages": 0.0,
        "nec_1099": 0.0,
        "fed_tax": 0.0,
        "ss_tax": 0.0,
        "medicare_tax": 0.0,
        "state_tax": 0.0,
        "k401": 0.0,
        "emp_ids": set(),
    }

    for key, parsed in records_by_key.items():
        emp_part = key.split("_")[0]
        if emp_part.isdigit():
            totals["emp_ids"].add(int(emp_part))

        tax = parsed.get("tax") or {}
        contract_status = str(tax.get("contract_status") or "").strip()
        gross = _parse_us_num(tax.get("gross_salary"))
        taxable = _parse_us_num(tax.get("gross_taxable")) or gross

        if contract_status in ("contract_employment", "1099"):
            totals["nec_1099"] += gross
        else:
            totals["gross_wages"] += gross
            totals["taxable_wages"] += taxable
            totals["fed_tax"] += _parse_us_num(tax.get("income_tax"))
            totals["ss_tax"] += _parse_us_num(tax.get("national_insurance_deductions"))
            totals["medicare_tax"] += _parse_us_num(tax.get("health_insurance_deductions"))
            totals["state_tax"] += _parse_us_num(tax.get("final_city_tax_benefit"))
            totals["k401"] += _parse_us_num(tax.get("employee_pension_fund"))

    return totals


# -----------------------------
#  Download File Official TAX IRS Pdf 
# -----------------------------

@us_bp.route("/official-pdf/<form_code>", methods=["GET", "POST"])
@login_required
def download_official_irs_pdf(form_code):
    import json
    from sqlalchemy import text

    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    code = str(form_code or "").lower().strip()
    payload = request.form.to_dict() if request.method == "POST" else request.args.to_dict()

    tax_year_str = str(payload.get("tax_year") or ctx["tax_year"])
    selected_emp_id = (payload.get("employee_id") or session.get("selected_employee_id") or "").strip()

    # Resolve target employee (default to first employee in company if not specified)
    emp = None
    us_emp = None
    if selected_emp_id.isdigit():
        lid = int(selected_emp_id)
        emp = Employee.query.filter_by(local_id=lid, company_id=cid).first() or Employee.query.filter_by(id=lid, company_id=cid).first()
    if not emp:
        emp = Employee.query.filter_by(company_id=cid).order_by(Employee.local_id.asc()).first()

    emp_lid = int(emp.local_id or emp.id) if emp else None
    if emp_lid:
        us_emp = USEmployee.query.filter_by(company_id=cid, local_id=emp_lid).first()

    # Pull latest saved monthly tax dict (form_data) for this employee to get filing_status if needed
    saved_tax_dict = {}
    if emp_lid:
        try:
            from models import WorkHours
            rec = WorkHours.query.filter_by(company_id=cid, employee_id=emp_lid, year=tax_year_str).order_by(WorkHours.month.desc()).first()
            if rec:
                raw = getattr(rec, "data", None) or getattr(rec, "hours_data", None) or getattr(rec, "hours_table", None)
                if raw:
                    parsed = json.loads(raw) if isinstance(raw, str) else raw
                    saved_tax_dict = parsed.get("tax") or {}
        except Exception:
            db.session.rollback()

        if not saved_tax_dict:
            try:
                row = db.session.execute(text("""
                    SELECT hours_json FROM us_saved_hours
                    WHERE company_id = :cid AND employee_id = :eid AND year = :y
                    ORDER BY month DESC LIMIT 1
                """), {"cid": cid, "eid": emp_lid, "y": tax_year_str}).fetchone()
                if row and row[0]:
                    parsed = json.loads(row[0])
                    saved_tax_dict = parsed.get("tax") or {}
            except Exception:
                db.session.rollback()

    # Resolve Filing Status from Form POST -> USEmployee -> Saved form_data -> default "single"
    resolved_filing = (
        (payload.get("filing_status") or "").strip()
        or (getattr(us_emp, "filing_status", None) or "").strip()
        or (saved_tax_dict.get("filing_status") or "").strip()
        or (saved_tax_dict.get("tax_credit_points") or "").strip()
        or "single"
    )
    if resolved_filing not in ("single", "married_joint", "married_separate", "head_of_household"):
        resolved_filing = "single"
    payload["filing_status"] = resolved_filing
    payload["tax_year"] = tax_year_str

    # Inject active company defaults automatically
    payload.setdefault("ein", ctx["ein"])
    payload.setdefault("payer_tin", ctx["ein"])
    payload.setdefault("employer_name", ctx["name"])
    payload.setdefault("employer_name_address", f"{ctx['name']}, {ctx['address']}")
    payload.setdefault("payer_name_address", f"{ctx['name']}, {ctx['address']}")
    payload.setdefault("address", ctx["address"])

    # Inject employee identity details if available
    if emp:
        full_name = (emp.employee_name or "").strip()
        name_parts = full_name.split(" ", 1)
        first_name = name_parts[0] if name_parts else ""
        last_name = name_parts[1] if len(name_parts) > 1 else ""
        emp_addr = (emp.address or "").strip()
        emp_state = getattr(us_emp, "state", "NY") or "NY"
        emp_csz = f"{emp.city or ''}, {emp_state} {emp.postal_code or ''}".strip(" ,")

        payload.setdefault("first_name", first_name)
        payload.setdefault("last_name", last_name)
        payload.setdefault("employee_name", full_name)
        payload.setdefault("recipient_name", full_name)
        payload.setdefault("ssn", emp.id_number or "")
        payload.setdefault("recipient_tin", emp.id_number or "")
        payload.setdefault("employee_address", f"{emp_addr}, {emp_csz}".strip(" ,"))
        payload.setdefault("recipient_address", f"{emp_addr}, {emp_csz}".strip(" ,"))
        if code in ("f1040", "fw4"):
            payload["address"] = emp_addr or payload["address"]
            payload.setdefault("city_state_zip", emp_csz)

    # Pull 12-month saved payroll totals from WorkHours / us_saved_hours
    emp_ytd = _get_full_12m_employee_summary(cid, tax_year_str, emp_lid)
    company_ytd = _get_full_12m_employee_summary(cid, tax_year_str, None)

    # Pull paid US invoices YTD + Form 1099-NEC saved for this employee
    paid_invoices = USInvoice.query.filter_by(company_id=cid, status="Paid").all()
    paid_biz_ytd = round(sum(i.sub_total for i in paid_invoices if str(i.issue_date or "").endswith(tax_year_str)), 2)
    contractor_1099_income = _lookup_employee_1099_income(cid, tax_year_str, emp)

    # Auto-populate form-specific fields from saved 12-month data if empty or 0
    if code == "f1040":
        if _parse_us_num(payload.get("wages_w2")) == 0 and emp_ytd["taxable_wages"] > 0:
            payload["wages_w2"] = emp_ytd["taxable_wages"]
        if _parse_us_num(payload.get("federal_tax_withheld")) == 0 and emp_ytd["fed_tax"] > 0:
            payload["federal_tax_withheld"] = emp_ytd["fed_tax"]
        combined_saved_1099 = round(paid_biz_ytd + emp_ytd["nec_1099"] + contractor_1099_income, 2)
        if _parse_us_num(payload.get("business_income_1099")) == 0 and combined_saved_1099 > 0:
            payload["business_income_1099"] = combined_saved_1099

        biz_1099_val = _parse_us_num(payload.get("business_income_1099"))
        other_val = _parse_us_num(payload.get("other_income"))
        combined_other = round(biz_1099_val + other_val, 2)
        total_credits_val = round(
            _parse_us_num(payload.get("child_tax_credit")) + _parse_us_num(payload.get("other_credits")),
            2,
        )

        calc = calculate_form_1040(
            filing_status=resolved_filing,
            wages_w2=_parse_us_num(payload.get("wages_w2")),
            interest_income=_parse_us_num(payload.get("interest_income")),
            dividend_income=_parse_us_num(payload.get("dividend_income")),
            other_income=combined_other,
            itemized_deductions=_parse_us_num(payload.get("itemized_deductions")) if payload.get("deduction_mode") == "itemized" else 0.0,
            federal_tax_withheld=_parse_us_num(payload.get("federal_tax_withheld")),
            estimated_tax_payments=_parse_us_num(payload.get("estimated_tax_payments")),
            child_tax_credit=total_credits_val,
            tax_year=int(tax_year_str) if tax_year_str.isdigit() else 2026,
            is_self_employed_1099=(biz_1099_val > 0),
        )
        payload.update(calc)

    elif code == "fw2":
        emp_state = (
            (payload.get("state") or "").strip().upper()
            or (getattr(us_emp, "state", None) or "").strip().upper()
            or (saved_tax_dict.get("employee_state") or "").strip().upper()
            or "FL"
        )
        no_income_tax_states = {"AK", "FL", "NV", "NH", "SD", "TN", "TX", "WA", "WY"}

        payload.setdefault("box1", round(emp_ytd["taxable_wages"], 2))
        payload.setdefault("box2", round(emp_ytd["fed_tax"], 2))
        payload.setdefault("box3", round(emp_ytd["gross_wages"], 2))
        payload.setdefault("box4", round(emp_ytd["ss_tax"], 2))
        payload.setdefault("box5", round(emp_ytd["gross_wages"], 2))
        payload.setdefault("box6", round(emp_ytd["medicare_tax"], 2))

        if emp_state not in no_income_tax_states or round(emp_ytd["state_tax"], 2) > 0:
            payload.setdefault("box15_state", emp_state)
            payload.setdefault("box15_ein", ctx["ein"])
            payload.setdefault("box16", round(emp_ytd["taxable_wages"], 2))
            payload.setdefault("box17", round(emp_ytd["state_tax"], 2))

    elif code == "fw4" and us_emp:
        if getattr(us_emp, "step2_multiple_jobs", False):
            payload.setdefault("step2_multiple_jobs", "1")
        payload.setdefault("step3_dependents_credit", round(float(getattr(us_emp, "dependents_credit", 0) or 0), 2))
        payload.setdefault("step4c_extra_withholding", round(float(getattr(us_emp, "extra_withholding", 0) or 0), 2))

    elif code == "f1099nec":
        payload.setdefault("box1", round(contractor_1099_income or emp_ytd["nec_1099"] or paid_biz_ytd, 2))
        payload.setdefault("box4", round(emp_ytd["fed_tax"], 2))
        payload.setdefault("box7", round(emp_ytd["state_tax"], 2))

    elif code == "f941":
        payload.setdefault("city", ctx.get("city", ""))
        payload.setdefault("state", ctx.get("state") or "FL")
        payload.setdefault("zip_code", ctx.get("postal_code", ""))
        payload.setdefault("quarter", str(payload.get("q") or payload.get("quarter") or ((datetime.today().month - 1) // 3 + 1)))
        ss_combined = round(company_ytd["gross_wages"] * 0.124, 2)
        med_combined = round(company_ytd["gross_wages"] * 0.029, 2)
        total_941_tax = round(company_ytd["fed_tax"] + ss_combined + med_combined, 2)
        payload.setdefault("emp_count", str(len(company_ytd["emp_ids"]) or len(Employee.query.filter_by(company_id=cid).all())))
        payload.setdefault("line2", round(company_ytd["taxable_wages"], 2))
        payload.setdefault("line3", round(company_ytd["fed_tax"], 2))
        payload.setdefault("line5a_wages", round(company_ytd["gross_wages"], 2))
        payload.setdefault("line5a_tax", ss_combined)
        payload.setdefault("line5c_wages", round(company_ytd["gross_wages"], 2))
        payload.setdefault("line5c_tax", med_combined)
        payload.setdefault("line5e", round(ss_combined + med_combined, 2))
        payload.setdefault("line12", total_941_tax)
        payload.setdefault("line13", total_941_tax)

    pdf_stream = fill_official_irs_pdf(code, payload)

    raw_label = ctx.get("name") if code == "f941" else (payload.get("employee_name") or payload.get("recipient_name") or ctx.get("name") or "Taxpayer")
    safe_emp_name = "".join(c if c.isalnum() or c in (" ", "-", "_") else "" for c in str(raw_label)).strip().replace(" ", "_") or "Taxpayer"
    filename = f"IRS_{code.upper()}_{safe_emp_name}_{tax_year_str}.pdf"

    # Send signed official PDF via email if "Email Signed Form PDF" was clicked
    if payload.get("action") == "email_pdf":
        from flask import current_app
        from flask_mail import Message

        mail_ext = current_app.extensions.get("mail")
        if not mail_ext:
            flash("Mail service is not configured on the server.", "danger")
            return redirect(request.referrer or url_for("us_app.form_1040"))

        recipient_email = (payload.get("recipient_email") or (emp.email if emp else "") or "").strip()
        employer_email = (payload.get("employer_email") or ctx.get("email") or "").strip()
        recipients = [e for e in dict.fromkeys([recipient_email, employer_email]) if e]

        if not recipients:
            flash("Please enter at least one email address (Taxpayer or Company Email) before sending.", "warning")
            return redirect(request.referrer or url_for("us_app.form_1040"))

        try:
            msg = Message(
                subject=f"IRS Form {code.upper()} ({tax_year_str}) — Signed Copy ({raw_label})",
                recipients=recipients,
                body=f"Attached is your signed official IRS Form {code.upper()} for tax year {tax_year_str}.\n\nGenerated by {ctx.get('name', 'QuickBill US')}.",
            )
            msg.attach(filename, "application/pdf", pdf_stream.getvalue())
            mail_ext.send(msg)
            flash(f"Signed Form {code.upper()} PDF emailed to: {', '.join(recipients)}", "success")
        except Exception as mail_err:
            flash(f"Email delivery failed: {mail_err}", "danger")

        return redirect(request.referrer or url_for("us_app.form_1040"))

    return send_file(
        pdf_stream,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
    )


@us_bp.route("/official-pdf/<form_code>/fields")
@login_required
def debug_irs_pdf_fields(form_code):
    from .pdf_filler import inspect_pdf_fields
    return jsonify({"form": form_code, "fields": inspect_pdf_fields(form_code)})


# -----------------------------
#  US Employee 
# -----------------------------

@us_bp.route("/employee", methods=["GET", "POST"])
@login_required
def us_employee():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    if request.method == "POST":
        emp_id = (request.form.get("employee_id") or "").strip()
        title_prefix = (request.form.get("title_prefix") or "Mr.").strip()
        emp_name = (request.form.get("employee_name") or "").strip()
        id_num = (request.form.get("id_number") or "").strip()
        emp_date = (request.form.get("date") or ctx["today_us"]).strip()
        marital_status = (request.form.get("marital_status") or "Single").strip()
        hire_date = (request.form.get("hire_date") or datetime.today().strftime("%Y-%m-%d")).strip()
        address = (request.form.get("address") or "").strip()
        city = (request.form.get("city") or "").strip()
        state = (request.form.get("state") or "NY").strip().upper()
        postal = (request.form.get("postal_code") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        contract = (request.form.get("contract_status") or "contract_personal").strip()
        msg = (request.form.get("message") or "").strip()

        pay_type = (request.form.get("pay_type") or "hourly").strip()
        pay_rate = float(request.form.get("pay_rate") or 0.0)
        overtime_rule = (request.form.get("overtime_rule") or "flsa_40").strip()
        department = (request.form.get("department") or "").strip()
        pto_accrual_rate = float(request.form.get("pto_accrual_rate") or 8.0)

        filing_status = (request.form.get("filing_status") or "single").strip()
        dependents_credit = float(request.form.get("dependents_credit") or 0.0)
        extra_withholding = float(request.form.get("extra_withholding") or 0.0)
        retirement_401k_pct = float(request.form.get("retirement_401k_pct") or 0.0)
        health_insurance_deduction = float(request.form.get("health_insurance_deduction") or 0.0)
        state_tax_rate_override = float(request.form.get("state_tax_rate_override") or 0.0)

        emp = None
        if emp_id.isdigit():
            emp = (
                Employee.query.filter_by(local_id=int(emp_id), company_id=cid).first()
                or Employee.query.filter_by(id=int(emp_id), company_id=cid).first()
            )

        is_new = emp is None
        if is_new:
            last_e = Employee.query.filter_by(company_id=cid).order_by(Employee.local_id.desc()).first()
            next_lid = (int(last_e.local_id) if (last_e and last_e.local_id) else 0) + 1
            emp = Employee(company_id=cid, local_id=next_lid, role="employee", is_active=True)
            db.session.add(emp)

        emp.employee_name = emp_name
        emp.id_number = id_num
        emp.date = emp_date
        emp.address = address
        emp.city = city
        emp.postal_code = postal
        emp.mobile_phone = phone
        if hasattr(emp, "phone"):
            emp.phone = phone
        emp.email = email
        emp.contract_status = contract
        emp.message = msg
        db.session.flush()

        lid = int(emp.local_id or emp.id)
        us_emp = USEmployee.query.filter_by(company_id=cid, local_id=lid).first()
        if not us_emp:
            us_emp = USEmployee(company_id=cid, local_id=lid)
            db.session.add(us_emp)

        parts = emp_name.split(" ", 1)
        us_fields = {
            "first_name": parts[0] if parts else emp_name,
            "last_name": parts[1] if len(parts) > 1 else "",
            "ssn": id_num,
            "title_prefix": title_prefix,
            "marital_status": marital_status,
            "address": address,
            "city": city,
            "state": state,
            "zip_code": postal,
            "city_state_zip": f"{city}, {state} {postal}".strip(", "),
            "phone": phone,
            "email": email,
            "hire_date": hire_date,
            "department": department,
            "pay_type": pay_type,
            "pay_rate": pay_rate,
            "overtime_rule": overtime_rule,
            "pto_accrual_rate": pto_accrual_rate,
            "filing_status": filing_status,
            "dependents_credit": dependents_credit,
            "extra_withholding": extra_withholding,
            "retirement_401k_pct": retirement_401k_pct,
            "health_insurance_deduction": health_insurance_deduction,
            "state_tax_rate_override": state_tax_rate_override,
        }
        for attr, val in us_fields.items():
            if hasattr(us_emp, attr):
                setattr(us_emp, attr, val)

        db.session.commit()
        flash("US Employee added successfully!" if is_new else "US Employee updated successfully!", "success")
        return redirect(url_for("us_app.us_employee", employee_id=lid))

    all_employees = Employee.query.filter_by(company_id=cid).order_by(Employee.employee_name).all()
    selected = None
    us_emp = None
    eid_arg = (request.args.get("employee_id") or "").strip()
    if eid_arg.isdigit():
        selected = (
            Employee.query.filter_by(local_id=int(eid_arg), company_id=cid).first()
            or Employee.query.filter_by(id=int(eid_arg), company_id=cid).first()
        )
        if selected:
            us_emp = USEmployee.query.filter_by(
                company_id=cid, local_id=int(selected.local_id or selected.id)
            ).first()

    return render_template(
        "template_US/employee.html",
        company=ctx,
        employee=selected,
        us_emp=us_emp,
        all_employees=all_employees,
        input_date_us=(selected.date if (selected and selected.date) else ctx["today_us"]),
        today=datetime.today().strftime("%Y-%m-%d"),
    )


@us_bp.route("/search_employee_data", methods=["GET", "POST"])
@login_required
def us_search_employee_data():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    name = (request.form.get("search_name") or request.args.get("search_name") or "").strip()
    all_employees = Employee.query.filter_by(company_id=cid).order_by(Employee.employee_name).all()
    selected = Employee.query.filter_by(company_id=cid, employee_name=name).first() if name else None
    us_emp = None
    if selected:
        us_emp = USEmployee.query.filter_by(
            company_id=cid, local_id=int(selected.local_id or selected.id)
        ).first()

    return render_template(
        "template_US/employee.html",
        company=ctx,
        employee=selected,
        us_emp=us_emp,
        all_employees=all_employees,
        input_date_us=(selected.date if (selected and selected.date) else ctx["today_us"]),
        today=datetime.today().strftime("%Y-%m-%d"),
    )


@us_bp.route("/clear_employee_data", methods=["POST"])
@login_required
def us_clear_employee_data():
    return redirect(url_for("us_app.us_employee"))


@us_bp.route("/api/employee/<int:employee_id>", methods=["GET"])
@us_bp.route("/get_employee_details/<int:employee_id>/<month>/<year>", methods=["GET"])
@login_required
def api_us_get_employee(employee_id, month=None, year=None):
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    emp = (
        Employee.query.filter_by(local_id=employee_id, company_id=cid).first()
        or Employee.query.filter_by(id=employee_id, company_id=cid).first()
    )
    if not emp:
        return jsonify({"error": "Employee not found"}), 404

    lid = int(emp.local_id or emp.id)
    us_emp = USEmployee.query.filter_by(company_id=cid, local_id=lid).first()

    existing_record_found = False
    saved_hours_table = {}

    if month and year:
        import json
        m_pad = str(month).strip().zfill(2)
        y_str = str(year).strip()

        # 1. Check main WorkHours table first
        try:
            from models import WorkHours
            rec = WorkHours.query.filter_by(
                company_id=cid, employee_id=lid, month=m_pad, year=y_str
            ).first()
            if rec:
                raw = getattr(rec, "data", None) or getattr(rec, "hours_data", None) or getattr(rec, "hours_table", None)
                if raw:
                    saved_hours_table = json.loads(raw) if isinstance(raw, str) else raw
                    existing_record_found = True
        except Exception:
            db.session.rollback()

        # 2. Check fallback us_saved_hours table if not in WorkHours
        if not existing_record_found:
            try:
                from sqlalchemy import text
                row = db.session.execute(text("""
                    SELECT hours_json FROM us_saved_hours
                    WHERE company_id = :cid AND employee_id = :eid AND month = :m AND year = :y
                """), {"cid": cid, "eid": lid, "m": m_pad, "y": y_str}).fetchone()
                if row and row[0]:
                    saved_hours_table = json.loads(row[0])
                    existing_record_found = True
            except Exception:
                db.session.rollback()

    return jsonify({
        "existing_record_found": existing_record_found,
        "hours_table": saved_hours_table,
        "id": emp.id,
        "local_id": lid,
        "employee_id": lid,
        "title_prefix": getattr(us_emp, "title_prefix", "Mr.") or "Mr.",
        "employee_name": emp.employee_name or "",
        "id_number": emp.id_number or "",
        "marital_status": getattr(us_emp, "marital_status", "Single") or "Single",
        "address": emp.address or "",
        "city": emp.city or "",
        "state": getattr(us_emp, "state", "NY") or "NY",
        "postal_code": emp.postal_code or "",
        "phone": emp.mobile_phone or getattr(emp, "phone", "") or "",
        "mobile_phone": emp.mobile_phone or getattr(emp, "phone", "") or "",
        "email": emp.email or "",
        "contract_status": emp.contract_status or "contract_personal",
        "message": emp.message or "",
        "date": emp.date or ctx["today_us"],
        "hire_date": getattr(us_emp, "hire_date", "") or "",
        "department": getattr(us_emp, "department", "") or "",
        "pay_type": getattr(us_emp, "pay_type", "hourly") or "hourly",
        "hourly_rate": float(getattr(us_emp, "pay_rate", 0.0) or 0.0),
        "overtime_rule": getattr(us_emp, "overtime_rule", "flsa_40") or "flsa_40",
        "pto_accrual_rate": float(getattr(us_emp, "pto_accrual_rate", 8.0) or 8.0),
        "filing_status": getattr(us_emp, "filing_status", "single") or "single",
        "dependents_credit": float(getattr(us_emp, "dependents_credit", 0.0) or 0.0),
        "extra_withholding": float(getattr(us_emp, "extra_withholding", 0.0) or 0.0),
        "retirement_401k_pct": float(getattr(us_emp, "retirement_401k_pct", 0.0) or 0.0),
        "health_insurance_deduction": float(getattr(us_emp, "health_insurance_deduction", 0.0) or 0.0),
        "state_tax_rate_override": float(getattr(us_emp, "state_tax_rate_override", 0.0) or 0.0),
    })


# -----------------------------
#  US Customer 
# -----------------------------

def _render_us_customer(ctx, customer=None):
    all_customers = (USCustomer.query
                     .filter_by(company_id=int(ctx["id"]))
                     .order_by(USCustomer.customer_name)
                     .all())
    return render_template("template_US/customer.html", company=ctx,
                           customer=customer, all_customers=all_customers,
                           input_date_us=customer.date if customer else None)


@us_bp.route("/customer", methods=["GET", "POST"])
@login_required
def us_customer():
    _ensure_us_tables()
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    if request.method == "POST":
        f = request.form
        name = (f.get("customer_name") or "").strip()
        if not name:
            flash("Customer / Company Name is required.", "danger")
            return redirect(url_for("us_app.us_customer"))

        # 1. find by the hidden customer_id (editing a loaded customer)
        c = None
        key = f.get("customer_id", type=int)
        if key:
            c = (USCustomer.query.filter_by(company_id=cid, local_id=key).first()
                 or USCustomer.query.filter_by(company_id=cid, id=key).first())

        # 2. find by name, so the same customer isn't added twice
        if not c:
            c = (USCustomer.query
                 .filter(USCustomer.company_id == cid,
                         db.func.lower(USCustomer.customer_name) == name.lower())
                 .order_by(USCustomer.id.desc())
                 .first())

        # 3. otherwise create a new one
        is_new = c is None
        if is_new:
            last = (db.session.query(db.func.max(USCustomer.local_id))
                    .filter(USCustomer.company_id == cid)
                    .scalar())
            c = USCustomer(company_id=cid, local_id=(last or 0) + 1)
            db.session.add(c)

        c.customer_name = name
        c.date = (f.get("date") or "").strip() or ctx["today_us"]
        for field in ("id_number", "address", "city", "postal_code",
                      "phone", "email", "message"):
            setattr(c, field, (f.get(field) or "").strip())
        c.state = (f.get("state") or c.state or "NY").strip()
        c.contract_status = f.get("contract_status") or "contract_business"

        db.session.commit()
        flash(f"Customer '{name}' {'added' if is_new else 'updated'}!", "success")
        return redirect(url_for("us_app.us_customer", id=c.id))

    sel = request.args.get("id", type=int)
    customer = (USCustomer.query.filter_by(company_id=cid, id=sel).first()
                if sel else None)
    return _render_us_customer(ctx, customer)


@us_bp.route("/search_customer", methods=["POST"])
@login_required
def us_search_customer():
    _ensure_us_tables()
    ctx = _get_us_company_context()
    name = (request.form.get("search_name") or "").strip()
    customer = (USCustomer.query
                .filter_by(company_id=int(ctx["id"]), customer_name=name)
                .order_by(USCustomer.id.desc())
                .first())
    return _render_us_customer(ctx, customer)


@us_bp.route("/clear_customer", methods=["POST"])
@login_required
def us_clear_customer():
    return redirect(url_for("us_app.us_customer"))
    

# -----------------------------
#  US Supplier 
# -----------------------------

@us_bp.route("/supplier", methods=["GET", "POST"])
@login_required
def us_supplier():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    if request.method == "POST":
        sup_id = (request.form.get("supplier_id") or "").strip()
        sup_name = (request.form.get("supplier_name") or "").strip()
        sup_num = (request.form.get("supplier_number") or "").strip()
        sup_date = (request.form.get("date") or ctx["today_us"]).strip()
        address = (request.form.get("address") or "").strip()
        city = (request.form.get("city") or "").strip()
        postal = (request.form.get("postal_code") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        email = (request.form.get("email") or "").strip()
        terms = (request.form.get("payment_terms") or "net30").strip()
        notes = (request.form.get("notes") or "").strip()

        if sup_id.isdigit():
            sup = (
                Supplier.query.filter_by(local_id=int(sup_id), company_id=cid).first()
                or Supplier.query.filter_by(id=int(sup_id), company_id=cid).first()
            )
            if sup:
                sup.supplier_name = sup_name
                sup.supplier_number = sup_num
                sup.date = sup_date
                sup.address = address
                sup.city = city
                sup.postal_code = postal
                sup.phone = phone
                sup.email = email
                sup.payment_terms = terms
                sup.notes = notes
                db.session.commit()
                flash("US Vendor updated successfully!", "success")
                return redirect(url_for("us_app.us_supplier", supplier_id=sup.local_id or sup.id))

        last_s = Supplier.query.filter_by(company_id=cid).order_by(Supplier.local_id.desc()).first()
        next_lid = (int(last_s.local_id) if (last_s and last_s.local_id) else 0) + 1
        new_s = Supplier(
            company_id=cid,
            local_id=next_lid,
            supplier_name=sup_name,
            supplier_number=sup_num,
            date=sup_date,
            address=address,
            city=city,
            postal_code=postal,
            phone=phone,
            email=email,
            payment_terms=terms,
            notes=notes,
        )
        db.session.add(new_s)
        db.session.commit()
        flash("US Vendor added successfully!", "success")
        return redirect(url_for("us_app.us_supplier", supplier_id=next_lid))

    all_suppliers = Supplier.query.filter_by(company_id=cid).order_by(Supplier.supplier_name).all()
    selected = None
    sid = (request.args.get("supplier_id") or "").strip()
    if sid.isdigit():
        selected = (
            Supplier.query.filter_by(local_id=int(sid), company_id=cid).first()
            or Supplier.query.filter_by(id=int(sid), company_id=cid).first()
        )

    return render_template(
        "template_US/supplier.html",
        company=ctx,
        supplier=selected,
        all_suppliers=all_suppliers,
        input_date_us=(selected.date if (selected and selected.date) else ctx["today_us"]),
        today=datetime.today().strftime("%Y-%m-%d"),
    )

@us_bp.route("/search_supplier", methods=["POST"])
@login_required
def us_search_supplier():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    name = (request.form.get("search_supplier") or "").strip()
    all_suppliers = Supplier.query.filter_by(company_id=cid).order_by(Supplier.supplier_name).all()
    selected = Supplier.query.filter_by(company_id=cid, supplier_name=name).first() if name else None
    return render_template(
        "template_US/supplier.html",
        company=ctx,
        supplier=selected,
        all_suppliers=all_suppliers,
        input_date_us=(selected.date if (selected and selected.date) else ctx["today_us"]),
        today=datetime.today().strftime("%Y-%m-%d"),
    )

@us_bp.route("/clear_supplier", methods=["POST"])
@login_required
def us_clear_supplier():
    return redirect(url_for("us_app.us_supplier"))

@us_bp.route("/api/suppliers_list", methods=["GET"])
@login_required
def us_api_suppliers_list():
    try:
        ctx = _get_us_company_context()
        safe_company_id = int(ctx["id"])

        suppliers = Supplier.query.filter_by(company_id=safe_company_id).order_by(Supplier.supplier_name.asc()).all()
        return jsonify([
            {
                "id": s.id,
                "local_id": getattr(s, "local_id", s.id),
                "supplier_name": s.supplier_name or "",
            }
            for s in suppliers
        ])
    except Exception as e:
        print(f"❌ US API Suppliers List Error: {e}")
        return jsonify({"error": str(e)}), 500


# -----------------------------
#  US Products Manager Helpers
# -----------------------------

def _us_ensure_product_folder(company_id, local_id):
    base_dir = current_app.config.get("ITEMS_DIR", "static/items")
    folder = os.path.join(base_dir, f"{str(company_id).strip()}_{str(local_id).strip()}")
    os.makedirs(folder, exist_ok=True)
    return folder


def _us_get_next_inventory_index(inv_folder):
    existing = []
    if os.path.isdir(inv_folder):
        for fname in os.listdir(inv_folder):
            if fname.startswith("inventory_transactions_") and fname.endswith(".json"):
                try:
                    idx = int(fname.replace("inventory_transactions_", "").replace(".json", ""))
                    existing.append(idx)
                except Exception:
                    pass
    return (max(existing) + 1) if existing else 1


def _us_load_inventory_batches(company_id, local_id):
    folder = _us_ensure_product_folder(company_id, local_id)
    inv_folder = os.path.join(folder, "inventory_transactions")
    batches = []

    legacy_path = os.path.join(folder, "inventory_transactions.json")
    if os.path.exists(legacy_path):
        try:
            with open(legacy_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    batches.extend(data)
        except Exception:
            pass

    if os.path.isdir(inv_folder):
        for fname in sorted(os.listdir(inv_folder)):
            if fname.startswith("inventory_transactions_") and fname.endswith(".json"):
                fpath = os.path.join(inv_folder, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        tx = json.load(f)
                        if isinstance(tx, dict):
                            batches.append(tx)
                except Exception:
                    pass

    return batches


def _us_save_inventory_transaction(
    company_id,
    local_id,
    received_date,
    stock_in,
    cost_price,
    supplier_id=None,
    supplier_name=None
):
    safe_company = str(company_id).strip()
    safe_local = str(local_id).strip()

    folder = _us_ensure_product_folder(safe_company, safe_local)
    inv_folder = os.path.join(folder, "inventory_transactions")
    os.makedirs(inv_folder, exist_ok=True)

    next_idx = _us_get_next_inventory_index(inv_folder)
    file_path = os.path.join(inv_folder, f"inventory_transactions_{next_idx}.json")

    product_obj = Product.query.filter_by(local_id=int(safe_local), company_id=int(safe_company)).first()
    raw_name = product_obj.name if product_obj else ""
    raw_desc = product_obj.description if product_obj else ""

    if supplier_id and not supplier_name:
        db_supplier = Supplier.query.filter_by(id=int(supplier_id), company_id=int(safe_company)).first()
        if db_supplier:
            supplier_name = db_supplier.supplier_name

    clean_date = received_date
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            clean_date = datetime.strptime(received_date, fmt).strftime("%m/%d/%Y")
            break
        except Exception:
            pass

    new_transaction = {
        "product_local_id": int(safe_local),
        "received_date": clean_date,
        "stock_in": int(float(stock_in or 0)),
        "cost_price": float(cost_price or 0.0),
        "supplier_id": int(supplier_id) if supplier_id else None,
        "supplier_name": supplier_name or "Opening / General Stock",
        "name": raw_name,
        "description": raw_desc,
    }

    with open(file_path, "w", encoding="utf-8") as f:
        json.dump(new_transaction, f, ensure_ascii=False, indent=4)

    return file_path


@us_bp.route("/products", methods=["GET", "POST"])
@us_bp.route("/products_manage", methods=["GET", "POST"])
@login_required
def us_products_manage():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    if request.method == "POST":
        prod_id = (request.form.get("id") or "").strip()
        sku = (request.form.get("sku") or "").strip()
        name = (request.form.get("name") or "").strip()
        price = float(request.form.get("price") or 0.0)
        cost_price = float(request.form.get("cost_price") or 0.0)
        income_cat = (request.form.get("income_category") or "product").strip()
        rec_date = (request.form.get("received_date") or ctx["today_us"]).strip()
        desc = (request.form.get("description") or "").strip()
        stock_in = float(request.form.get("stock_in") or 0.0)
        stock_out = float(request.form.get("stock_out") or 0.0)
        net_qty = max(stock_in - stock_out, 0.0)

        raw_sup = (request.form.get("supplier_id") or request.form.get("vendor_id") or "").strip()
        sup_id = int(raw_sup) if raw_sup.isdigit() else None
        sup_obj = Supplier.query.filter_by(id=sup_id, company_id=cid).first() if sup_id else None
        sup_name = sup_obj.supplier_name if sup_obj else None

        if prod_id.isdigit():
            prod = Product.query.filter_by(id=int(prod_id), company_id=cid).first()
            if prod:
                old_qty = max(float(prod.quantity or 0.0), 0.0)
                old_cost = float(prod.cost_price or 0.0)
                added_qty = max(net_qty - old_qty, 0.0)
                if added_qty > 0 and cost_price > 0 and old_qty > 0 and old_cost > 0:
                    weighted_cost = round(((old_qty * old_cost) + (added_qty * cost_price)) / (old_qty + added_qty), 2)
                elif cost_price > 0:
                    weighted_cost = cost_price
                else:
                    weighted_cost = old_cost

                prod.sku = sku or prod.sku
                prod.name = name
                prod.price = price
                prod.cost_price = weighted_cost
                prod.income_category = income_cat
                prod.received_date = rec_date
                prod.description = desc
                prod.quantity = net_qty
                if hasattr(prod, "supplier_id"):
                    prod.supplier_id = sup_id
                db.session.commit()

                p_lookup = prod.local_id if prod.local_id is not None else prod.id
                existing_batches = _us_load_inventory_batches(cid, p_lookup)

                if not existing_batches:
                    _us_save_inventory_transaction(
                        company_id=cid,
                        local_id=p_lookup,
                        received_date=rec_date,
                        stock_in=stock_in,
                        cost_price=cost_price,
                        supplier_id=sup_id,
                        supplier_name=sup_name,
                    )
                else:
                    inv_folder = os.path.join(_us_ensure_product_folder(cid, p_lookup), "inventory_transactions")
                    files = sorted([f for f in os.listdir(inv_folder) if f.startswith("inventory_transactions_") and f.endswith(".json")]) if os.path.isdir(inv_folder) else []
                    if files:
                        latest_path = os.path.join(inv_folder, files[-1])
                        try:
                            with open(latest_path, "r", encoding="utf-8") as f:
                                latest_tx = json.load(f)
                            latest_tx["received_date"] = rec_date
                            latest_tx["cost_price"] = cost_price
                            latest_tx["stock_in"] = int(float(stock_in))
                            latest_tx["supplier_id"] = sup_id
                            latest_tx["supplier_name"] = sup_name or "Opening / General Stock"
                            latest_tx["name"] = name
                            latest_tx["description"] = desc
                            with open(latest_path, "w", encoding="utf-8") as f:
                                json.dump(latest_tx, f, ensure_ascii=False, indent=4)
                        except Exception:
                            pass

                flash("Product updated successfully!", "success")
                return redirect(url_for("us_app.us_products_manage"))

        last_p = Product.query.filter_by(company_id=cid).order_by(Product.local_id.desc()).first()
        next_lid = (int(last_p.local_id) if (last_p and last_p.local_id) else 0) + 1
        new_p = Product(
            company_id=cid,
            local_id=next_lid,
            sku=sku or str(next_lid),
            name=name,
            price=price,
            cost_price=cost_price,
            income_category=income_cat,
            received_date=rec_date,
            description=desc,
            quantity=net_qty,
        )
        if hasattr(new_p, "supplier_id"):
            new_p.supplier_id = sup_id
        db.session.add(new_p)
        db.session.commit()

        _us_save_inventory_transaction(
            company_id=cid,
            local_id=next_lid,
            received_date=rec_date,
            stock_in=stock_in,
            cost_price=cost_price,
            supplier_id=sup_id,
            supplier_name=sup_name,
        )

        flash("Product added successfully!", "success")
        return redirect(url_for("us_app.us_products_manage"))

    search = (request.args.get("q") or "").strip()
    query = Product.query.filter_by(company_id=cid)
    if search:
        query = query.filter(
            (Product.name.ilike(f"%{search}%"))
            | (Product.sku.ilike(f"%{search}%"))
            | (Product.description.ilike(f"%{search}%"))
        )

    products = query.order_by(Product.id.desc()).all()
    categories = Category.query.filter_by(company_id=cid).all()
    suppliers = Supplier.query.filter_by(company_id=cid).order_by(Supplier.supplier_name).all()
    sup_map = {s.id: s.supplier_name for s in suppliers}

    products_json = []
    item_i18n_list = {}
    for p in products:
        d = p.to_dict() if hasattr(p, "to_dict") else {}
        p_lookup = p.local_id if p.local_id is not None else p.id
        raw_batches = _us_load_inventory_batches(cid, p_lookup)

        p_sup_id = getattr(p, "supplier_id", None)
        s_name = sup_map.get(p_sup_id) or (p.supplier.supplier_name if getattr(p, "supplier", None) else "")

        clean_batches = []
        for b in raw_batches:
            b_copy = b.copy()
            b_sid = b_copy.get("supplier_id")
            if b_sid and str(b_sid).isdigit():
                p_sup_id = int(b_sid)
                if not b_copy.get("supplier_name") and p_sup_id in sup_map:
                    b_copy["supplier_name"] = sup_map[p_sup_id]

            raw_b_name = str(b_copy.get("supplier_name") or "").strip()
            if raw_b_name and raw_b_name not in ("מלאי פתיחה / כללי", "Opening / General Stock"):
                s_name = raw_b_name
                b_copy["supplier_name"] = raw_b_name
            else:
                b_copy["supplier_name"] = s_name or "Opening / General Stock"
            clean_batches.append(b_copy)

        if not clean_batches:
            clean_batches = [{
                "received_date": p.received_date or "",
                "cost_price": float(p.cost_price or 0.0),
                "stock_in": float(p.quantity or 0.0),
                "supplier_id": p_sup_id or "",
                "supplier_name": s_name or "Opening / General Stock",
            }]

        total_stock_in = sum(float(b.get("stock_in", 0)) for b in raw_batches) if raw_batches else float(p.quantity or 0.0)
        actual_qty = float(p.quantity or 0.0)
        total_sold = max(0.0, total_stock_in - actual_qty)
        final_s_name = s_name or "Opening / General Stock"

        d["id"] = p.id
        d["local_id"] = p.local_id
        d["sku"] = p.sku or str(p_lookup)
        d["name"] = p.name or ""
        d["description"] = p.description or ""
        d["price"] = float(p.price or 0.0)
        d["cost_price"] = float(p.cost_price or 0.0)
        d["quantity"] = actual_qty
        d["stock_in"] = total_stock_in
        d["stock_out"] = total_sold
        d["received_date"] = p.received_date or ""
        d["batches"] = clean_batches
        d["supplier_id"] = p_sup_id or ""
        d["supplier_name"] = final_s_name
        products_json.append(d)

        item_i18n_list[p.id] = {
            "sku": p.sku or str(p_lookup),
            "name": p.name or "",
            "price": float(p.price or 0.0),
            "cost_price": float(p.cost_price or 0.0),
            "stock_in": total_stock_in,
            "quantity": actual_qty,
            "supplier_id": p_sup_id or "",
            "supplier_name": final_s_name,
            "description": p.description or "",
        }

    return render_template(
        "template_US/products_manage.html",
        company=ctx,
        products=products,
        products_json=products_json,
        item_i18n_list=item_i18n_list,
        categories=categories,
        suppliers=suppliers,
        search=search,
        today=datetime.today().strftime("%Y-%m-%d"),
    )



def _us_delete_product_folder(product_id, company_id, local_id=None):
    effective_local_id = local_id if local_id is not None else product_id
    base_dir = current_app.config.get("ITEMS_DIR", "static/items")
    folder_path = os.path.join(base_dir, f"{str(company_id).strip()}_{str(effective_local_id).strip()}")

    if folder_path and os.path.exists(folder_path):
        try:
            for root, dirs, files in os.walk(folder_path, topdown=False):
                for name in files:
                    file_path = os.path.join(root, name)
                    try:
                        os.chmod(file_path, 0o777)
                        os.remove(file_path)
                    except Exception:
                        pass
                for name in dirs:
                    dir_path = os.path.join(root, name)
                    try:
                        os.chmod(dir_path, 0o777)
                        os.rmdir(dir_path)
                    except Exception:
                        pass
            os.chmod(folder_path, 0o777)
            shutil.rmtree(folder_path, ignore_errors=True)
            if os.path.exists(folder_path):
                shutil.rmtree(folder_path)
        except Exception as e:
            print(f"❌ Could not remove US product folder: {e}")


@us_bp.route("/api/products_list", methods=["GET"])
@login_required
def us_api_products_list():
    ctx = _get_us_company_context()
    company_id = int(ctx["id"])

    products = Product.query.filter_by(company_id=company_id).order_by(Product.id.asc()).all()
    suppliers = Supplier.query.filter_by(company_id=company_id).all()
    sup_map = {s.id: s.supplier_name for s in suppliers}
    result = []

    for p in products:
        p_local_lookup = p.local_id if p.local_id is not None else p.id
        raw_batches = _us_load_inventory_batches(company_id, p_local_lookup) or []

        s_id = getattr(p, "supplier_id", None)
        s_name = sup_map.get(s_id) or (p.supplier.supplier_name if getattr(p, "supplier", None) else "")

        clean_batches = []
        for b in raw_batches:
            b_copy = b.copy()
            if b_copy.get("supplier_id") and str(b_copy["supplier_id"]).isdigit():
                s_id = int(b_copy["supplier_id"])
                if not b_copy.get("supplier_name") and s_id in sup_map:
                    b_copy["supplier_name"] = sup_map[s_id]

            raw_b_name = str(b_copy.get("supplier_name") or "").strip()
            if raw_b_name and raw_b_name not in ("מלאי פתיחה / כללי", "Opening / General Stock"):
                s_name = raw_b_name
                b_copy["supplier_name"] = raw_b_name
            else:
                b_copy["supplier_name"] = s_name or "Opening / General Stock"
            clean_batches.append(b_copy)

        if not clean_batches:
            clean_batches = [{
                "received_date": p.received_date or "",
                "cost_price": float(p.cost_price or 0.0),
                "stock_in": float(p.quantity or 0.0),
                "supplier_id": s_id or "",
                "supplier_name": s_name or "Opening / General Stock",
            }]

        final_s_name = s_name or "Opening / General Stock"
        stock_in = sum(float(b.get("stock_in", 0)) for b in raw_batches) if raw_batches else float(p.quantity or 0.0)
        actual_qty = float(p.quantity or 0.0)
        total_sold = max(0.0, stock_in - actual_qty)

        result.append({
            "id": p.id,
            "local_id": p.local_id,
            "sku": str(p.sku or p_local_lookup),
            "name": p.name or "",
            "description": p.description or "",
            "price": float(p.price or 0.0),
            "cost_price": float(p.cost_price or 0.0),
            "quantity": actual_qty,
            "stock_in": stock_in,
            "stock_out": total_sold,
            "supplier_id": s_id or "",
            "supplier_name": final_s_name,
            "income_category": p.income_category or "product",
            "received_date": p.received_date or "",
            "batches": clean_batches,
        })

    return jsonify(result)


@us_bp.route("/api/product/add_from_n8n", methods=["POST"])
def us_api_add_product_from_n8n():
    try:
        m = _get_main_module()
        expected_key = getattr(m, "N8N_API_KEY", None) or os.environ.get("N8N_API_KEY", "")
        auth_header = request.headers.get("X-API-Key") or ""
        if not expected_key or not secrets.compare_digest(auth_header, expected_key):
            return jsonify({"error": "Unauthorized API Access"}), 401

        data = request.get_json(silent=True) or {}
        company_id_raw = data.get("company_id")
        name = (data.get("name") or "").strip()
        sku = str(data.get("sku") or "").strip()
        received_date_raw = (data.get("received_date") or datetime.today().strftime("%m/%d/%Y")).strip()

        if not company_id_raw or not name:
            return jsonify({"error": "Missing required fields"}), 400

        safe_company_id = int(company_id_raw)

        try:
            db.session.execute(db.text("SELECT pg_advisory_xact_lock(:k)"), {"k": 710000 + safe_company_id})
        except Exception as lock_err:
            db.session.rollback()
            print(f"⚠ US n8n product - advisory lock skipped: {lock_err}")

        existing = None
        if sku:
            existing = Product.query.filter_by(company_id=safe_company_id, sku=sku).first()
        if not existing:
            existing = Product.query.filter(
                Product.company_id == safe_company_id,
                db.func.lower(Product.name) == name.lower()
            ).first()

        if existing:
            result = {
                "status": "exists",
                "product_id": existing.id,
                "local_id": existing.local_id
            }
            db.session.rollback()
            return jsonify(result), 200

        formatted_date = received_date_raw
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
            try:
                formatted_date = datetime.strptime(received_date_raw, fmt).strftime("%m/%d/%Y")
                break
            except Exception:
                pass

        max_local = db.session.query(db.func.max(db.cast(Product.local_id, db.Integer))) \
            .filter(Product.company_id == safe_company_id).scalar()
        next_local_id = (max_local or 0) + 1

        try:
            _us_delete_product_folder(product_id=0, company_id=safe_company_id, local_id=next_local_id)
        except Exception:
            pass

        sup_id = None
        sup_name = (data.get("supplier_name") or "").strip()
        if data.get("supplier_id") and str(data.get("supplier_id")).isdigit():
            sup_id = int(data.get("supplier_id"))
        elif sup_name:
            sup_obj = Supplier.query.filter(
                Supplier.company_id == safe_company_id,
                db.func.lower(Supplier.supplier_name) == sup_name.lower()
            ).first()
            if sup_obj:
                sup_id = sup_obj.id

        new_product = Product(
            company_id=safe_company_id,
            local_id=next_local_id,
            sku=sku or str(next_local_id),
            name=name,
            description=(data.get("description") or "").strip(),
            price=float(data.get("price") or 0.0),
            cost_price=float(data.get("cost_price") or 0.0),
            quantity=0,
            income_category="product",
            received_date=formatted_date
        )
        if sup_id and hasattr(new_product, "supplier_id"):
            new_product.supplier_id = sup_id

        db.session.add(new_product)
        db.session.commit()

        return jsonify({
            "status": "success",
            "product_id": new_product.id,
            "local_id": new_product.local_id
        }), 201

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


@us_bp.route("/api/inventory/add_from_n8n", methods=["POST"])
def us_api_add_inventory_from_n8n():
    try:
        m = _get_main_module()
        expected_key = getattr(m, "N8N_API_KEY", None) or os.environ.get("N8N_API_KEY", "")
        auth_header = request.headers.get("X-API-Key") or ""
        if not expected_key or not secrets.compare_digest(auth_header, expected_key):
            return jsonify({"error": "Unauthorized API Access"}), 401

        data = request.get_json(silent=True) or {}
        company_id_raw = data.get("company_id")
        product_local_id_raw = data.get("product_local_id")
        stock_in = int(float(data.get("stock_in") or 0))
        cost_price = float(data.get("cost_price") or 0.0)
        received_date_raw = (data.get("received_date") or datetime.today().strftime("%m/%d/%Y")).strip()
        invoice_ref = str(data.get("invoice_number") or "").strip()

        if not company_id_raw or not product_local_id_raw or stock_in <= 0:
            return jsonify({"error": "Missing required fields"}), 400

        safe_company_id = int(company_id_raw)
        safe_local_id = int(product_local_id_raw)

        prod = Product.query.filter_by(company_id=safe_company_id, local_id=safe_local_id).first()
        if not prod:
            return jsonify({"error": "Product not found for this company"}), 404

        sp_supplier = None
        try:
            if data.get("supplier_id") and str(data.get("supplier_id")).isdigit():
                sp_supplier = Supplier.query.filter_by(
                    id=int(data.get("supplier_id")), company_id=safe_company_id
                ).first()
            elif data.get("supplier_name"):
                sp_supplier = Supplier.query.filter(
                    Supplier.company_id == safe_company_id,
                    db.func.lower(Supplier.supplier_name) == str(data.get("supplier_name")).strip().lower()
                ).first()
        except (TypeError, ValueError):
            sp_supplier = None

        safe_supplier_id = sp_supplier.id if sp_supplier else None

        def _norm_us_date(d):
            d = str(d or "").strip()
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
                try:
                    return datetime.strptime(d, fmt).strftime("%m/%d/%Y")
                except ValueError:
                    pass
            return d

        formatted_date = _norm_us_date(received_date_raw)

        for b in (_us_load_inventory_batches(safe_company_id, safe_local_id) or []):
            same_supplier = str(b.get("supplier_id") or "") == str(safe_supplier_id or "")
            same_date = _norm_us_date(b.get("received_date")) == formatted_date
            same_qty = int(float(b.get("stock_in", 0))) == stock_in
            same_cost = abs(float(b.get("cost_price", 0) or 0) - cost_price) < 0.005
            if same_supplier and same_date and same_qty and same_cost:
                return jsonify({
                    "status": "duplicate",
                    "message": "This supplier invoice line was already added"
                }), 200

        _us_save_inventory_transaction(
            company_id=safe_company_id,
            local_id=safe_local_id,
            received_date=formatted_date,
            stock_in=stock_in,
            cost_price=cost_price,
            supplier_id=safe_supplier_id,
            supplier_name=(sp_supplier.supplier_name if sp_supplier else data.get("supplier_name", ""))
        )

        # Calculate sold units from active US invoices so stock count stays accurate
        total_sold = 0.0
        for inv in USInvoice.query.filter_by(company_id=safe_company_id).all():
            if (inv.status or "").lower() == "canceled":
                continue
            try:
                for row in json.loads(inv.items_json or "[]"):
                    if str(row.get("product_id") or "").strip() == str(safe_local_id):
                        total_sold += float(row.get("quantity") or row.get("qty") or 0.0)
            except Exception:
                pass

        old_qty = max(float(prod.quantity or 0.0), 0.0)
        old_cost = float(prod.cost_price or 0.0)
        if stock_in > 0 and cost_price > 0 and old_qty > 0 and old_cost > 0:
            weighted_cost = round(((old_qty * old_cost) + (stock_in * cost_price)) / (old_qty + stock_in), 2)
        elif cost_price > 0:
            weighted_cost = cost_price
        else:
            weighted_cost = old_cost

        batches = _us_load_inventory_batches(safe_company_id, safe_local_id) or []
        real_stock_in = sum(float(b.get("stock_in", 0)) for b in batches)
        prod.quantity = max(real_stock_in - total_sold, 0.0)
        prod.received_date = formatted_date
        prod.cost_price = weighted_cost
        if safe_supplier_id and hasattr(prod, "supplier_id"):
            prod.supplier_id = safe_supplier_id
        db.session.commit()

        if sp_supplier:
            try:
                purchase_kwargs = dict(
                    supplier_id=sp_supplier.id,
                    product_id=prod.id,
                    quantity=stock_in,
                    cost_price=cost_price,
                    total=round(stock_in * cost_price, 2),
                    date=formatted_date,
                    reference=invoice_ref or "Supplier Invoice",
                    notes="Ingested automatically from email via n8n"
                )
                if hasattr(SupplierPurchase, "company_id"):
                    purchase_kwargs["company_id"] = safe_company_id
                db.session.add(SupplierPurchase(**purchase_kwargs))
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                print(f"⚠ US n8n inventory - supplier purchase row skipped: {e}")

        return jsonify({
            "status": "success",
            "message": "US Inventory updated successfully"
        }), 201

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500



@us_bp.route("/products/delete", methods=["POST"])
@us_bp.route("/delete_selected_products", methods=["POST"])
@login_required
def delete_us_selected_products():
    selected_payloads = request.form.getlist("delete_products")
    if not selected_payloads:
        flash("No products selected for deletion.", "warning")
        return redirect(url_for("us_app.us_products_manage"))

    ctx = _get_us_company_context()
    company_id = int(ctx["id"])

    try:
        product_ids_to_full_delete = []
        possible_formats = ("%d-%m-%Y", "%m-%d-%Y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d")

        for payload in selected_payloads:
            if "_" in str(payload):
                parts = str(payload).split("_")
                p_identifier = int(parts[0])
                raw_payload_date = parts[1]
                batch_qty = int(float(parts[2]))

                product = Product.query.filter(
                    (Product.id == p_identifier) | (Product.local_id == p_identifier),
                    Product.company_id == company_id
                ).first()

                if not product:
                    continue

                effective_local_id = product.local_id if product.local_id is not None else product.id
                folder = _us_ensure_product_folder(company_id, effective_local_id)
                inv_folder = os.path.join(folder, "inventory_transactions")

                batch_date_clean = raw_payload_date.replace("-", "/")
                for fmt in possible_formats:
                    try:
                        batch_date_clean = datetime.strptime(raw_payload_date, fmt).strftime("%m/%d/%Y")
                        break
                    except ValueError:
                        continue

                current_batches = _us_load_inventory_batches(company_id, effective_local_id)
                updated_batches = []
                batch_removed = False
                target_supplier_id = None

                for b in current_batches:
                    b_date_raw = str(b.get("received_date", "")).strip()
                    b_date_clean = b_date_raw.replace("-", "/")
                    for fmt in possible_formats:
                        try:
                            b_date_clean = datetime.strptime(b_date_raw, fmt).strftime("%m/%d/%Y")
                            break
                        except ValueError:
                            continue

                    if not batch_removed and (b_date_clean == batch_date_clean or b_date_raw == raw_payload_date) and int(float(b.get("stock_in", 0))) == batch_qty:
                        batch_removed = True
                        target_supplier_id = b.get("supplier_id")
                        continue
                    updated_batches.append(b)

                if batch_removed:
                    if target_supplier_id:
                        try:
                            db.session.query(SupplierPurchase).filter(
                                SupplierPurchase.supplier_id == int(target_supplier_id),
                                SupplierPurchase.product_id == product.id,
                                SupplierPurchase.quantity == batch_qty
                            ).delete(synchronize_session=False)
                        except Exception:
                            pass

                    if os.path.isdir(inv_folder):
                        for fname in os.listdir(inv_folder):
                            if fname.startswith("inventory_transactions_") and fname.endswith(".json"):
                                fpath = os.path.join(inv_folder, fname)
                                try:
                                    with open(fpath, "r", encoding="utf-8") as f:
                                        tx = json.load(f)
                                    tx_date_raw = str(tx.get("received_date", "")).strip()
                                    tx_local_id = tx.get("product_local_id")
                                    tx_date_clean = tx_date_raw.replace("-", "/")
                                    for fmt in possible_formats:
                                        try:
                                            tx_date_clean = datetime.strptime(tx_date_raw, fmt).strftime("%m/%d/%Y")
                                            break
                                        except ValueError:
                                            continue
                                    if isinstance(tx, dict) and str(tx_local_id) == str(effective_local_id) and (tx_date_clean == batch_date_clean or tx_date_raw == raw_payload_date) and int(float(tx.get("stock_in", 0))) == batch_qty:
                                        os.remove(fpath)
                                        break
                                except Exception:
                                    pass

                    if updated_batches:
                        new_stock_in = sum(int(float(b.get("stock_in", 0))) for b in updated_batches)
                        product.quantity = new_stock_in
                        next_latest_batch = updated_batches[-1]
                        product.cost_price = float(next_latest_batch.get("cost_price", product.cost_price or 0.0))
                        product.received_date = next_latest_batch.get("received_date", product.received_date)
                        if hasattr(product, "supplier_id") and next_latest_batch.get("supplier_id"):
                            product.supplier_id = int(next_latest_batch["supplier_id"])
                        db.session.flush()
                        continue
                    else:
                        product_ids_to_full_delete.append(product.id)
            else:
                product_ids_to_full_delete.append(int(payload))

        if product_ids_to_full_delete:
            product_ids_to_full_delete = list(set(product_ids_to_full_delete))
            products_to_delete = Product.query.filter(
                Product.id.in_(product_ids_to_full_delete),
                Product.company_id == company_id
            ).all()

            for p in products_to_delete:
                _us_delete_product_folder(product_id=p.id, company_id=company_id, local_id=p.local_id)

            Product.query.filter(
                Product.id.in_(product_ids_to_full_delete),
                Product.company_id == company_id
            ).delete(synchronize_session=False)

        db.session.commit()
        flash(f"Successfully deleted {len(selected_payloads)} selected item(s).", "success")
        return redirect(url_for("us_app.us_products_manage"))

    except Exception as e:
        db.session.rollback()
        flash(f"Error deleting selected products: {e}", "danger")
        return redirect(url_for("us_app.us_products_manage"))




# -----------------------------
#  US Categories
# -----------------------------

@us_bp.route("/categories", methods=["GET", "POST"])
@login_required
def us_categories():
    ctx = _get_us_company_context()
    safe_company_id = int(ctx["id"])

    if request.method == "POST":
        new_name = (request.form.get("new_category") or request.form.get("name") or "").strip()
        if new_name:
            exists = Category.query.filter_by(company_id=safe_company_id, name=new_name).first()
            if not exists:
                max_local = db.session.query(db.func.max(Category.local_id))\
                    .filter(Category.company_id == safe_company_id).scalar()
                next_local_id = (max_local or 0) + 1

                db.session.add(Category(
                    company_id=safe_company_id,
                    local_id=next_local_id,
                    name=new_name
                ))
                db.session.commit()
                flash("Category added successfully!", "success")
            else:
                flash("Category already exists.", "warning")
        return redirect(url_for("us_app.us_categories"))

    db_categories = Category.query.filter_by(company_id=safe_company_id).all()
    all_categories = [
        {
            "id": str(cat.id),
            "local_id": getattr(cat, "local_id", cat.id),
            "name": (cat.name or "Unknown").strip()
        }
        for cat in db_categories
    ]
    all_categories.sort(key=lambda x: x["name"].lower())

    company_obj = db.session.get(Company, safe_company_id)
    return render_template(
        "template_US/categories.html",
        company=ctx,
        company_db=company_obj,
        categories=all_categories,
        language="en"
    )


@us_bp.route("/category/add", methods=["POST"])
@login_required
def add_us_category():
    ctx = _get_us_company_context()
    safe_company_id = int(ctx["id"])
    category_name = (request.form.get("new_category") or request.form.get("name") or "").strip()

    if not category_name:
        return redirect(url_for("us_app.us_categories"))

    try:
        exists = Category.query.filter_by(company_id=safe_company_id, name=category_name).first()
        if exists:
            flash("Category already exists.", "warning")
            return redirect(url_for("us_app.us_categories"))

        max_local = db.session.query(db.func.max(Category.local_id))\
            .filter(Category.company_id == safe_company_id).scalar()
        next_local_id = (max_local or 0) + 1

        new_cat = Category(
            name=category_name,
            company_id=safe_company_id,
            local_id=next_local_id
        )
        db.session.add(new_cat)
        db.session.commit()
        flash("Category added successfully!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error adding category: {e}", "danger")

    return redirect(url_for("us_app.us_categories"))


@us_bp.route("/category/delete/<int:cat_id>", methods=["POST"])
@us_bp.route("/categories/<int:cat_id>/delete", methods=["POST"])
@login_required
def delete_us_category(cat_id):
    ctx = _get_us_company_context()
    safe_company_id = int(ctx["id"])
    safe_cat_id = int(cat_id)

    try:
        cat = Category.query.filter_by(id=safe_cat_id, company_id=safe_company_id).first()
        if cat:
            # Detach existing transactions from this category before deletion to prevent report errors
            db.session.query(Transaction).filter(
                Transaction.category_id == cat.id,
                Transaction.company_id == safe_company_id
            ).update({Transaction.category_id: None}, synchronize_session=False)

            db.session.delete(cat)
            db.session.commit()
            flash("Category deleted successfully.", "success")
        else:
            flash("Requested category was not found.", "warning")
    except Exception as e:
        db.session.rollback()
        flash(f"Error deleting category: {e}", "danger")

    return redirect(url_for("us_app.us_categories"))


@us_bp.route("/api/categories_list", methods=["GET"])
@login_required
def us_api_categories_list():
    try:
        ctx = _get_us_company_context()
        safe_company_id = int(ctx["id"])

        db_categories = Category.query.filter_by(company_id=safe_company_id).order_by(Category.name.asc()).all()
        result = [
            {
                "id": cat.id,
                "local_id": getattr(cat, "local_id", cat.id),
                "name": (cat.name or "Unknown").strip()
            }
            for cat in db_categories
        ]
        return jsonify(result)
    except Exception as e:
        print(f"❌ US API Categories List Fault Triggered: {e}")
        return jsonify([])


# -----------------------------------------------------------
#  N8N (US): find or create category by name (no translation)
# -----------------------------------------------------------
@us_bp.route("/api/category/get_or_create_from_n8n", methods=["POST"])
def us_api_get_or_create_category_from_n8n():
    try:
        m = _get_main_module()
        expected_key = getattr(m, "N8N_API_KEY", None) or os.environ.get("N8N_API_KEY", "")
        auth_header = request.headers.get("X-API-Key") or ""
        if not expected_key or not secrets.compare_digest(auth_header, expected_key):
            return jsonify({"error": "Unauthorized API Access"}), 401

        data = request.get_json(silent=True) or {}
        try:
            company_id = int(data.get("company_id") or getattr(m, "OWNER_COMPANY_ID", 1))
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid company_id"}), 400

        name = str(data.get("category") or "").strip() or "Other"

        # Exact match first, then case-insensitive
        cat = Category.query.filter_by(company_id=company_id, name=name).first()
        if not cat:
            cat = Category.query.filter(
                Category.company_id == company_id,
                db.func.lower(Category.name) == name.lower()
            ).first()

        if cat:
            return jsonify({
                "status": "exists",
                "category_id": cat.id,
                "local_id": cat.local_id
            }), 200

        max_local = db.session.query(db.func.max(Category.local_id))\
            .filter(Category.company_id == company_id).scalar()
        next_local_id = (max_local or 0) + 1

        new_cat = Category(company_id=company_id, local_id=next_local_id, name=name)
        db.session.add(new_cat)
        db.session.commit()

        cat_id, local_id = new_cat.id, new_cat.local_id
        db.session.close()

        return jsonify({
            "status": "success",
            "category_id": cat_id,
            "local_id": local_id
        }), 201

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


# -----------------------------------------------------------
#  N8N (US): list category names of a company
# -----------------------------------------------------------
@us_bp.route("/api/category/list_from_n8n", methods=["POST"])
def us_api_list_categories_from_n8n():
    m = _get_main_module()
    expected_key = getattr(m, "N8N_API_KEY", None) or os.environ.get("N8N_API_KEY", "")
    auth_header = request.headers.get("X-API-Key") or ""
    if not expected_key or not secrets.compare_digest(auth_header, expected_key):
        return jsonify({"error": "Unauthorized API Access"}), 401

    data = request.get_json(silent=True) or {}
    try:
        company_id = int(data.get("company_id") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid company_id"}), 400

    cats = Category.query.filter_by(company_id=company_id).order_by(Category.name).all()
    names = [c.name for c in cats if c.name]
    db.session.close()
    return jsonify({"categories": names}), 200





@us_bp.route("/timesheet", methods=["GET", "POST"])
@login_required
def us_timesheet():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    emp_id = (request.args.get("employee_id") or session.get("selected_employee_id") or "").strip()
    emp_obj = None
    if emp_id.isdigit():
        emp_obj = (
            Employee.query.filter_by(local_id=int(emp_id), company_id=cid).first()
            or Employee.query.filter_by(id=int(emp_id), company_id=cid).first()
        )
    if not emp_obj:
        emp_obj = Employee.query.filter_by(company_id=cid).first()

    selected_id = str(emp_obj.local_id or emp_obj.id) if emp_obj else ""
    emp_name = emp_obj.employee_name if emp_obj else (getattr(current_user, "username", "") or "Owner")
    id_num = emp_obj.id_number if emp_obj else ""

    rows = HoursData.query.filter_by(company_id=cid).order_by(HoursData.id.desc()).limit(50).all()
    timesheet_data = []
    for r in rows:
        raw_d = str(r.date or "")
        if "-" in raw_d and len(raw_d.split("-")) == 3:
            y, m, d = raw_d.split("-")
            raw_d = f"{m}/{d}/{y}"
        timesheet_data.append({
            "date": raw_d,
            "startTime": getattr(r, "start_time", "") or "--:--",
            "endTime": getattr(r, "end_time", "") or "--:--",
            "task": getattr(r, "task", "") or "",
            "totalHours": float(getattr(r, "total_hours", None) or getattr(r, "hours", None) or 0.0),
        })

    return render_template(
        "template_US/timesheet.html",
        company=ctx,
        selected_employee_id=selected_id,
        employee_name=emp_name,
        id_number=id_num,
        timesheet_data=timesheet_data,
        today=datetime.today().strftime("%Y-%m-%d"),
    )


@us_bp.route("/api/record_time", methods=["POST"])
@login_required
def api_us_record_time():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    data = request.get_json(silent=True) or {}

    action = str(data.get("type") or "").strip().upper()
    emp_id_raw = str(data.get("employee_id") or session.get("selected_employee_id") or "").strip()
    start_val = str(data.get("start_time") or "").strip()
    end_val = str(data.get("end_time") or "").strip()
    task_val = str(data.get("task") or "").strip()

    if not emp_id_raw.isdigit():
        emp_first = Employee.query.filter_by(company_id=cid).first()
        emp_id = int(emp_first.local_id or emp_first.id) if emp_first else 0
    else:
        emp_id = int(emp_id_raw)

    if action == "SAVE" and emp_id > 0:
        today_iso = datetime.today().strftime("%Y-%m-%d")
        total_h = 0.0
        if ":" in start_val and ":" in end_val and "--" not in start_val and "--" not in end_val:
            try:
                sh, sm = map(int, start_val[:5].split(":"))
                eh, em = map(int, end_val[:5].split(":"))
                diff_mins = (eh * 60 + em) - (sh * 60 + sm)
                if diff_mins < 0:
                    diff_mins += 24 * 60
                total_h = round(diff_mins / 60.0, 2)
            except Exception:
                db.session.rollback()

        rec = HoursData.query.filter_by(company_id=cid, employee_id=emp_id, date=today_iso).first()
        if not rec:
            rec = HoursData(company_id=cid, employee_id=emp_id, date=today_iso)
            db.session.add(rec)

        if hasattr(rec, "start_time"):
            rec.start_time = start_val[:5]
        if hasattr(rec, "end_time"):
            rec.end_time = end_val[:5]
        if hasattr(rec, "task"):
            rec.task = task_val
        if hasattr(rec, "total_hours"):
            rec.total_hours = total_h
        elif hasattr(rec, "hours"):
            rec.hours = total_h

        db.session.commit()
        return jsonify({"ok": True, "total_hours": total_h})

    return jsonify({"ok": True, "action": action})


@us_bp.route("/clock-in-out", methods=["GET", "POST"])
@login_required
def us_clock_in_out():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    now = datetime.today()

    employees = Employee.query.filter_by(company_id=cid).order_by(Employee.employee_name).all()
    selected_emp_id = (request.args.get("employee_id") or session.get("selected_employee_id") or "").strip()
    emp_month = (request.args.get("month") or f"{now.month:02d}").strip().zfill(2)
    emp_year = (request.args.get("year") or str(now.year)).strip()

    form_data = {"employee_name": "", "id_number": ""}
    if selected_emp_id.isdigit():
        emp_obj = (
            Employee.query.filter_by(local_id=int(selected_emp_id), company_id=cid).first()
            or Employee.query.filter_by(id=int(selected_emp_id), company_id=cid).first()
        )
        if emp_obj:
            session["selected_employee_id"] = str(emp_obj.local_id or emp_obj.id)
            form_data["employee_name"] = emp_obj.employee_name or ""
            form_data["id_number"] = emp_obj.id_number or ""

    years = list(range(2040, now.year - 11, -1))

    return render_template(
        "template_US/clock_in_out.html",
        company=ctx,
        employees=employees,
        selected_employee_id=selected_emp_id,
        employeeMonth=emp_month,
        employeeYear=emp_year,
        years=years,
        form_data=form_data,
        today=now.strftime("%Y-%m-%d"),
    )



@us_bp.route("/get_clock_hours", methods=["GET"])
@login_required
def us_get_clock_hours():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    emp_id = (request.args.get("employee_id") or "").strip()
    month = (request.args.get("month") or "").strip().zfill(2)
    year = (request.args.get("year") or "").strip()

    if not emp_id.isdigit():
        return jsonify({})

    # Query clock punches if TimeClock / ClockEntry model exists in your app
    records = {}
    try:
        from models import ClockEntry
        entries = ClockEntry.query.filter_by(company_id=cid, employee_id=int(emp_id)).all()
        for entry in entries:
            d_str = str(getattr(entry, "date", "") or "")
            if year and year not in d_str:
                continue
            records[d_str] = {
                "start_time": getattr(entry, "clock_in", "") or getattr(entry, "start_time", "") or "",
                "end_time": getattr(entry, "clock_out", "") or getattr(entry, "end_time", "") or "",
            }
    except Exception:
        db.session.rollback()

    return jsonify(records)



@us_bp.route("/clear_clock_display", methods=["POST"])
@login_required
def us_clear_clock_display():
    session.pop("selected_employee_id", None)
    return redirect(url_for("us_app.us_clock_in_out"))


@us_bp.route("/api/report_data/<year>/<month>")
@login_required
def api_us_report_data(year, month):
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    emp_id = (request.args.get("employee_id") or "").strip()
    if not emp_id.isdigit():
        return jsonify([])

    prefix = f"{year}-{str(month).zfill(2)}-"
    rows = HoursData.query.filter(
        HoursData.company_id == cid,
        HoursData.employee_id == int(emp_id),
        HoursData.date.like(f"{prefix}%"),
    ).all()

    result = []
    for r in rows:
        result.append({
            "date": r.date,
            "start_time": getattr(r, "start_time", "") or "00:00",
            "end_time": getattr(r, "end_time", "") or "00:00",
            "task": getattr(r, "task", "") or "",
            "totalHours": str(getattr(r, "total_hours", None) or getattr(r, "hours", None) or "0.0"),
        })
    return jsonify(result)


@us_bp.route("/save_clock_hours", methods=["POST"])
@login_required
def us_save_clock_hours():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    data = request.get_json(silent=True) or {}

    emp_id_raw = str(data.get("employee_id") or "").strip()
    if not emp_id_raw.isdigit():
        return jsonify({"success": False, "message": "Invalid employee selected."}), 400

    emp_id = int(emp_id_raw)
    entries = (data.get("hours_table") or {}).get("work_day_entries") or []

    saved_count = 0
    for row in entries:
        date_str = str(row.get("date") or "").strip()
        start_val = str(row.get("start") or "00:00").strip()[:5]
        end_val = str(row.get("end") or "00:00").strip()[:5]
        task_val = str(row.get("task") or "").strip()

        # Auto-calculate total hours if start & end times were entered
        total_h = float(row.get("totalHours") or 0.0)
        if start_val != "00:00" and end_val != "00:00":
            try:
                sh, sm = map(int, start_val.split(":"))
                eh, em = map(int, end_val.split(":"))
                diff_mins = (eh * 60 + em) - (sh * 60 + sm)
                if diff_mins < 0:
                    diff_mins += 24 * 60
                total_h = round(diff_mins / 60.0, 2)
            except Exception:
                db.session.rollback()

        existing = HoursData.query.filter_by(
            company_id=cid,
            employee_id=emp_id,
            date=date_str,
        ).first()

        if existing:
            if hasattr(existing, "start_time"):
                existing.start_time = start_val
            if hasattr(existing, "end_time"):
                existing.end_time = end_val
            if hasattr(existing, "task"):
                existing.task = task_val
            if hasattr(existing, "total_hours"):
                existing.total_hours = total_h
            elif hasattr(existing, "hours"):
                existing.hours = total_h
        elif total_h > 0 or task_val or start_val != "00:00" or end_val != "00:00":
            new_h = HoursData(
                company_id=cid,
                employee_id=emp_id,
                date=date_str,
            )
            if hasattr(new_h, "start_time"):
                new_h.start_time = start_val
            if hasattr(new_h, "end_time"):
                new_h.end_time = end_val
            if hasattr(new_h, "task"):
                new_h.task = task_val
            if hasattr(new_h, "total_hours"):
                new_h.total_hours = total_h
            elif hasattr(new_h, "hours"):
                new_h.hours = total_h
            db.session.add(new_h)

        saved_count += 1

    db.session.commit()
    return jsonify({"success": True, "message": f"Saved {saved_count} US workdays successfully!"})




@us_bp.route("/update_month_year", methods=["POST"])
@login_required
def us_update_month_year():
    data = request.get_json(silent=True) or {}
    emp_month = str(data.get("employeeMonth") or "").strip().zfill(2)
    emp_year = str(data.get("employeeYear") or "").strip()
    if emp_month.isdigit():
        session["us_selected_month"] = emp_month
    if emp_year.isdigit():
        session["us_selected_year"] = emp_year
    return jsonify({"status": "ok", "employeeMonth": emp_month, "employeeYear": emp_year})



@us_bp.route("/hourscard", methods=["GET", "POST"])
@login_required
def us_hourscard():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    now = datetime.today()

    employees = Employee.query.filter_by(company_id=cid).order_by(Employee.employee_name).all()
    selected_emp_id = (request.args.get("employee_id") or session.get("selected_employee_id") or "").strip()
    emp_month = (request.args.get("month") or f"{now.month:02d}").strip().zfill(2)
    emp_year = (request.args.get("year") or str(now.year)).strip()

    form_data = {
        "employee_id": "",
        "title_prefix": "Mr.",
        "employee_name": "",
        "id_number": "",
        "marital_status": "Single",
        "address": "",
        "city": "",
        "state": "NY",
        "postal_code": "",
        "phone": "",
        "mobile_phone": "",
        "email": "",
        "contract_status": "contract_personal",
        "hire_date": "",
        "department": "",
        "pay_type": "Hourly",
        "hourly_rate": 0.0,
        "overtime_rule": "flsa_40",
        "pto_accrual_rate": 8.0,
        "filing_status": "single",
        "dependents_credit": 0.0,
        "extra_withholding": 0.0,
        "retirement_401k_pct": 0.0,
        "health_insurance_deduction": 0.0,
        "state_tax_rate_override": 0.0,
    }

    if selected_emp_id.isdigit():
        emp_obj = (
            Employee.query.filter_by(local_id=int(selected_emp_id), company_id=cid).first()
            or Employee.query.filter_by(id=int(selected_emp_id), company_id=cid).first()
        )
        if emp_obj:
            lid = int(emp_obj.local_id or emp_obj.id)
            session["selected_employee_id"] = str(lid)
            us_emp = USEmployee.query.filter_by(company_id=cid, local_id=lid).first()
            phone_val = emp_obj.mobile_phone or getattr(emp_obj, "phone", "") or getattr(us_emp, "phone", "") or ""

            form_data.update({
                "employee_id": str(lid),
                "title_prefix": getattr(us_emp, "title_prefix", "Mr.") or "Mr.",
                "employee_name": emp_obj.employee_name or "",
                "id_number": emp_obj.id_number or "",
                "marital_status": getattr(us_emp, "marital_status", "Single") or "Single",
                "address": emp_obj.address or getattr(us_emp, "address", "") or "",
                "city": emp_obj.city or getattr(us_emp, "city", "") or "",
                "state": getattr(us_emp, "state", "NY") or "NY",
                "postal_code": emp_obj.postal_code or getattr(us_emp, "zip_code", "") or "",
                "phone": phone_val,
                "mobile_phone": phone_val,
                "email": emp_obj.email or getattr(us_emp, "email", "") or "",
                "contract_status": emp_obj.contract_status or "contract_personal",
                "hire_date": getattr(us_emp, "hire_date", "") or "",
                "department": getattr(us_emp, "department", "") or "",
                "pay_type": (getattr(us_emp, "pay_type", "hourly") or "hourly").capitalize(),
                "hourly_rate": float(getattr(us_emp, "pay_rate", 0.0) or 0.0),
                "overtime_rule": getattr(us_emp, "overtime_rule", "flsa_40") or "flsa_40",
                "pto_accrual_rate": float(getattr(us_emp, "pto_accrual_rate", 8.0) or 8.0),
                "filing_status": getattr(us_emp, "filing_status", "single") or "single",
                "dependents_credit": float(getattr(us_emp, "dependents_credit", 0.0) or 0.0),
                "extra_withholding": float(getattr(us_emp, "extra_withholding", 0.0) or 0.0),
                "retirement_401k_pct": float(getattr(us_emp, "retirement_401k_pct", 0.0) or 0.0),
                "health_insurance_deduction": float(getattr(us_emp, "health_insurance_deduction", 0.0) or 0.0),
                "state_tax_rate_override": float(getattr(us_emp, "state_tax_rate_override", 0.0) or 0.0),
            })

    years = list(range(2040, now.year - 11, -1))
    months = [
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December"
    ]
    month_idx = int(emp_month) if emp_month.isdigit() and 1 <= int(emp_month) <= 12 else now.month
    month_result = f"{months[month_idx - 1]} {emp_year}"

    return render_template(
        "template_US/hourscard.html",
        company=ctx,
        employees=employees,
        selected_employee_id=selected_emp_id,
        employeeMonth=emp_month,
        employeeYear=emp_year,
        selected_month=emp_month,
        selected_year=emp_year,
        month_result=month_result,
        months=months,
        years=years,
        form_data=form_data,
        today=now.strftime("%Y-%m-%d"),
    )


@us_bp.route("/save_hours", methods=["POST"])
@login_required
def us_save_hours():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    data = request.get_json(silent=True) or {}
    emp_id_raw = str(data.get("employee_id") or "").strip()
    emp_name = str(data.get("employee_name") or "").strip()
    month = str(data.get("month") or "").strip().zfill(2)
    year = str(data.get("year") or "").strip()
    hours_table = data.get("hours_table") or {}

    if not emp_id_raw.isdigit() or not month or not year:
        return jsonify({"success": False, "message": "Missing employee, month, or year."}), 400

    raw_num = int(emp_id_raw)
    emp_obj = (
        Employee.query.filter_by(local_id=raw_num, company_id=cid).first()
        or Employee.query.filter_by(id=raw_num, company_id=cid).first()
    )
    if not emp_obj:
        return jsonify({"success": False, "message": "Employee not found."}), 404

    # Always normalize to canonical local_id so save, reload, and W-2 match 100%
    lid = int(emp_obj.local_id or emp_obj.id)
    if not emp_name:
        emp_name = emp_obj.employee_name or ""

    session["selected_employee_id"] = str(lid)
    session["us_selected_month"] = month
    session["us_selected_year"] = year

    payload_json = json.dumps(hours_table, ensure_ascii=False)

    # 1. Save into WorkHours table if compatible
    saved = False
    try:
        from models import WorkHours
        rec = WorkHours.query.filter_by(
            company_id=cid,
            employee_id=lid,
            month=month,
            year=year,
        ).first()
        if not rec:
            rec = WorkHours(
                company_id=cid,
                employee_id=lid,
                employee_name=emp_name,
                month=month,
                year=year,
            )
            db.session.add(rec)

        rec.employee_name = emp_name
        if hasattr(rec, "data"):
            rec.data = payload_json
        elif hasattr(rec, "hours_data"):
            rec.hours_data = payload_json
        elif hasattr(rec, "hours_table"):
            rec.hours_table = payload_json

        db.session.commit()
        saved = True
    except Exception:
        db.session.rollback()

    # 2. Always mirror into us_saved_hours so reload & W-2 always find it reliably
    try:
        from sqlalchemy import text
        pk_col = "id SERIAL PRIMARY KEY" if db.engine.dialect.name == "postgresql" else "id INTEGER PRIMARY KEY AUTOINCREMENT"
        db.session.execute(text(f"""
            CREATE TABLE IF NOT EXISTS us_saved_hours (
                {pk_col},
                company_id INTEGER NOT NULL,
                employee_id INTEGER NOT NULL,
                employee_name TEXT,
                month TEXT NOT NULL,
                year TEXT NOT NULL,
                hours_json TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(company_id, employee_id, month, year)
            )
        """))
        db.session.execute(text("""
            INSERT INTO us_saved_hours (company_id, employee_id, employee_name, month, year, hours_json, updated_at)
            VALUES (:cid, :eid, :ename, :m, :y, :hjson, CURRENT_TIMESTAMP)
            ON CONFLICT(company_id, employee_id, month, year)
            DO UPDATE SET
                employee_name = excluded.employee_name,
                hours_json = excluded.hours_json,
                updated_at = CURRENT_TIMESTAMP
        """), {
            "cid": cid,
            "eid": lid,
            "ename": emp_name,
            "m": month,
            "y": year,
            "hjson": payload_json,
        })
        db.session.commit()
        saved = True
    except Exception as e:
        db.session.rollback()
        if not saved:
            return jsonify({"success": False, "message": f"Database error: {str(e)}"}), 500

    # 3. Sync Payroll Expense into USTransaction (1 clean row per employee/month/year, no duplicates)
    try:
        tax_dict = hours_table.get("tax") or {}
        def _pnum(v):
            try:
                return float(str(v or "0").replace(",", "").replace("$", "").strip() or 0.0)
            except ValueError:
                return 0.0

        total_cost = _pnum(tax_dict.get("total_salary_cost")) or _pnum(tax_dict.get("gross_salary"))
        if total_cost > 0:
            pay_ref = f"US-PAY-{lid}-{year}-{month}"
            existing_tx = USTransaction.query.filter_by(company_id=cid, reference=pay_ref).first()

            # Remove any accidental duplicate rows for this same payroll run
            extra_dupes = USTransaction.query.filter(
                USTransaction.company_id == cid,
                USTransaction.reference == pay_ref,
                USTransaction.id != (existing_tx.id if existing_tx else -1)
            ).all()
            for dup in extra_dupes:
                db.session.delete(dup)

            last_day = calendar.monthrange(int(year), int(month))[1]
            pay_date_us = f"{month}/{last_day:02d}/{year}"
            desc_text = f"Payroll ({month}/{year}) - {emp_name}"

            if not existing_tx:
                last_tx = USTransaction.query.filter_by(company_id=cid).order_by(USTransaction.local_id.desc()).first()
                next_lid = (int(last_tx.local_id) if (last_tx and last_tx.local_id) else 0) + 1
                new_tx = USTransaction(
                    company_id=cid,
                    local_id=next_lid,
                    tx_date=pay_date_us,
                    tx_type="expense",
                    category="Payroll & Wages",
                    description=desc_text,
                    amount=round(total_cost, 2),
                    payment_method="ACH",
                    reference=pay_ref,
                    source="payroll",
                )
                db.session.add(new_tx)
            else:
                existing_tx.tx_date = pay_date_us
                existing_tx.tx_type = "expense"
                existing_tx.category = "Payroll & Wages"
                existing_tx.description = desc_text
                existing_tx.amount = round(total_cost, 2)
                existing_tx.source = "payroll"

            db.session.commit()
    except Exception as tx_err:
        db.session.rollback()
        print(f"⚠ US Payroll USTransaction sync skipped: {tx_err}")

    return jsonify({
        "success": True,
        "employee_id": lid,
        "message": f"Saved US timesheet & payroll for {emp_name} ({month}/{year})!",
    })


@us_bp.route("/get_hours_data", methods=["GET"])
@login_required
def us_get_hours_data():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    emp_id = (request.args.get("employee_id") or session.get("selected_employee_id") or "").strip()
    month = (request.args.get("month") or session.get("us_selected_month") or "").strip().zfill(2)
    year = (request.args.get("year") or session.get("us_selected_year") or "").strip()

    if not emp_id.isdigit() or not month or not year:
        return jsonify({"empty": True})

    lid = int(emp_id)
    import json
    hours_table = None

    # 1. Check main WorkHours table
    try:
        from models import WorkHours
        rec = WorkHours.query.filter_by(
            company_id=cid, employee_id=lid, month=month, year=year
        ).first()
        if rec:
            raw = getattr(rec, "data", None) or getattr(rec, "hours_data", None) or getattr(rec, "hours_table", None)
            if raw:
                hours_table = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        db.session.rollback()

    # 2. Check fallback us_saved_hours table
    if not hours_table:
        try:
            from sqlalchemy import text
            row = db.session.execute(text("""
                SELECT hours_json FROM us_saved_hours
                WHERE company_id = :cid AND employee_id = :eid AND month = :m AND year = :y
            """), {"cid": cid, "eid": lid, "m": month, "y": year}).fetchone()
            if row and row[0]:
                hours_table = json.loads(row[0])
        except Exception:
            db.session.rollback()

    if not hours_table or not hours_table.get("work_day_entries"):
        return jsonify({"empty": True})

    return jsonify(hours_table)



@us_bp.route("/clear_display", methods=["POST"])
@login_required
def us_clear_display():
    session.pop("selected_employee_id", None)
    return redirect(url_for("us_app.us_hourscard"))




def _check_us_api_key():
    expected = (os.getenv("US_N8N_API_KEY") or os.getenv("N8N_API_KEY") or "").strip()
    provided = (
        request.headers.get("X-API-KEY")
        or request.headers.get("Authorization", "").replace("Bearer ", "")
        or request.args.get("api_key")
        or ""
    ).strip()
    return bool(expected) and (provided == expected)


@us_bp.route("/transactions", methods=["GET", "POST"])
@login_required
def us_transactions():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    if request.method == "POST":
        tx_type = (request.form.get("tx_type") or request.form.get("type") or "expense").strip().lower()
        if tx_type not in ("income", "expense"):
            flash("Invalid transaction type (Income / Expense).", "danger")
            return redirect(url_for("us_app.us_transactions"))

        amount = round(float(request.form.get("amount") or 0.0), 2)
        description = (request.form.get("description") or "").strip()

        if amount > 0:
            raw_date = (request.form.get("tx_date") or request.form.get("date") or ctx["today_us"]).strip()
            for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m-%d-%Y"):
                try:
                    raw_date = datetime.strptime(raw_date, fmt).strftime("%m/%d/%Y")
                    break
                except ValueError:
                    continue

            category_val = (request.form.get("category") or "General").strip()
            method_val = (request.form.get("payment_method") or "ACH").strip()
            ref_val = (request.form.get("reference") or "").strip()

            # Prevent duplicate submission on double-click or page refresh
            existing_manual = USTransaction.query.filter_by(
                company_id=cid,
                tx_date=raw_date,
                tx_type=tx_type,
                category=category_val,
                description=description,
                amount=amount,
                payment_method=method_val,
                source="manual",
            ).first()
            if existing_manual:
                flash("This exact US transaction was already recorded.", "warning")
                return redirect(url_for("us_app.us_transactions"))

            saved_filename = ""
            file_obj = request.files.get("attachment")
            if file_obj and file_obj.filename:
                safe_name = f"us_{cid}_{int(datetime.utcnow().timestamp())}_{secure_filename(file_obj.filename)}"
                upload_dir = os.path.join(current_app.root_path, "static", "uploads")
                os.makedirs(upload_dir, exist_ok=True)
                file_obj.save(os.path.join(upload_dir, safe_name))
                saved_filename = safe_name

            last_tx = USTransaction.query.filter_by(company_id=cid).order_by(USTransaction.local_id.desc()).first()
            next_lid = (int(last_tx.local_id) if (last_tx and last_tx.local_id) else 0) + 1

            tx = USTransaction(
                company_id=cid,
                local_id=next_lid,
                tx_date=raw_date,
                tx_type=tx_type,
                category=category_val,
                description=description,
                amount=amount,
                payment_method=method_val,
                reference=ref_val,
                source="manual",
                attachment_path=saved_filename,
            )
            db.session.add(tx)
            db.session.commit()
            flash("US transaction recorded successfully!", "success")
        return redirect(url_for("us_app.us_transactions"))

    selected_month = (request.args.get("month") or "").strip()
    if selected_month.isdigit() and 1 <= int(selected_month) <= 12:
        selected_month = selected_month.zfill(2)
    elif selected_month.lower() in ("all", "0", "00"):
        selected_month = ""

    selected_year = (request.args.get("year") or "").strip() or str(ctx["tax_year"])
    search = (request.args.get("q") or "").strip().lower()
    search_num = search.replace(",", "").replace("$", "")
    is_numeric_search = search_num.replace(".", "", 1).isdigit()
    search_float = float(search_num) if is_numeric_search else 0.0

    all_rows = USTransaction.query.filter_by(company_id=cid).order_by(USTransaction.id.desc()).all()
    tx_list = []
    for r in all_rows:
        parts = str(r.tx_date or "").strip().split("/")
        if len(parts) == 3:
            mm, _, yyyy = parts[0].zfill(2), parts[1], parts[2]
            if selected_month and mm != selected_month:
                continue
            if selected_year and yyyy != selected_year:
                continue

        if search:
            if is_numeric_search:
                if abs(float(r.amount or 0.0) - search_float) >= 0.005:
                    continue
            else:
                haystack = f"{r.description or ''} {r.category or ''} {r.tx_date or ''} {r.reference or ''} {r.payment_method or ''}".lower()
                if search not in haystack:
                    continue
        tx_list.append(r)

    categories = Category.query.filter_by(company_id=cid).order_by(Category.name.asc()).all()
    display_year = selected_year or str(ctx["tax_year"])
    years = list(range(2040, datetime.today().year - 11, -1))
    api_key_preview = (os.getenv("US_N8N_API_KEY") or os.getenv("N8N_API_KEY") or "NOT_SET_IN_ENV")

    return render_template(
        "template_US/transactions.html",
        company=ctx,
        tx_list=tx_list,
        categories=categories,
        selected_month=selected_month,
        selected_year=display_year,
        search=search,
        years=years,
        today=datetime.today().strftime("%Y-%m-%d"),
        api_key_preview=api_key_preview,
    )


@us_bp.route("/transaction/add", methods=["POST"])
@login_required
def add_us_transaction():
    return us_transactions()


@us_bp.route("/transactions/<int:tx_id>/delete", methods=["POST"])
@us_bp.route("/transaction/delete/<int:tx_id>", methods=["POST"])
@login_required
def delete_us_transaction(tx_id):
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    tx = USTransaction.query.filter_by(id=int(tx_id), company_id=cid).first()

    if not tx:
        flash("Transaction not found.", "warning")
        return redirect(request.referrer or url_for("us_app.us_transactions"))

    ref_val = str(getattr(tx, "reference", "") or "")
    src_val = str(getattr(tx, "source", "") or "").lower()
    if (ref_val.startswith("US-INV-") or src_val == "invoice") and (tx.tx_type or "").lower() == "income":
        flash("Cannot delete an income transaction linked to an active US Invoice. Cancel the invoice instead.", "danger")
        return redirect(request.referrer or url_for("us_app.us_transactions"))

    if getattr(tx, "attachment_path", None):
        try:
            clean_name = os.path.basename(str(tx.attachment_path).strip())
            if clean_name:
                file_path = os.path.join(current_app.root_path, "static", "uploads", clean_name)
                if os.path.exists(file_path) and os.path.isfile(file_path):
                    os.remove(file_path)
        except Exception as file_err:
            print(f"⚠ US attachment cleanup skipped: {file_err}")

    db.session.delete(tx)
    db.session.commit()
    flash("US transaction and attached receipt deleted.", "success")
    return redirect(request.referrer or url_for("us_app.us_transactions"))


@us_bp.route("/api/transactions_list", methods=["GET"])
@login_required
def us_api_transactions_list():
    try:
        ctx = _get_us_company_context()
        cid = int(ctx["id"])
        rows = USTransaction.query.filter_by(company_id=cid).order_by(USTransaction.id.desc()).all()
        result = []
        for t in rows:
            raw_path = getattr(t, "attachment_path", "") or ""
            safe_url = f"/static/uploads/{os.path.basename(raw_path)}" if raw_path else ""
            result.append({
                "id": t.id,
                "local_id": t.local_id,
                "date": t.tx_date or "",
                "description": t.description or "",
                "amount": float(t.amount or 0.0),
                "type": (t.tx_type or "expense").lower(),
                "category": t.category or "General",
                "category_display": t.category or "General",
                "payment_method": t.payment_method or "",
                "reference": t.reference or "",
                "source": t.source or "manual",
                "attachment": safe_url,
            })
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@us_bp.route("/api/transaction/add_from_n8n", methods=["POST"])
def us_api_add_transaction_from_n8n():
    try:
        if not _check_us_api_key():
            return jsonify({"ok": False, "error": "Unauthorized API Access"}), 401

        data = request.get_json(silent=True) or {}
        if "amount" not in data:
            return jsonify({"ok": False, "error": "Amount is required"}), 400

        try:
            cid = int(data.get("company_id") or OWNER_COMPANY_ID)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Invalid company_id"}), 400

        raw_amount = round(float(data.get("amount") or 0.0), 2)
        if raw_amount <= 0:
            return jsonify({"ok": False, "error": "Amount must be greater than 0"}), 400

        raw_date = str(data.get("date") or data.get("tx_date") or datetime.today().strftime("%m/%d/%Y")).strip()
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m-%d-%Y"):
            try:
                raw_date = datetime.strptime(raw_date, fmt).strftime("%m/%d/%Y")
                break
            except ValueError:
                continue

        final_desc = str(data.get("description") or "Automated Receipt via n8n").strip()
        tx_type = str(data.get("type") or data.get("tx_type") or "expense").strip().lower()
        if tx_type not in ("income", "expense"):
            tx_type = "expense"

        duplicate = USTransaction.query.filter_by(
            company_id=cid,
            tx_date=raw_date,
            tx_type=tx_type,
            description=final_desc,
            amount=raw_amount,
        ).first()
        if duplicate:
            return jsonify({
                "ok": True,
                "status": "duplicate",
                "transaction_id": duplicate.id,
                "message": "An identical US transaction already exists"
            }), 200

        saved_filename = ""
        file_b64 = str(data.get("file_base64") or "").strip()
        raw_filename = str(data.get("file_name") or "").strip()
        if file_b64:
            try:
                if "," in file_b64 and file_b64.startswith("data:"):
                    file_b64 = file_b64.split(",", 1)[-1]
                file_bytes = base64.b64decode(file_b64)
                ext = os.path.splitext(raw_filename)[-1].lower()
                if ext not in (".pdf", ".png", ".jpg", ".jpeg", ".webp"):
                    ext = ".pdf"
                saved_filename = f"us_n8n_{cid}_{secrets.token_hex(4)}{ext}"
                upload_dir = os.path.join(current_app.root_path, "static", "uploads")
                os.makedirs(upload_dir, exist_ok=True)
                with open(os.path.join(upload_dir, saved_filename), "wb") as f:
                    f.write(file_bytes)
            except Exception as attach_err:
                print(f"⚠ Failed to save US n8n receipt attachment: {attach_err}")

        last_tx = USTransaction.query.filter_by(company_id=cid).order_by(USTransaction.local_id.desc()).first()
        next_lid = (int(last_tx.local_id) if (last_tx and last_tx.local_id) else 0) + 1

        new_tx = USTransaction(
            company_id=cid,
            local_id=next_lid,
            tx_date=raw_date,
            tx_type=tx_type,
            category=str(data.get("category") or "Automated Expense").strip(),
            description=final_desc,
            amount=raw_amount,
            payment_method=str(data.get("payment_method") or "Credit Card").strip(),
            reference=str(data.get("reference") or "").strip(),
            source="n8n_google",
            attachment_path=saved_filename,
        )
        db.session.add(new_tx)
        db.session.commit()

        return jsonify({
            "ok": True,
            "status": "success",
            "transaction_id": new_tx.id,
            "local_id": new_tx.local_id,
            "attachment_path": saved_filename,
        }), 201

    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500


@us_bp.route("/api/transactions", methods=["GET", "POST"])
def api_us_transactions():
    if not _check_us_api_key():
        return jsonify({"ok": False, "error": "Unauthorized: Invalid X-API-KEY"}), 401

    if request.method == "GET":
        company_id = int(request.args.get("company_id") or OWNER_COMPANY_ID)
        rows = (
            USTransaction.query
            .filter_by(company_id=company_id)
            .order_by(USTransaction.id.desc())
            .limit(100)
            .all()
        )
        return jsonify({"ok": True, "count": len(rows), "transactions": [r.to_dict() for r in rows]})

    data = request.get_json(silent=True) or request.form.to_dict()
    company_id = int(data.get("company_id") or OWNER_COMPANY_ID)
    tx_type = str(data.get("type") or data.get("tx_type") or "expense").strip().lower()
    if tx_type not in ("income", "expense"):
        tx_type = "expense"

    amount = round(float(data.get("amount") or 0.0), 2)
    if amount <= 0:
        return jsonify({"ok": False, "error": "Amount must be greater than 0"}), 400

    raw_date = str(data.get("date") or data.get("tx_date") or datetime.today().strftime("%m/%d/%Y")).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m-%d-%Y"):
        try:
            raw_date = datetime.strptime(raw_date, fmt).strftime("%m/%d/%Y")
            break
        except ValueError:
            continue

    final_desc = str(data.get("description") or "Google / n8n Automated Entry").strip()
    duplicate = USTransaction.query.filter_by(
        company_id=company_id,
        tx_date=raw_date,
        tx_type=tx_type,
        description=final_desc,
        amount=amount,
    ).first()
    if duplicate:
        return jsonify({
            "ok": True,
            "status": "duplicate",
            "id": duplicate.id,
            "local_id": duplicate.local_id,
            "message": "An identical US transaction already exists"
        }), 200

    last_tx = USTransaction.query.filter_by(company_id=company_id).order_by(USTransaction.local_id.desc()).first()
    next_lid = (int(last_tx.local_id) if (last_tx and last_tx.local_id) else 0) + 1

    tx = USTransaction(
        company_id=company_id,
        local_id=next_lid,
        tx_date=raw_date,
        tx_type=tx_type,
        category=str(data.get("category") or "Automated").strip(),
        description=final_desc,
        amount=amount,
        payment_method=str(data.get("payment_method") or "ACH").strip(),
        reference=str(data.get("reference") or "").strip(),
        source=str(data.get("source") or "n8n_google").strip(),
    )
    db.session.add(tx)
    db.session.commit()

    return jsonify({"ok": True, "id": tx.id, "local_id": tx.local_id, "message": f"US {tx.tx_type} of ${tx.amount:.2f} recorded."}), 201




@us_bp.route("/profit", methods=["GET", "POST"])
@login_required
def us_profit():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    today_dt = datetime.today()
    raw_month = request.args.get("month")
    if raw_month is None:
        selected_month = today_dt.strftime("%m")
        all_months = False
    elif raw_month.strip().lower() in ("", "all", "0", "00"):
        selected_month = ""
        all_months = True
    elif raw_month.strip().isdigit() and 1 <= int(raw_month.strip()) <= 12:
        selected_month = raw_month.strip().zfill(2)
        all_months = False
    else:
        selected_month = ""
        all_months = True

    selected_year = str(ctx["tax_year"])
    search = (request.args.get("q") or "").strip().lower()

    all_invoices = USInvoice.query.filter_by(company_id=cid).order_by(USInvoice.id.desc()).all()
    all_paychecks = USPaycheck.query.filter_by(company_id=cid).order_by(USPaycheck.id.desc()).all()
    all_tx = USTransaction.query.filter_by(company_id=cid).order_by(USTransaction.id.desc()).all()

    all_products_dict = {}
    unsold_inventory_value = 0.0
    for p in Product.query.filter_by(company_id=cid).all():
        if getattr(p, "local_id", None) is not None:
            all_products_dict[str(p.local_id)] = p
        all_products_dict[str(p.id)] = p

        # Dynamic closing/unsold inventory valuation (units in stock * weighted cost price)
        if (getattr(p, "income_category", "product") or "product") == "product":
            qty_left = max(float(getattr(p, "quantity", 0) or 0.0), 0.0)
            unit_cost = float(getattr(p, "cost_price", 0.0) or 0.0)
            if qty_left > 0 and unit_cost > 0:
                unsold_inventory_value += (qty_left * unit_cost)

    unsold_inventory_value = round(unsold_inventory_value, 2)

    def _match_period(us_date_str):
        s = str(us_date_str or "").strip()
        if not s:
            return False
        if "/" in s:
            parts = s.split("/")
            if len(parts) == 3:
                mm, _, yyyy = parts[0].zfill(2), parts[1], parts[2][:4]
                if selected_year and yyyy != selected_year:
                    return False
                return all_months or mm == selected_month
        elif "-" in s:
            parts = s.split("-")
            if len(parts) == 3 and len(parts[0]) == 4:
                yyyy, mm = parts[0], parts[1].zfill(2)
                if selected_year and yyyy != selected_year:
                    return False
                return all_months or mm == selected_month
        return False

    filtered_invoices = []
    for inv in all_invoices:
        if (inv.status or "").lower() == "canceled":
            continue
        if not _match_period(inv.issue_date):
            continue
        if search and search not in (inv.customer_name or "").lower() and search not in (inv.invoice_number or "").lower():
            continue
        inv.parsed_items = json.loads(inv.items_json or "[]")
        filtered_invoices.append(inv)

    grouped_map = {}
    total_invoice_rev = 0.0
    total_sales_tax = 0.0
    total_cogs = 0.0

    for inv in filtered_invoices:
        cname = inv.customer_name or "Unknown Customer"
        if cname not in grouped_map:
            grouped_map[cname] = {
                "customer_name": cname,
                "customer_tin": inv.customer_tin or "---",
                "total_paid": 0.0,
                "invoices": [],
            }
        grouped_map[cname]["invoices"].append(inv)

        if (inv.status or "").lower() == "paid":
            sub = float(inv.sub_total or 0.0)
            grouped_map[cname]["total_paid"] += sub
            total_invoice_rev += sub
            total_sales_tax += float(inv.sales_tax_amount or 0.0)

            for row in inv.parsed_items:
                qty = float(row.get("quantity") or row.get("qty") or 0.0)
                pid = str(row.get("product_id") or "").strip()
                if pid and pid in all_products_dict:
                    prod = all_products_dict[pid]
                    if (getattr(prod, "income_category", "product") or "product") == "product":
                        total_cogs += float(prod.cost_price or 0.0) * qty

    manual_incomes_list = []
    expenses_list = []
    for t in all_tx:
        if not _match_period(t.tx_date):
            continue
        ref_str = str(getattr(t, "reference", "") or "")
        if ref_str.startswith("US-INV-"):
            continue
        if search:
            haystack = f"{t.description or ''} {t.category or ''} {t.tx_date or ''} {ref_str}".lower()
            if search not in haystack:
                continue

        t_type = (t.tx_type or "").lower()
        if t_type == "income":
            manual_incomes_list.append(t)
        elif t_type == "expense":
            expenses_list.append(t)

    paychecks = []
    for p in all_paychecks:
        if not _match_period(p.pay_date):
            continue
        if search:
            emp_name = (p.employee.full_name if getattr(p, "employee", None) else "") or ""
            if search not in emp_name.lower() and search not in str(p.pay_date or "").lower():
                continue
        paychecks.append(p)

    total_manual_income = round(sum(float(t.amount or 0.0) for t in manual_incomes_list), 2)
    total_expenses = round(sum(float(t.amount or 0.0) for t in expenses_list), 2)
    total_payroll = round(sum(float(p.gross_pay or 0.0) for p in paychecks), 2)

    total_revenue = round(total_invoice_rev + total_manual_income, 2)
    total_cogs = round(total_cogs, 2)
    total_sales_tax = round(total_sales_tax, 2)
    net_profit = round(total_revenue - total_cogs - total_expenses - total_payroll, 2)

    years = list(range(2040, today_dt.year - 11, -1))
    months_list = ["01", "02", "03", "04", "05", "06", "07", "08", "09", "10", "11", "12"]

    return render_template(
        "template_US/profit.html",
        company=ctx,
        grouped_customers=list(grouped_map.values()),
        manual_incomes_list=manual_incomes_list,
        expenses_list=expenses_list,
        paychecks=paychecks,
        total_revenue=total_revenue,
        total_manual_income=total_manual_income,
        total_cogs=total_cogs,
        unsold_inventory_value=unsold_inventory_value,
        total_expenses=total_expenses,
        total_payroll=total_payroll,
        total_sales_tax=total_sales_tax,
        net_profit=net_profit,
        selected_month=selected_month,
        all_months=all_months,
        selected_year=selected_year,
        search=search,
        months=months_list,
        years=years,
    )





@us_bp.route("/api/n8n-ingest", methods=["POST"])
def api_us_n8n_ingest():
    provided_key = (
        request.headers.get("X-API-Key")
        or request.headers.get("X-API-KEY")
        or request.headers.get("Authorization", "").replace("Bearer ", "")
        or ""
    ).strip()
    expected_us = (os.getenv("US_N8N_API_KEY") or "").strip()
    expected_main = (os.getenv("N8N_API_KEY") or "").strip()

    if not provided_key or (provided_key != expected_us and provided_key != expected_main):
        return jsonify({"ok": False, "error": "Unauthorized: Invalid API Key"}), 401

    data = request.get_json(silent=True) or {}
    cid = int(data.get("company_id") or OWNER_COMPANY_ID)

    sup_block = data.get("supplier") if isinstance(data.get("supplier"), dict) else {}
    inv_block = data.get("invoice") if isinstance(data.get("invoice"), dict) else {}
    exp_block = data.get("expense") if isinstance(data.get("expense"), dict) else {}

    doc_type = str(data.get("doc_type") or data.get("type") or "expense").strip().lower()
    raw_date = str(
        exp_block.get("date")
        or inv_block.get("invoice_date")
        or sup_block.get("date")
        or data.get("date")
        or datetime.today().strftime("%m/%d/%Y")
    ).strip()
    if "-" in raw_date and len(raw_date.split("-")) == 3:
        parts = raw_date.split("-")
        if len(parts[0]) == 4:
            raw_date = f"{parts[1]}/{parts[2]}/{parts[0]}"

    vendor_name = str(sup_block.get("supplier_name") or data.get("supplier_name") or "").strip()
    vendor_ein = str(sup_block.get("supplier_number") or data.get("supplier_number") or "").strip()
    vendor_email = str(sup_block.get("email") or data.get("supplier_email") or "").strip()
    vendor_phone = str(sup_block.get("phone") or data.get("supplier_phone") or "").strip()
    vendor_address = str(sup_block.get("address") or data.get("supplier_address") or "").strip()
    invoice_num = str(inv_block.get("invoice_number") or data.get("invoice_number") or "").strip()
    category_name = str(exp_block.get("category") or data.get("category") or "Vendor & Supplies").strip()
    pay_method = str(sup_block.get("payment_terms") or data.get("payment_method") or "Credit Card").strip()
    total_amount = round(float(exp_block.get("total_with_vat") or exp_block.get("total_before_vat") or data.get("total_amount") or 0.0), 2)
    items = data.get("items") or []

    # 1. Upsert US Vendor / Supplier (English only, zero translation)
    supplier_obj = None
    if vendor_name:
        supplier_obj = Supplier.query.filter(
            Supplier.company_id == cid,
            db.func.lower(Supplier.supplier_name) == vendor_name.lower(),
        ).first()
        if not supplier_obj:
            last_s = Supplier.query.filter_by(company_id=cid).order_by(Supplier.local_id.desc()).first()
            next_s_lid = (int(last_s.local_id) if (last_s and last_s.local_id) else 0) + 1
            supplier_obj = Supplier(
                company_id=cid,
                local_id=next_s_lid,
                supplier_name=vendor_name,
                supplier_number=vendor_ein,
                address=vendor_address,
                phone=vendor_phone,
                email=vendor_email,
                date=raw_date,
                payment_terms="net30",
            )
            db.session.add(supplier_obj)
            db.session.flush()

    # 2. Update US Inventory / Products with Moving Average Cost (English only, zero translation)
    items_added = 0
    for item in items:
        item_name = str(item.get("name") or item.get("description") or "").strip()
        if not item_name:
            continue
        qty = float(item.get("qty") or item.get("quantity") or 1.0)
        unit_cost = round(float(item.get("cost_price") or item.get("price") or 0.0), 2)
        sell_price = round(float(item.get("sell_price") or (unit_cost * 1.3)), 2)
        sku = str(item.get("sku") or "").strip()

        prod = Product.query.filter(
            Product.company_id == cid,
            db.func.lower(Product.name) == item_name.lower(),
        ).first()

        if prod:
            old_qty = max(float(prod.quantity or 0.0), 0.0)
            old_cost = float(prod.cost_price or 0.0)
            if qty > 0 and unit_cost > 0 and old_qty > 0 and old_cost > 0:
                weighted_cost = round(((old_qty * old_cost) + (qty * unit_cost)) / (old_qty + qty), 2)
            elif unit_cost > 0:
                weighted_cost = unit_cost
            else:
                weighted_cost = old_cost

            prod.quantity = old_qty + qty
            prod.cost_price = weighted_cost
            prod.received_date = raw_date
            if supplier_obj and hasattr(prod, "supplier_id"):
                prod.supplier_id = supplier_obj.id
        else:
            last_p = Product.query.filter_by(company_id=cid).order_by(Product.local_id.desc()).first()
            next_p_lid = (int(last_p.local_id) if (last_p and last_p.local_id) else 0) + 1
            prod = Product(
                company_id=cid,
                local_id=next_p_lid,
                sku=sku or str(next_p_lid),
                name=item_name,
                price=sell_price,
                cost_price=unit_cost,
                quantity=qty,
                received_date=raw_date,
                income_category="product",
            )
            if supplier_obj and hasattr(prod, "supplier_id"):
                prod.supplier_id = supplier_obj.id
            db.session.add(prod)
            db.session.flush()

        try:
            _us_save_inventory_transaction(
                company_id=cid,
                local_id=prod.local_id,
                received_date=raw_date,
                stock_in=qty,
                cost_price=unit_cost,
                supplier_id=supplier_obj.id if supplier_obj else None,
                supplier_name=supplier_obj.supplier_name if supplier_obj else None,
            )
        except Exception as batch_err:
            print(f"⚠ US n8n inventory batch warning: {batch_err}")

        items_added += 1

    # 3. Record in isolated US Transactions Ledger (USTransaction)
    if total_amount <= 0 and items:
        total_amount = round(
            sum(float(i.get("qty") or 1) * float(i.get("cost_price") or i.get("price") or 0) for i in items),
            2,
        )

    tx_id = None
    if total_amount > 0:
        tx_type = "income" if doc_type == "income" else "expense"
        desc_text = str(data.get("description") or "").strip()
        if not desc_text:
            desc_text = f"{vendor_name} — Invoice #{invoice_num}".strip(" —#") if vendor_name else "US Automated Receipt"

        last_tx = USTransaction.query.filter_by(company_id=cid).order_by(USTransaction.local_id.desc()).first()
        next_tx_lid = (int(last_tx.local_id) if (last_tx and last_tx.local_id) else 0) + 1

        tx = USTransaction(
            company_id=cid,
            local_id=next_tx_lid,
            tx_date=raw_date,
            tx_type=tx_type,
            category=category_name,
            description=desc_text,
            amount=total_amount,
            payment_method=pay_method,
            reference=invoice_num,
            source="n8n_google",
        )
        db.session.add(tx)
        db.session.flush()
        tx_id = tx.id

    db.session.commit()

    return jsonify({
        "ok": True,
        "company_id": cid,
        "transaction_id": tx_id,
        "vendor_id": supplier_obj.id if supplier_obj else None,
        "items_processed": items_added,
        "amount_usd": total_amount,
    }), 201



# ------------------------------------------------------------------
#  US PAYMENT LINKS & GATEWAY ROUTES (Synced with main.py logic)
# ------------------------------------------------------------------

@us_bp.route("/payment/create_link", methods=["POST"])
@login_required
def us_create_payment_link():
    try:
        ctx = _get_us_company_context()
        active_company_id = int(ctx["id"])

        data = request.get_json(silent=True) or {}
        amount_raw = data.get("amount")
        amount_val = float(amount_raw) if amount_raw else 0.0
        inv_id_raw = data.get("invoice_id")
        inv_id = int(inv_id_raw) if str(inv_id_raw or "").isdigit() else None

        new_payment = Payment()
        new_payment.company_id = active_company_id
        new_payment.invoice_id = None  # Avoids ForeignKey crash if pointing to main Invoice table
        new_payment.payment_date = datetime.today().date()
        new_payment.payment_method = "credit"
        new_payment.payment_amount = amount_val
        new_payment.bank = "pending_credit_payment"
        new_payment.branch = f"US_INV:{inv_id}" if inv_id else ""
        new_payment.account_number = ""

        db.session.add(new_payment)
        db.session.commit()

        # Use '.us_public_payment_gateway' so Flask resolves the current blueprint automatically
        secure_url = url_for(".us_public_payment_gateway", token=str(new_payment.id), _external=True)

        return jsonify({
            "status": "success",
            "url": secure_url,
            "payment_id": new_payment.id
        }), 200

    except Exception as e:
        db.session.rollback()
        print(f"❌ US Create Link Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500
        

@us_bp.route("/pay/<string:token>", methods=["GET", "POST"], strict_slashes=False)
def us_public_payment_gateway(token=None):
    try:
        if not token:
            token = request.args.get("token")
        if not token:
            return "<h1>Missing payment token parameter</h1>", 400

        link_obj = db.session.get(Payment, int(token)) if str(token).isdigit() else None
        if not link_obj:
            return "<h1>Link not found or has been expired</h1>", 404

        comp_id = int(getattr(link_obj, "company_id", 1) or 1)
        display_amount = float(getattr(link_obj, "payment_amount", 0.0))
        inv_num = getattr(link_obj, "invoice_id", None)

        if request.method == "GET":
            customer_name = ""
            customer_address = ""
            customer_city = ""

            if inv_num:
                us_inv = USInvoice.query.filter_by(id=int(inv_num), company_id=comp_id).first()
                if us_inv:
                    customer_name = us_inv.customer_name or ""
                    customer_address = us_inv.customer_address or ""
                    customer_city = us_inv.customer_city_state_zip or ""

            company_obj = db.session.get(Company, comp_id)
            t_dict = json.loads(company_obj.translations_json or "{}") if (company_obj and getattr(company_obj, "translations_json", None)) else {}
            en_block = t_dict.get("en") if isinstance(t_dict.get("en"), dict) else {}
            company_ctx = {
                "id": comp_id,
                "name": (en_block.get("name") or (company_obj.name if company_obj else "US Company")).strip(),
                "address": (en_block.get("address") or (company_obj.address if company_obj else "")).strip(),
                "city": (en_block.get("city") or (company_obj.city if company_obj else "")).strip(),
                "phone": (company_obj.phone if company_obj else "") or "",
                "email": (company_obj.email if company_obj else "") or "",
                "logo": (company_obj.logo if company_obj else "") or "",
                "currency": "USD",
            }

            template_name = "template_US/public_payment_gateway.html" if os.path.exists(
                os.path.join(current_app.root_path, "templates", "template_US", "public_payment_gateway.html")
            ) else "public_payment_gateway.html"

            return render_template(
                template_name,
                link=link_obj,
                amount=display_amount,
                description_key="payment.invoice_desc",
                invoice_id=inv_num,
                customer_name=customer_name,
                customer_address=customer_address,
                customer_city=customer_city,
                company=company_ctx,
                company_db=company_obj,
                language="en",
                token=token,
                currency="USD"
            )

        elif request.method == "POST":
            post_data = request.get_json(silent=True) or {}
            card_number = post_data.get("card_number")
            card_expiry = post_data.get("card_expiry")
            card_cvv = post_data.get("card_cvv")
            holder_id = post_data.get("holder_id")
            card_holder_name = post_data.get("card_holder_name", "External Client")

            company_obj = db.session.get(Company, comp_id)
            terminal_number = getattr(company_obj, "cardcom_terminal", "TEST_TERMINAL_12345")
            api_name = getattr(company_obj, "cardcom_api_name", "TEST_USER")

            cardcom_payload = {
                "TerminalNumber": terminal_number,
                "ApiName": api_name,
                "ReturnValue": str(link_obj.id),
                "Operation": "1",
                "SumToCharge": f"{display_amount:.2f}",
                "CardNumber": card_number,
                "CardValidity": card_expiry,
                "CVV": card_cvv,
                "IdNum": holder_id,
                "CardOwnerName": card_holder_name,
                "InvoiceNo": str(inv_num) if inv_num else "0"
            }

            try:
                gateway_url = "https://cardcom.co.il"
                merchant_gateway_provider = getattr(company_obj, "gateway_provider", "stripe").lower()
                if merchant_gateway_provider == "meshulam":
                    gateway_url = "https://meshulam.co.il"
                elif merchant_gateway_provider == "yaad":
                    gateway_url = "https://yaad.net"
                elif merchant_gateway_provider == "stripe":
                    gateway_url = "https://stripe.com"

                if terminal_number == "TEST_TERMINAL_12345":
                    cardcom_response_data = {"ResponseCode": "0", "Description": "Success", "TicketNumber": "US-CC178263"}
                else:
                    from urllib.parse import parse_qs
                    cardcom_net_call = requests.post(gateway_url, data=cardcom_payload, timeout=15)
                    cardcom_response_data = {k: v[0] for k, v in parse_qs(cardcom_net_call.text).items()}

                if cardcom_response_data.get("ResponseCode") == "0":
                    ticket_number = cardcom_response_data.get("TicketNumber", "APPROVED")
                    link_obj.bank = ticket_number
                    link_obj.branch = ticket_number
                    link_obj.account_number = "APPROVED"

                    # Mark linked USInvoice as Paid if present
                    if inv_num:
                        us_inv = USInvoice.query.filter_by(id=int(inv_num), company_id=comp_id).first()
                        if us_inv and (us_inv.status or "").lower() != "paid":
                            us_inv.status = "Paid"
                            us_inv.paid_date = datetime.today().strftime("%m/%d/%Y")
                            us_inv.payment_method = "CREDIT CARD"

                    db.session.commit()
                    return jsonify({
                        "status": "success",
                        "message": "Payment cleared successfully",
                        "reference_number": ticket_number
                    }), 200
                else:
                    err_desc = cardcom_response_data.get("Description", "Transaction declined by credit card issuer.")
                    return jsonify({"status": "error", "message": err_desc}), 400

            except Exception as net_err:
                print(f"❌ US Payment API Connection Timeout/Error: {net_err}")
                return jsonify({"status": "error", "message": "Failed to communicate with credit card clearing gateway."}), 502

    except Exception as e:
        db.session.rollback()
        return "An internal server error occurred", 500


@us_bp.route("/api/payment/check_status/<int:payment_id>", methods=["GET"])
def us_check_payment_status(payment_id):
    try:
        payment = db.session.get(Payment, payment_id)
        if not payment:
            return jsonify({"status": "not_found"}), 404

        is_paid = payment.bank and payment.bank != "pending_credit_payment"
        if is_paid:
            return jsonify({
                "status": "paid",
                "reference": payment.bank,
                "date": payment.payment_date.strftime("%Y-%m-%d") if hasattr(payment.payment_date, "strftime") else datetime.utcnow().strftime("%Y-%m-%d")
            }), 200
        return jsonify({"status": "pending"}), 200

    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@us_bp.route("/api/payments/callback", methods=["POST"])
@login_required
def us_payment_callback():
    data = request.get_json(silent=True) or {}
    status = data.get("status")
    invoice_id = data.get("internal_invoice_id")
    transaction_id = data.get("transaction_id")

    if not invoice_id:
        return "Missing invoice ID", 400

    us_inv = db.session.get(USInvoice, int(invoice_id))
    if not us_inv:
        return "Invoice not found", 404

    if status == "success":
        if (us_inv.status or "").lower() == "paid":
            return "Already processed", 200

        us_inv.status = "Paid"
        us_inv.paid_date = datetime.today().strftime("%m/%d/%Y")
        us_inv.payment_method = f"ONLINE ({transaction_id})" if transaction_id else "ONLINE"
        db.session.commit()

    return "OK", 200


# ----------------------------------------------------
# ROUTE: Save Backup All Folders and Files From Postgres Data History Download (US App)
# ----------------------------------------------------

@us_bp.route('/download_backup')
@login_required
def download_us_backup():
    import os
    import json
    import zipfile
    import tempfile
    from datetime import datetime
    from flask import current_app, session, send_file, abort
    from flask_login import current_user
    from sqlalchemy import inspect
    from database import db, OWNER_COMPANY_ID

    # Permission check: Owner or Manager only
    is_owner_user = bool(session.get('owner_access') or getattr(current_user, 'role', '') == 'owner')
    is_manager_user = getattr(current_user, 'role', '') in ('owner', 'manager')
    if not (is_owner_user or is_manager_user):
        abort(403)

    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    temp_root = tempfile.gettempdir()
    backup_dir = os.path.join(temp_root, f'us_backup_{timestamp}')
    db_dir = os.path.join(backup_dir, 'database_tables')
    os.makedirs(db_dir, exist_ok=True)

    inspector = inspect(db.engine)
    schema_name = 'public' if db.engine.dialect.name == 'postgresql' else None
    table_prefix = 'public.' if schema_name else ''
    tables = inspector.get_table_names(schema=schema_name)

    if is_owner_user:
        active_cid = session.get('active_company_id') or session.get('company_id') or OWNER_COMPANY_ID
        my_company_id = int(active_cid)
        owner_mode = (my_company_id == int(OWNER_COMPANY_ID))
    else:
        owner_mode = False
        my_company_id = getattr(current_user, 'company_id', None)

    if not owner_mode and not my_company_id:
        abort(403)

    cid_str = str(my_company_id) if my_company_id is not None else ''

    # Pre-fetch invoice IDs for single-company mode so invoice_item is also backed up
    company_inv_ids = []
    if not owner_mode and my_company_id:
        inv_rows = db.session.execute(
            db.text(f'SELECT id FROM {table_prefix}"invoice" WHERE company_id = :cid'),
            {'cid': int(my_company_id)}
        ).fetchall()
        company_inv_ids = [r[0] for r in inv_rows]

    # 1. Database Tables Backup (PostgreSQL + SQLite Safe - Includes US & Main Tables)
    for table in tables:
        columns = [col['name'] for col in inspector.get_columns(table, schema=schema_name)]
        if owner_mode:
            rows = db.session.execute(db.text(f'SELECT * FROM {table_prefix}"{table}"')).mappings().all()
        elif 'company_id' in columns:
            rows = db.session.execute(
                db.text(f'SELECT * FROM {table_prefix}"{table}" WHERE company_id = :cid'),
                {'cid': int(my_company_id)}
            ).mappings().all()
        elif table in ('company', 'companies') and 'id' in columns:
            rows = db.session.execute(
                db.text(f'SELECT * FROM {table_prefix}"{table}" WHERE id = :cid'),
                {'cid': int(my_company_id)}
            ).mappings().all()
        elif table == 'invoice_item' and 'invoice_id' in columns:
            if company_inv_ids:
                ids_csv = ",".join(str(int(i)) for i in company_inv_ids)
                rows = db.session.execute(
                    db.text(f'SELECT * FROM {table_prefix}"invoice_item" WHERE invoice_id IN ({ids_csv})')
                ).mappings().all()
            else:
                rows = []
        else:
            continue

        with open(os.path.join(db_dir, f'{table}.json'), 'w', encoding='utf-8') as f:
            json.dump([dict(r) for r in rows], f, ensure_ascii=False, indent=2, default=str)

    # 2. All 10 App Folders Backup (Includes US_FORMS_DIR + Main App Folders)
    target_dirs = {
        'uploads': current_app.config.get('UPLOAD_FOLDER'),
        'customers': current_app.config.get('CUSTOMERS_DIR'),
        'suppliers': current_app.config.get('SUPPLIERS_DIR'),
        'companies': current_app.config.get('COMPANY_DIR'),
        'items': current_app.config.get('ITEMS_DIR'),
        'transactions': current_app.config.get('TRANSACTIONS_DIR'),
        'categories': current_app.config.get('CATEGORIES_DIR'),
        'cancel_reasons': current_app.config.get('CANCELLATIONS_DIR'),
        'employees': current_app.config.get('EMPLOYEES_DIR'),
        'us_forms': current_app.config.get('US_FORMS_DIR'),
    }

    def belongs_to_company(rel_path):
        if owner_mode:
            return True
        norm = rel_path.replace('\\', '/')
        parts = norm.split('/')
        if parts[0] in (cid_str, f'company_{cid_str}', f'{cid_str}.json'):
            return True
        if any(p.startswith(f'{cid_str}_') or p == f'company_{cid_str}' for p in parts):
            return True
        return False

    prefix_label = 'OWNER_FULL' if owner_mode else f'COMPANY_{cid_str}'
    zip_path = os.path.join(temp_root, f'quickbill_US_{prefix_label}_backup_{timestamp}.zip')

    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(db_dir):
            for file in files:
                full_path = os.path.join(root, file)
                zf.write(full_path, os.path.relpath(full_path, backup_dir))

        for folder_label, folder_path in target_dirs.items():
            if folder_path and os.path.exists(folder_path):
                for root, _, files in os.walk(folder_path):
                    for file in files:
                        full_path = os.path.join(root, file)
                        rel_path = os.path.relpath(full_path, folder_path)
                        if belongs_to_company(rel_path):
                            zf.write(full_path, os.path.join('files_backup', folder_label, rel_path))

    return send_file(
        zip_path,
        as_attachment=True,
        download_name=f'quickbill_US_{prefix_label}_backup_{timestamp}.zip'
    )


# ----------------------------------------------------
# ROUTE: Restore Backup All Folders and Files From Postgres Data History Download (US App)
# ----------------------------------------------------

@us_bp.route('/restore_backup', methods=['POST'])
@login_required
def restore_us_backup():
    import os
    import json
    import shutil
    import zipfile
    import tempfile
    from datetime import date, datetime
    from flask import current_app, request, session, flash, redirect, url_for, abort
    from flask_login import current_user
    from database import db, OWNER_COMPANY_ID

    # Permission check: Owner or Manager only
    is_owner_user = bool(session.get('owner_access') or getattr(current_user, 'role', '') == 'owner')
    is_manager_user = getattr(current_user, 'role', '') in ('owner', 'manager')
    if not (is_owner_user or is_manager_user):
        abort(403)

    backup_file = request.files.get('backup_zip')
    if not backup_file or not backup_file.filename.endswith('.zip'):
        flash("Please select a valid ZIP backup file.", "danger")
        return redirect(request.referrer or url_for('us_app.index'))

    temp_root = tempfile.mkdtemp(prefix="us_restore_")
    zip_path = os.path.join(temp_root, "upload.zip")
    backup_file.save(zip_path)

    try:
        with zipfile.ZipFile(zip_path, 'r') as zf:
            zf.extractall(temp_root)

        db_dir = os.path.join(temp_root, 'database_tables')
        comp_json_path = os.path.join(db_dir, 'company.json')
        if not os.path.exists(comp_json_path):
            comp_json_path = os.path.join(db_dir, 'companies.json')

        if not os.path.exists(comp_json_path):
            flash("Backup file does not contain a valid company identifier (company.json).", "danger")
            return redirect(request.referrer or url_for('us_app.index'))

        with open(comp_json_path, 'r', encoding='utf-8') as f:
            comp_rows = json.load(f)

        if len(comp_rows) != 1:
            flash("For full safety, only a single-company backup (e.g., Company 2) can be restored via UI.", "warning")
            return redirect(request.referrer or url_for('us_app.index'))

        target_cid = int(comp_rows[0]['id'])

        # Prevent restoring Company 1 over live owner system from UI
        if target_cid == int(OWNER_COMPANY_ID):
            flash("For system safety, the main Owner company (Company 1) cannot be overwritten from the UI.", "warning")
            return redirect(request.referrer or url_for('us_app.index'))

        # Non-owners can only restore their own company
        if not is_owner_user and int(getattr(current_user, 'company_id', 0) or 0) != target_cid:
            abort(403)

        cid_str = str(target_cid)
        schema_name = 'public' if db.engine.dialect.name == 'postgresql' else None
        table_prefix = 'public.' if schema_name else ''

        # 1. Delete old child rows (invoice_item) belonging to target_cid invoices
        old_inv_ids = [
            r[0] for r in db.session.execute(
                db.text(f'SELECT id FROM {table_prefix}"invoice" WHERE company_id = :cid'),
                {'cid': target_cid}
            ).fetchall()
        ]
        if old_inv_ids:
            ids_csv = ",".join(str(int(i)) for i in old_inv_ids)
            db.session.execute(
                db.text(f'DELETE FROM {table_prefix}"invoice_item" WHERE invoice_id IN ({ids_csv})')
            )

        # 2. Delete existing rows ONLY for target_cid across all company_id tables (Main + US tables)
        for table in reversed(db.metadata.sorted_tables):
            if 'company_id' in table.c and table.name not in ('company', 'companies'):
                db.session.execute(table.delete().where(table.c.company_id == target_cid))

        # 3. Restore all tables for target_cid in safe dependency order
        for table in db.metadata.sorted_tables:
            t_file = os.path.join(db_dir, f'{table.name}.json')
            if not os.path.exists(t_file):
                continue

            with open(t_file, 'r', encoding='utf-8') as f:
                rows = json.load(f)
            if not rows:
                continue

            if table.name in ('company', 'companies'):
                db.session.execute(table.delete().where(table.c.id == target_cid))

            cleaned_rows = []
            for r in rows:
                if 'company_id' in r and int(r['company_id']) != target_cid:
                    continue
                if table.name in ('company', 'companies') and 'id' in r and int(r['id']) != target_cid:
                    continue

                row_dict = {}
                for k, v in r.items():
                    col = table.c.get(k)
                    if col is None:
                        continue
                    if v is not None:
                        py_type = getattr(col.type, 'python_type', None)
                        if py_type is date and isinstance(v, str):
                            v = date.fromisoformat(v[:10])
                        elif py_type is datetime and isinstance(v, str):
                            v = datetime.fromisoformat(v)
                    row_dict[k] = v
                cleaned_rows.append(row_dict)

            if cleaned_rows:
                db.session.execute(table.insert(), cleaned_rows)

        # 4. Reset PostgreSQL sequences so next new records won't collide on IDs
        if db.engine.dialect.name == 'postgresql':
            for table in db.metadata.sorted_tables:
                if 'id' in table.c:
                    try:
                        db.session.execute(db.text(
                            f"SELECT setval(pg_get_serial_sequence('public.\"{table.name}\"', 'id'), "
                            f"COALESCE((SELECT MAX(id) FROM public.\"{table.name}\"), 1), true)"
                        ))
                    except Exception:
                        pass

        # 5. Clean & restore physical files ONLY for target_cid across all 10 folders
        target_dirs = {
            'uploads': current_app.config.get('UPLOAD_FOLDER'),
            'customers': current_app.config.get('CUSTOMERS_DIR'),
            'suppliers': current_app.config.get('SUPPLIERS_DIR'),
            'companies': current_app.config.get('COMPANY_DIR'),
            'items': current_app.config.get('ITEMS_DIR'),
            'transactions': current_app.config.get('TRANSACTIONS_DIR'),
            'categories': current_app.config.get('CATEGORIES_DIR'),
            'cancel_reasons': current_app.config.get('CANCELLATIONS_DIR'),
            'employees': current_app.config.get('EMPLOYEES_DIR'),
            'us_forms': current_app.config.get('US_FORMS_DIR'),
        }

        def _belongs_to_target(rel_path):
            norm = rel_path.replace('\\', '/')
            parts = norm.split('/')
            if parts[0] in (cid_str, f'company_{cid_str}', f'{cid_str}.json'):
                return True
            if any(p.startswith(f'{cid_str}_') or p == f'company_{cid_str}' for p in parts):
                return True
            return False

        files_backup_root = os.path.join(temp_root, 'files_backup')
        for label, dest_base in target_dirs.items():
            src_folder = os.path.join(files_backup_root, label)
            if not dest_base or not os.path.exists(src_folder):
                continue

            if os.path.exists(dest_base):
                for root, _, files in os.walk(dest_base):
                    for file in files:
                        existing_file = os.path.join(root, file)
                        rel_existing = os.path.relpath(existing_file, dest_base)
                        if _belongs_to_target(rel_existing):
                            try:
                                os.remove(existing_file)
                            except Exception:
                                pass

            for root, _, files in os.walk(src_folder):
                for file in files:
                    src_file = os.path.join(root, file)
                    rel_path = os.path.relpath(src_file, src_folder)
                    if _belongs_to_target(rel_path):
                        dest_file = os.path.join(dest_base, rel_path)
                        os.makedirs(os.path.dirname(dest_file), exist_ok=True)
                        shutil.copy2(src_file, dest_file)

        db.session.commit()
        flash(f"Company #{target_cid} restore completed successfully! All data, invoices, and files were restored.", "success")

    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        flash(f"Error restoring backup: {e}", "danger")
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)

    return redirect(request.referrer or url_for('us_app.index'))

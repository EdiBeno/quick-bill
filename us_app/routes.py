import os
import sys
import json
import importlib
from datetime import datetime
from flask import Blueprint, render_template, request, redirect, url_for, session, jsonify, flash, send_file
from flask_login import login_required, current_user
from sqlalchemy import func
from sqlalchemy import text

from database import (
    db, Company, Employee, Customer, Payment, PaymentLink, Invoice, InvoiceItem,
    Product, Category, Supplier, SupplierPurchase, Transaction, User, OwnerUser,
    EmployeeData, HoursData, OWNER_COMPANY_ID
)
from . import us_bp
from .pdf_filler import fill_official_irs_pdf
from .models import USEmployee, USPaycheck, USContractor, USInvoice, USTransaction
from .tax_engine import (
    calculate_us_paystub,
    calculate_form_1040,
    amount_to_check_words,
    STANDARD_DEDUCTION_2026,
)

SELF_CUSTOMER_NAME_FALLBACK = "חשבונית עצמית / חברה"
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
                    for model in (USEmployee, USPaycheck, USContractor, USInvoice):
                        m.sync_sequence(model)
            _US_TABLES_READY = True
        except Exception as e:
            db.session.rollback()
            print(f"⚠️ _ensure_us_tables warning: {e}")



@us_bp.route("/clients", methods=["GET", "POST"])
@login_required
def us_clients():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    comp = db.session.get(Company, cid)
    users = User.query.filter_by(company_id=cid).order_by(User.id.asc()).all()
    return render_template("template_US/clients.html", company=ctx, company_db=comp, users=users)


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
        from datetime import timedelta
        u.access_expires_at = datetime.utcnow() + timedelta(seconds=int(duration))
    else:
        u.access_expires_at = None

    # Sync active status with Employee directory row if present
    emp = Employee.query.filter(
        Employee.company_id == cid,
        db.func.lower(db.func.trim(Employee.email)) == email
    ).first()
    if emp and hasattr(emp, "is_active"):
        emp.is_active = is_active

    db.session.commit()
    flash("User access updated successfully!", "success")
    return redirect(url_for("us_app.us_clients"))


@us_bp.route("/update_role", methods=["POST"])
@login_required
def us_update_role():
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
        emp = Employee.query.filter(
            Employee.company_id == cid,
            db.func.lower(db.func.trim(Employee.email)) == email
        ).first()
        if not emp:
            last_e = Employee.query.filter_by(company_id=cid).order_by(Employee.local_id.desc()).first()
            next_lid = (int(last_e.local_id) if (last_e and last_e.local_id) else 0) + 1
            emp = Employee(
                company_id=cid,
                local_id=next_lid,
                date=ctx["today_us"],
                employee_name=u.username or email,
                email=email,
                role="employee",
                is_active=True,
            )
            db.session.add(emp)
        else:
            emp.is_active = True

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
        return int(OWNER_COMPANY_ID)
    cid = session.get("company_id") or getattr(current_user, "company_id", None)
    return int(cid) if cid else int(OWNER_COMPANY_ID)


def _has_hebrew(val):
    return any("\u0590" <= ch <= "\u05FF" for ch in str(val or ""))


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
        "tax_year": datetime.today().year,
    }


@us_bp.route("/company", methods=["GET", "POST"])
@login_required
def us_company():
    ctx = _get_us_company_context()
    comp = db.session.get(Company, ctx["id"])

    if request.method == "POST" and comp:
        new_name = (request.form.get("name") or "").strip()
        new_ein = (request.form.get("company_id_number") or request.form.get("ein") or comp.company_id_number).strip()
        new_deduction = (request.form.get("deduction_file") or request.form.get("withholding_id") or "").strip()
        new_addr = (request.form.get("address") or "").strip()
        new_city = (request.form.get("city") or "").strip()
        new_zip = (request.form.get("postal_code") or "").strip()
        new_phone = (request.form.get("phone") or "").strip()
        new_email = (request.form.get("email") or "").strip()
        new_logo = (request.form.get("logo") or "").strip()

        comp.company_id_number = new_ein
        comp.deduction_file = new_deduction
        comp.postal_code = new_zip
        comp.phone = new_phone
        comp.email = new_email
        comp.logo = new_logo

        # Keep translations_json['en'] synchronized in English without overwriting Hebrew (translations_json['he'])
        try:
            t_dict = json.loads(comp.translations_json or "{}")
            if not isinstance(t_dict, dict):
                t_dict = {}

            # Preserve existing Hebrew values in t_dict['he'] if present on main columns
            if _has_hebrew(comp.name) or _has_hebrew(comp.address) or _has_hebrew(comp.city):
                t_dict.setdefault("he", {
                    "name": (comp.name or "").strip(),
                    "address": (comp.address or "").strip(),
                    "city": (comp.city or "").strip(),
                })
            else:
                # Pure US company (no Hebrew on main columns): update main columns too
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
            session["company_name"] = new_name
            flash("US Company details updated successfully!", "success")
        except Exception as e:
            db.session.rollback()
            flash(f"Error updating US company details: {e}", "danger")

        return redirect(url_for("us_app.us_company"))

    return render_template("template_US/company.html", company=ctx, company_db=ctx)


@us_bp.route("/clear-company-data", methods=["POST"])
@login_required
def us_clear_company_data():
    ctx = _get_us_company_context()
    comp = db.session.get(Company, ctx["id"])

    if not comp:
        flash("No active company found.", "warning")
        return redirect(url_for("us_app.us_company"))

    try:
        # Clear US-specific fields while preserving login email & company identity
        comp.company_id_number = ""
        comp.deduction_file = ""
        comp.address = ""
        comp.city = ""
        comp.postal_code = ""
        comp.phone = ""
        comp.logo = ""

        # Clear English translation block in translations_json without touching Hebrew
        try:
            t_dict = json.loads(comp.translations_json or "{}")
            if isinstance(t_dict, dict) and "en" in t_dict:
                t_dict["en"] = {"name": "", "address": "", "city": ""}
                comp.translations_json = json.dumps(t_dict, ensure_ascii=False)
        except Exception:
            pass

        db.session.commit()
        flash("US company details have been cleared.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error clearing company details: {e}", "danger")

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
        tax_rate = round(float(data.get("sales_tax_rate") or 0.0), 2)
        tax_amt = round(sub_total * (tax_rate / 100.0), 2)
        grand_total = round(sub_total + tax_amt, 2)
        status = data.get("status") or "Unpaid"

        inv_id = data.get("invoice_id")
        inv = USInvoice.query.filter_by(id=int(inv_id), company_id=ctx["id"]).first() if inv_id else None

        if not inv:
            inv = USInvoice(company_id=ctx["id"])
            db.session.add(inv)

        inv.invoice_number = (data.get("invoice_number") or f"INV-{ctx['tax_year']}-001").strip()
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

        db.session.commit()
        return redirect(url_for("us_app.us_invoice", id=inv.id, saved=1))

    inv_id = request.args.get("id")
    active_inv = USInvoice.query.filter_by(id=int(inv_id), company_id=ctx["id"]).first() if inv_id else None

    if active_inv and not getattr(active_inv, "customer_phone", ""):
        matched_c = Customer.query.filter_by(company_id=ctx["id"], customer_name=active_inv.customer_name).first()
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
        m = _get_main_module()
        self_name = getattr(m, "SELF_CUSTOMER_NAME", SELF_CUSTOMER_NAME_FALLBACK)
        lookup_field = getattr(m, "CUSTOMER_LOOKUP_FIELD", "local_id")
        lang = ctx["lang"]

        q_customers = (
            Customer.query
            .filter(Customer.company_id == ctx["id"])
            .order_by(Customer.local_id.asc(), Customer.id.asc())
            .all()
        )
        for c in q_customers:
            raw_cname = (c.customer_name or "").strip()
            if (
                not raw_cname
                or raw_cname == self_name
                or raw_cname.startswith("__")
                or "חשבונית עצמית" in raw_cname
                or raw_cname in (ctx["name"], ctx["raw_name"])
            ):
                continue

            trans_c = m.load_customer_translated(c, lang, company_id=str(ctx["id"])) if hasattr(m, "load_customer_translated") else {}
            trans_c = trans_c or {}
            c_key = c.local_id if (lookup_field == "local_id" and c.local_id is not None) else c.id

            customers_list.append({
                "key": str(c_key),
                "local_id": c_key,
                "customer_name": (trans_c.get("name") or raw_cname).strip(),
                "id_number": (c.id_number or "").strip(),
            })

    all_invoices = USInvoice.query.filter_by(company_id=ctx["id"]).order_by(USInvoice.id.desc()).all()
    return render_template(
        "template_US/invoice.html",
        company=ctx,
        inv=active_inv,
        items=items,
        saved_payments=saved_payments,
        next_num=next_num,
        default_tax_rate=default_tax_rate,
        all_invoices=all_invoices,
        customers_list=customers_list,
        saved=bool(request.args.get("saved")),
    )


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
    reason = (request.form.get("cancel_reason") or "Canceled by user").strip()
    inv.status = "Canceled"
    inv.cancel_reason = reason
    db.session.commit()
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
            "state_tax_rate": f"{state_rate_val:.2f}",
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
        payload.setdefault("box1", round(emp_ytd["taxable_wages"], 2))
        payload.setdefault("box2", round(emp_ytd["fed_tax"], 2))
        payload.setdefault("box3", round(emp_ytd["gross_wages"], 2))
        payload.setdefault("box4", round(emp_ytd["ss_tax"], 2))
        payload.setdefault("box5", round(emp_ytd["gross_wages"], 2))
        payload.setdefault("box6", round(emp_ytd["medicare_tax"], 2))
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

@us_bp.route("/customer", methods=["GET", "POST"])
@login_required
def us_customer():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])

    if request.method == "POST":
        cust_id = (request.form.get("customer_id") or "").strip()
        cust_name = (request.form.get("customer_name") or "").strip()
        id_num = (request.form.get("id_number") or "").strip()
        cust_date = (request.form.get("date") or ctx["today_us"]).strip()
        address = (request.form.get("address") or "").strip()
        city = (request.form.get("city") or "").strip()
        postal = (request.form.get("postal_code") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        email = (request.form.get("email") or "").strip()
        contract = (request.form.get("contract_status") or "contract_business").strip()
        msg = (request.form.get("message") or "").strip()

        if cust_id.isdigit():
            cust = (
                Customer.query.filter_by(local_id=int(cust_id), company_id=cid).first()
                or Customer.query.filter_by(id=int(cust_id), company_id=cid).first()
            )
            if cust:
                cust.customer_name = cust_name
                cust.id_number = id_num
                cust.date = cust_date
                cust.address = address
                cust.city = city
                cust.postal_code = postal
                cust.phone = phone
                cust.email = email
                cust.contract_status = contract
                cust.message = msg
                db.session.commit()
                flash("US Customer updated successfully!", "success")
                return redirect(url_for("us_app.us_customer", customer_id=cust.local_id or cust.id))

        last_c = Customer.query.filter_by(company_id=cid).order_by(Customer.local_id.desc()).first()
        next_lid = (int(last_c.local_id) if (last_c and last_c.local_id) else 0) + 1
        new_c = Customer(
            company_id=cid,
            local_id=next_lid,
            customer_name=cust_name,
            id_number=id_num,
            date=cust_date,
            address=address,
            city=city,
            postal_code=postal,
            phone=phone,
            email=email,
            contract_status=contract,
            message=msg,
        )
        db.session.add(new_c)
        db.session.commit()
        flash("US Customer added successfully!", "success")
        return redirect(url_for("us_app.us_customer", customer_id=next_lid))

    all_customers = Customer.query.filter_by(company_id=cid).order_by(Customer.customer_name).all()
    selected = None
    cid_arg = (request.args.get("customer_id") or "").strip()
    if cid_arg.isdigit():
        selected = (
            Customer.query.filter_by(local_id=int(cid_arg), company_id=cid).first()
            or Customer.query.filter_by(id=int(cid_arg), company_id=cid).first()
        )

    return render_template(
        "template_US/customer.html",
        company=ctx,
        customer=selected,
        all_customers=all_customers,
        input_date_us=(selected.date if (selected and selected.date) else ctx["today_us"]),
        today=datetime.today().strftime("%Y-%m-%d"),
    )

@us_bp.route("/search_customer", methods=["POST"])
@login_required
def us_search_customer():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    name = (request.form.get("search_name") or "").strip()
    all_customers = Customer.query.filter_by(company_id=cid).order_by(Customer.customer_name).all()
    selected = Customer.query.filter_by(company_id=cid, customer_name=name).first() if name else None
    return render_template(
        "template_US/customer.html",
        company=ctx,
        customer=selected,
        all_customers=all_customers,
        input_date_us=(selected.date if (selected and selected.date) else ctx["today_us"]),
        today=datetime.today().strftime("%Y-%m-%d"),
    )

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


# -----------------------------
#  US Products Manger 
# -----------------------------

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
        rec_date = (request.form.get("received_date") or datetime.today().strftime("%Y-%m-%d")).strip()
        desc = (request.form.get("description") or "").strip()
        stock_in = float(request.form.get("stock_in") or 0.0)
        stock_out = float(request.form.get("stock_out") or 0.0)
        net_qty = max(stock_in - stock_out, 0.0)

        raw_sup = (request.form.get("supplier_id") or request.form.get("vendor_id") or "").strip()
        sup_id = int(raw_sup) if raw_sup.isdigit() else None

        raw_cat = (request.form.get("category_id") or "").strip()
        cat_id = int(raw_cat) if raw_cat.isdigit() else None

        if prod_id.isdigit():
            prod = Product.query.filter_by(id=int(prod_id), company_id=cid).first()
            if prod:
                prod.sku = sku
                prod.name = name
                prod.price = price
                prod.cost_price = cost_price
                prod.income_category = income_cat
                prod.received_date = rec_date
                prod.description = desc
                prod.quantity = net_qty
                prod.supplier_id = sup_id
                if hasattr(prod, "category_id"):
                    prod.category_id = cat_id
                db.session.commit()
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
            supplier_id=sup_id,
        )
        if hasattr(new_p, "category_id"):
            new_p.category_id = cat_id
        db.session.add(new_p)
        db.session.commit()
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
    products_json = [p.to_dict() for p in products]

    return render_template(
        "template_US/products_manage.html",
        company=ctx,
        products=products,
        products_json=products_json,
        categories=categories,
        suppliers=suppliers,
        search=search,
        today=datetime.today().strftime("%Y-%m-%d"),
    )


@us_bp.route("/products/delete", methods=["POST"])
@login_required
def delete_us_selected_products():
    ctx = _get_us_company_context()
    cid = int(ctx["id"])
    selected = request.form.getlist("delete_products")
    for raw_val in selected:
        pid_str = str(raw_val).split("_")[0]
        if pid_str.isdigit():
            prod = Product.query.filter_by(id=int(pid_str), company_id=cid).first()
            if prod:
                db.session.delete(prod)
    db.session.commit()
    flash("Selected products deleted.", "success")
    return redirect(url_for("us_app.us_products_manage"))


# -----------------------------
#  US Categories
# -----------------------------

@us_bp.route("/categories", methods=["GET", "POST"])
@login_required
def us_categories():
    ctx = _get_us_company_context()
    if request.method == "POST":
        new_name = (request.form.get("new_category") or "").strip()
        if new_name:
            exists = Category.query.filter_by(company_id=ctx["id"], name=new_name).first()
            if not exists:
                db.session.add(Category(company_id=ctx["id"], name=new_name))
                db.session.commit()
                flash("Category added successfully!", "success")
        return redirect(url_for("us_app.us_categories"))

    categories = Category.query.filter_by(company_id=ctx["id"]).order_by(Category.id.desc()).all()
    return render_template("template_US/categories.html", company=ctx, categories=categories)


@us_bp.route("/categories/<int:cat_id>/delete", methods=["POST"])
@login_required
def delete_us_category(cat_id):
    ctx = _get_us_company_context()
    cat = Category.query.filter_by(id=cat_id, company_id=ctx["id"]).first_or_404()
    db.session.delete(cat)
    db.session.commit()
    flash("Category deleted.", "success")
    return redirect(url_for("us_app.us_categories"))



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

    lid = int(emp_id_raw)
    emp_obj = (
        Employee.query.filter_by(local_id=lid, company_id=cid).first()
        or Employee.query.filter_by(id=lid, company_id=cid).first()
    )
    if not emp_obj:
        return jsonify({"success": False, "message": "Employee not found."}), 404

    if not emp_name:
        emp_name = emp_obj.employee_name or ""

    import json
    payload_json = json.dumps(hours_table, ensure_ascii=False)

    # Save into your existing WorkHours table if present (same structure as Israeli payroll)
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

    # Fallback: save to USPayrollRecord / USHoursRecord if WorkHours uses different columns
    if not saved:
        try:
            from sqlalchemy import text
            db.session.execute(text("""
                CREATE TABLE IF NOT EXISTS us_saved_hours (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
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
        except Exception as e:
            db.session.rollback()
            return jsonify({"success": False, "message": f"Database error: {str(e)}"}), 500

    return jsonify({
        "success": True,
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
        tx_type = (request.form.get("tx_type") or "expense").strip().lower()
        amount = round(float(request.form.get("amount") or 0.0), 2)
        if amount > 0:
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
                tx_date=(request.form.get("tx_date") or ctx["today_us"]).strip(),
                tx_type=tx_type if tx_type in ("income", "expense") else "expense",
                category=(request.form.get("category") or "General").strip(),
                description=(request.form.get("description") or "").strip(),
                amount=amount,
                payment_method=(request.form.get("payment_method") or "ACH").strip(),
                reference=(request.form.get("reference") or "").strip(),
                source="manual",
                attachment_path=saved_filename,
            )
            db.session.add(tx)
            db.session.commit()
            flash("US transaction recorded successfully!", "success")
        return redirect(url_for("us_app.us_transactions"))

    selected_month = (request.args.get("month") or "").strip()
    selected_year = (request.args.get("year") or "").strip()
    search = (request.args.get("q") or "").strip().lower()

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
        if search and search not in (r.description or "").lower() and search not in (r.category or "").lower():
            continue
        tx_list.append(r)

    categories = Category.query.filter_by(company_id=cid).all()
    selected_year = (request.args.get("year") or str(datetime.today().year)).strip()
    years = list(range(2040, datetime.today().year - 11, -1))
    api_key_preview = (os.getenv("US_N8N_API_KEY") or os.getenv("N8N_API_KEY") or "NOT_SET_IN_ENV")

    return render_template(
        "template_US/transactions.html",
        company=ctx,
        tx_list=tx_list,
        categories=categories,
        selected_month=selected_month,
        selected_year=selected_year,
        search=search,
        years=years,
        today=datetime.today().strftime("%Y-%m-%d"),
        api_key_preview=api_key_preview,
    )


@us_bp.route("/transactions/<int:tx_id>/delete", methods=["POST"])
@login_required
def delete_us_transaction(tx_id):
    ctx = _get_us_company_context()
    tx = USTransaction.query.filter_by(id=tx_id, company_id=int(ctx["id"])).first_or_404()
    db.session.delete(tx)
    db.session.commit()
    flash("US transaction deleted.", "success")
    return redirect(url_for("us_app.us_transactions"))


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

    last_tx = USTransaction.query.filter_by(company_id=company_id).order_by(USTransaction.local_id.desc()).first()
    next_lid = (int(last_tx.local_id) if (last_tx and last_tx.local_id) else 0) + 1

    tx = USTransaction(
        company_id=company_id,
        local_id=next_lid,
        tx_date=str(data.get("date") or data.get("tx_date") or datetime.today().strftime("%m/%d/%Y")).strip(),
        tx_type=tx_type,
        category=str(data.get("category") or "Automated").strip(),
        description=str(data.get("description") or "Google / n8n Automated Entry").strip(),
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

    selected_month = (request.args.get("month") or "").strip()
    selected_year = (request.args.get("year") or "").strip()
    search = (request.args.get("q") or "").strip().lower()

    all_invoices = USInvoice.query.filter_by(company_id=cid).order_by(USInvoice.id.desc()).all()
    all_paychecks = USPaycheck.query.filter_by(company_id=cid).order_by(USPaycheck.id.desc()).all()
    all_tx = USTransaction.query.filter_by(company_id=cid).order_by(USTransaction.id.desc()).all()

    def _match_period(us_date_str):
        parts = str(us_date_str or "").strip().split("/")
        if len(parts) == 3:
            mm, _, yyyy = parts[0].zfill(2), parts[1], parts[2]
            if selected_month and mm != selected_month:
                return False
            if selected_year and yyyy != selected_year:
                return False
        return True

    filtered_invoices = []
    for inv in all_invoices:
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

        if inv.status == "Paid":
            sub = float(inv.sub_total or 0.0)
            grouped_map[cname]["total_paid"] += sub
            total_invoice_rev += sub
            total_sales_tax += float(inv.sales_tax_amount or 0.0)

            for row in inv.parsed_items:
                qty = float(row.get("qty") or 0)
                pid = str(row.get("product_id") or "").strip()
                if pid.isdigit():
                    prod = (
                        Product.query.filter_by(company_id=cid, local_id=int(pid)).first()
                        or db.session.get(Product, int(pid))
                    )
                    if prod and getattr(prod, "cost_price", None):
                        total_cogs += float(prod.cost_price) * qty

    manual_incomes_list = [t for t in all_tx if t.tx_type == "income" and _match_period(t.tx_date)]
    expenses_list = [t for t in all_tx if t.tx_type == "expense" and _match_period(t.tx_date)]
    paychecks = [p for p in all_paychecks if _match_period(p.pay_date)]

    total_manual_income = round(sum(float(t.amount or 0.0) for t in manual_incomes_list), 2)
    total_expenses = round(sum(float(t.amount or 0.0) for t in expenses_list), 2)
    total_payroll = round(sum(float(p.gross_pay or 0.0) for p in paychecks), 2)

    total_revenue = round(total_invoice_rev + total_manual_income, 2)
    total_cogs = round(total_cogs, 2)
    total_sales_tax = round(total_sales_tax, 2)
    net_profit = round(total_revenue - total_cogs - total_expenses - total_payroll, 2)

    selected_year = (request.args.get("year") or str(datetime.today().year)).strip()
    years = list(range(2040, datetime.today().year - 11, -1))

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
        total_expenses=total_expenses,
        total_payroll=total_payroll,
        total_sales_tax=total_sales_tax,
        net_profit=net_profit,
        selected_month=selected_month,
        selected_year=selected_year,
        search=search,
        years=years,
    )





@us_bp.route("/api/n8n-ingest", methods=["POST"])
def api_us_n8n_ingest():
    # Uses the exact same N8N_API_KEY (or US_N8N_API_KEY) as /api/n8n/email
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

    # 1. Upsert US Vendor / Supplier if vendor_name is provided (English only, zero translation)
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

    # 2. Update US Inventory / Products if line items exist (English only, zero translation)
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
            prod.quantity = float(prod.quantity or 0.0) + qty
            if unit_cost > 0:
                prod.cost_price = unit_cost
            prod.received_date = raw_date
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
            db.session.add(prod)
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

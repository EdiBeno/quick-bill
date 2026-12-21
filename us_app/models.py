from datetime import datetime
from database import db


class USEmployee(db.Model):
    __tablename__ = "us_employees"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, nullable=False, index=True)
    local_id = db.Column(db.Integer, nullable=True, index=True)

    # Personal & Contact Information
    title_prefix = db.Column(db.String(20), default="Mr.")
    first_name = db.Column(db.String(100), nullable=False)
    last_name = db.Column(db.String(100), nullable=False)
    ssn = db.Column(db.String(20), default="")
    marital_status = db.Column(db.String(50), default="Single")
    address = db.Column(db.String(255), default="")
    city = db.Column(db.String(100), default="")
    state = db.Column(db.String(10), default="NY")
    zip_code = db.Column(db.String(20), default="")
    city_state_zip = db.Column(db.String(150), default="")
    phone = db.Column(db.String(50), default="")
    email = db.Column(db.String(150), default="")
    hire_date = db.Column(db.String(30), default="")
    department = db.Column(db.String(100), default="")

    # Form W-4 Withholding Settings
    filing_status = db.Column(db.String(40), default="single")
    step2_multiple_jobs = db.Column(db.Boolean, default=False)
    step3_dependents_credit = db.Column(db.Float, default=0.0)
    step4a_other_income = db.Column(db.Float, default=0.0)
    step4b_deductions = db.Column(db.Float, default=0.0)
    step4c_extra_withholding = db.Column(db.Float, default=0.0)
    dependents_credit = db.Column(db.Float, default=0.0)
    extra_withholding = db.Column(db.Float, default=0.0)

    # Compensation, Overtime & Pre-Tax Benefits
    pay_type = db.Column(db.String(30), default="hourly")
    pay_rate = db.Column(db.Float, default=0.0)
    overtime_rule = db.Column(db.String(30), default="flsa_40")
    pto_accrual_rate = db.Column(db.Float, default=8.0)
    pay_frequency = db.Column(db.String(20), default="monthly")
    default_gross_pay = db.Column(db.Float, default=0.0)
    state_tax_rate = db.Column(db.Float, default=0.0)
    state_tax_rate_override = db.Column(db.Float, default=0.0)
    retirement_401k_pct = db.Column(db.Float, default=0.0)
    health_insurance_deduction = db.Column(db.Float, default=0.0)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()


class USCustomer(db.Model):
    __tablename__ = "us_customers"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, nullable=False, index=True)
    local_id = db.Column(db.Integer, nullable=True, index=True)

    customer_name = db.Column(db.String(200), nullable=False)
    id_number = db.Column(db.String(50), default="")
    date = db.Column(db.String(30), default="")
    address = db.Column(db.String(255), default="")
    city = db.Column(db.String(100), default="")
    state = db.Column(db.String(20), default="NY")
    postal_code = db.Column(db.String(20), default="")
    phone = db.Column(db.String(50), default="")
    email = db.Column(db.String(150), default="")
    contract_status = db.Column(db.String(50), default="contract_business")
    message = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class USPaycheck(db.Model):
    __tablename__ = "us_paychecks"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, nullable=False, index=True)
    local_id = db.Column(db.Integer, nullable=True, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("us_employees.id"), nullable=True)
    employee_name = db.Column(db.String(200), nullable=False)

    check_number = db.Column(db.Integer, nullable=False, default=1001)
    pay_date = db.Column(db.String(20), nullable=False)
    pay_frequency = db.Column(db.String(20), default="biweekly")
    payment_method = db.Column(db.String(30), default="Check")
    memo = db.Column(db.String(255), default="Payroll")

    # Earnings & Deductions
    gross_pay = db.Column(db.Float, default=0.0)
    pretax_401k = db.Column(db.Float, default=0.0)
    pretax_health = db.Column(db.Float, default=0.0)
    federal_withholding = db.Column(db.Float, default=0.0)
    social_security = db.Column(db.Float, default=0.0)
    medicare = db.Column(db.Float, default=0.0)
    state_tax = db.Column(db.Float, default=0.0)
    total_taxes = db.Column(db.Float, default=0.0)
    net_pay = db.Column(db.Float, default=0.0)
    net_pay_words = db.Column(db.String(300), default="")

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class USContractor(db.Model):
    __tablename__ = "us_contractors"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, nullable=False, index=True)
    local_id = db.Column(db.Integer, nullable=True, index=True)
    contractor_name = db.Column(db.String(200), nullable=False)
    tin = db.Column(db.String(30), default="")
    address = db.Column(db.String(255), default="")
    total_paid_ytd = db.Column(db.Float, default=0.0)
    federal_withheld_ytd = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class USInvoice(db.Model):
    __tablename__ = "us_invoices"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, nullable=False, index=True)
    local_id = db.Column(db.Integer, nullable=True, index=True)
    invoice_number = db.Column(db.String(50), nullable=False)
    issue_date = db.Column(db.String(20), nullable=False)
    terms = db.Column(db.String(50), default="Net 30")

    # Customer Details
    customer_name = db.Column(db.String(200), nullable=False)
    customer_address = db.Column(db.String(255), default="")
    customer_city_state_zip = db.Column(db.String(150), default="")
    customer_phone = db.Column(db.String(40), default="")
    customer_email = db.Column(db.String(120), default="")
    payments_json = db.Column(db.Text, default="[]")
    cancel_reason = db.Column(db.Text, default="")
    customer_tin = db.Column(db.String(40), default="")

    # Line Items JSON & Amounts
    items_json = db.Column(db.Text, default="[]")
    sub_total = db.Column(db.Float, default=0.0)
    sales_tax_rate = db.Column(db.Float, default=0.0)
    sales_tax_amount = db.Column(db.Float, default=0.0)
    grand_total = db.Column(db.Float, default=0.0)

    # Payment Status & Method
    status = db.Column(db.String(20), default="Unpaid")  # Paid / Unpaid / Canceled
    payment_method = db.Column(db.String(40), default="ACH")
    paid_date = db.Column(db.String(20), default="")
    notes = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class USPaymentLink(db.Model):
    __tablename__ = 'us_payment_links'

    id           = db.Column(db.Integer, primary_key=True)
    company_id   = db.Column(db.Integer, db.ForeignKey('company.id'), nullable=False)
    local_id     = db.Column(db.Integer, nullable=False) 
    
    token        = db.Column(db.String(128), unique=True, nullable=False)
    
    amount       = db.Column(db.Numeric(10, 2), nullable=False)
    description  = db.Column(db.String(255), default='')
    status       = db.Column(db.String(50), default='pending') # pending / paid / expired
    
    invoice_id   = db.Column(db.Integer, nullable=True)
    customer_id  = db.Column(db.Integer, nullable=True)
    
    expires_at   = db.Column(db.DateTime, nullable=False)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "local_id": self.local_id,
            "company_id": self.company_id,
            "token": self.token,
            "amount": float(self.amount),
            "description": self.description,
            "status": self.status,
            "expires_at": self.expires_at.strftime('%Y-%m-%d %H:%M:%S'),
            "created_at": self.created_at.strftime('%d/%m/%Y')
        }

class USTransaction(db.Model):
    __tablename__ = "us_transactions"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, nullable=False, index=True)
    local_id = db.Column(db.Integer, nullable=True, index=True)
    tx_date = db.Column(db.String(20), nullable=False)
    tx_type = db.Column(db.String(20), nullable=False)  # income / expense
    category = db.Column(db.String(80), default="General")
    description = db.Column(db.String(255), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    cost_amount = db.Column(db.Float, nullable=False, default=0.0)
    payment_method = db.Column(db.String(40), default="ACH")
    reference = db.Column(db.String(100), default="")
    source = db.Column(db.String(40), default="manual")
    attachment_path = db.Column(db.String(255), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "company_id": self.company_id,
            "local_id": self.local_id,
            "tx_date": self.tx_date or "",
            "tx_type": self.tx_type or "expense",
            "category": self.category or "General",
            "description": self.description or "",
            "amount": float(self.amount or 0.0),
            "cost_amount": float(self.cost_amount or 0.0),
            "payment_method": self.payment_method or "ACH",
            "reference": self.reference or "",
            "source": self.source or "manual",
            "attachment_path": self.attachment_path or "",
        }

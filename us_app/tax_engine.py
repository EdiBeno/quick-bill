"""
US Tax & Payroll Engine (IRS Form 1040, Form W-4, Paystub FICA & Federal Withholding)
Completely isolated from Israeli payroll calculations.
"""

STANDARD_DEDUCTION_2026 = {
    "single": 15750.0,
    "married_joint": 31500.0,
    "married_separate": 15750.0,
    "head_of_household": 23625.0,
}

# 2026 Federal Income Tax Brackets (upper_bound, rate)
FEDERAL_BRACKETS_2026 = {
    "single": [
        (12400.0, 0.10),
        (50400.0, 0.12),
        (105700.0, 0.22),
        (201775.0, 0.24),
        (256225.0, 0.32),
        (640600.0, 0.35),
        (float("inf"), 0.37),
    ],
    "married_joint": [
        (24800.0, 0.10),
        (100800.0, 0.12),
        (211400.0, 0.22),
        (403550.0, 0.24),
        (512450.0, 0.32),
        (768700.0, 0.35),
        (float("inf"), 0.37),
    ],
    "married_separate": [
        (12400.0, 0.10),
        (50400.0, 0.12),
        (105700.0, 0.22),
        (201775.0, 0.24),
        (256225.0, 0.32),
        (384350.0, 0.35),
        (float("inf"), 0.37),
    ],
    "head_of_household": [
        (17700.0, 0.10),
        (67450.0, 0.12),
        (105700.0, 0.22),
        (201750.0, 0.24),
        (256200.0, 0.32),
        (640600.0, 0.35),
        (float("inf"), 0.37),
    ],
}

SOCIAL_SECURITY_RATE = 0.062
SOCIAL_SECURITY_WAGE_CAP_2026 = 184500.0
MEDICARE_RATE = 0.0145
ADDITIONAL_MEDICARE_RATE = 0.009
ADDITIONAL_MEDICARE_THRESHOLD = 200000.0

PAY_PERIODS_PER_YEAR = {
    "weekly": 52,
    "biweekly": 26,
    "semimonthly": 24,
    "monthly": 12,
    "annual": 1,
}


def compute_federal_bracket_tax(taxable_income, filing_status="single"):
    status = filing_status if filing_status in FEDERAL_BRACKETS_2026 else "single"
    income = max(0.0, float(taxable_income or 0.0))
    tax = 0.0
    prev_limit = 0.0

    for upper_limit, rate in FEDERAL_BRACKETS_2026[status]:
        if income <= prev_limit:
            break
        taxable_in_bracket = min(income, upper_limit) - prev_limit
        tax += taxable_in_bracket * rate
        prev_limit = upper_limit

    return round(tax, 2)


def calculate_us_paystub(
    gross_pay,
    pay_frequency="biweekly",
    filing_status="single",
    step2_multiple_jobs=False,
    step3_dependents_credit=0.0,
    step4a_other_income=0.0,
    step4b_deductions=0.0,
    step4c_extra_withholding=0.0,
    state_tax_rate=0.0,
    pretax_401k=0.0,
    pretax_health=0.0,
    ytd_gross_before=0.0,
):
    gross = max(0.0, float(gross_pay or 0.0))
    periods = PAY_PERIODS_PER_YEAR.get(str(pay_frequency).lower(), 26)
    status = filing_status if filing_status in STANDARD_DEDUCTION_2026 else "single"

    # Pre-tax deductions reduce federal taxable wages (401k does NOT reduce FICA)
    fed_taxable_period = max(0.0, gross - float(pretax_401k or 0.0) - float(pretax_health or 0.0))
    fica_taxable_period = max(0.0, gross - float(pretax_health or 0.0))

    # Annualize wages per IRS Pub 15-T
    annualized_wages = (fed_taxable_period * periods) + float(step4a_other_income or 0.0)
    std_ded = STANDARD_DEDUCTION_2026[status]
    if step2_multiple_jobs:
        std_ded = std_ded / 2.0

    annual_taxable = max(0.0, annualized_wages - std_ded - float(step4b_deductions or 0.0))
    annual_tentative_tax = compute_federal_bracket_tax(annual_taxable, status)
    annual_net_fed_tax = max(0.0, annual_tentative_tax - float(step3_dependents_credit or 0.0))

    federal_withholding = round((annual_net_fed_tax / periods) + float(step4c_extra_withholding or 0.0), 2)

    # Social Security (6.2% up to annual wage base)
    ytd_before = max(0.0, float(ytd_gross_before or 0.0))
    remaining_ss_cap = max(0.0, SOCIAL_SECURITY_WAGE_CAP_2026 - ytd_before)
    ss_taxable = min(fica_taxable_period, remaining_ss_cap)
    social_security = round(ss_taxable * SOCIAL_SECURITY_RATE, 2)

    # Medicare (1.45% + 0.9% above $200k YTD)
    medicare = round(fica_taxable_period * MEDICARE_RATE, 2)
    if ytd_before + fica_taxable_period > ADDITIONAL_MEDICARE_THRESHOLD:
        over_thresh = max(0.0, (ytd_before + fica_taxable_period) - max(ytd_before, ADDITIONAL_MEDICARE_THRESHOLD))
        medicare = round(medicare + (over_thresh * ADDITIONAL_MEDICARE_RATE), 2)

    state_tax = round(fed_taxable_period * (float(state_tax_rate or 0.0) / 100.0), 2)

    total_taxes = round(federal_withholding + social_security + medicare + state_tax, 2)
    total_pretax = round(float(pretax_401k or 0.0) + float(pretax_health or 0.0), 2)
    net_pay = round(max(0.0, gross - total_pretax - total_taxes), 2)

    return {
        "gross_pay": round(gross, 2),
        "pretax_401k": round(float(pretax_401k or 0.0), 2),
        "pretax_health": round(float(pretax_health or 0.0), 2),
        "federal_withholding": federal_withholding,
        "social_security": social_security,
        "medicare": medicare,
        "state_tax": state_tax,
        "total_taxes": total_taxes,
        "net_pay": net_pay,
    }


def calculate_form_1040(
    filing_status="single",
    wages_w2=0.0,
    interest_income=0.0,
    dividend_income=0.0,
    other_income=0.0,
    itemized_deductions=0.0,
    federal_tax_withheld=0.0,
    estimated_tax_payments=0.0,
    child_tax_credit=0.0,
    tax_year=2026,
    is_self_employed_1099=False,
):
    """
    Computes IRS Form 1040 income tax, 15.3% Self-Employment tax (Schedule SE) for 1099 income,
    50% SE tax above-the-line deduction, effective tax rate, and final refund or amount owed.
    """
    yr = int(tax_year or 2026)
    status = str(filing_status or "single").strip().lower()

    wages = round(float(wages_w2 or 0.0), 2)
    interest = round(float(interest_income or 0.0), 2)
    dividends = round(float(dividend_income or 0.0), 2)
    other = round(float(other_income or 0.0), 2)
    itemized = round(float(itemized_deductions or 0.0), 2)
    withheld = round(float(federal_tax_withheld or 0.0), 2)
    est_payments = round(float(estimated_tax_payments or 0.0), 2)
    total_credits = round(float(child_tax_credit or 0.0), 2)

    total_income = round(wages + interest + dividends + other, 2)

    # 1. Self-Employment Tax (Schedule SE — 15.3%) ONLY if 1099 / Self-Employed income >= $400
    se_tax = 0.0
    se_deduction = 0.0
    if is_self_employed_1099 and other >= 400.0:
        se_taxable_base = round(other * 0.9235, 2)
        ss_wage_cap = 184500.0 if yr >= 2026 else 176100.0
        remaining_ss_cap = max(0.0, ss_wage_cap - wages)
        ss_portion = round(min(se_taxable_base, remaining_ss_cap) * 0.124, 2)
        medicare_portion = round(se_taxable_base * 0.029, 2)
        se_tax = round(ss_portion + medicare_portion, 2)
        se_deduction = round(se_tax * 0.50, 2)

    # 2. Adjusted Gross Income (Line 11a) after deducting 50% of Self-Employment Tax
    agi = round(max(0.0, total_income - se_deduction), 2)

    # 3. Standard Deduction (2025 vs 2026 IRS Inflation-Adjusted Amounts)
    std_map = (
        {"single": 16100.0, "married_joint": 32200.0, "married_separate": 16100.0, "head_of_household": 24150.0}
        if yr >= 2026
        else {"single": 15750.0, "married_joint": 31500.0, "married_separate": 15750.0, "head_of_household": 23625.0}
    )
    std_ded = std_map.get(status, std_map["single"])
    deduction_used = round(max(std_ded, itemized), 2)

    # 4. Taxable Income (Line 15)
    taxable_income = round(max(0.0, agi - deduction_used), 2)

    # 5. Progressive Federal Income Tax Brackets (Line 16)
    brackets_2026 = {
        "single": [(12400, 0.10), (50400, 0.12), (105700, 0.22), (201775, 0.24), (256225, 0.32), (640600, 0.35), (float("inf"), 0.37)],
        "married_joint": [(24800, 0.10), (100800, 0.12), (211400, 0.22), (403550, 0.24), (512450, 0.32), (768700, 0.35), (float("inf"), 0.37)],
        "married_separate": [(12400, 0.10), (50400, 0.12), (105700, 0.22), (201775, 0.24), (256225, 0.32), (384350, 0.35), (float("inf"), 0.37)],
        "head_of_household": [(17700, 0.10), (67450, 0.12), (105700, 0.22), (201750, 0.24), (256200, 0.32), (640600, 0.35), (float("inf"), 0.37)],
    }
    brackets = brackets_2026.get(status, brackets_2026["single"])

    income_tax = 0.0
    prev_limit = 0.0
    for limit, rate in brackets:
        if taxable_income > prev_limit:
            taxable_slice = min(taxable_income, limit) - prev_limit
            income_tax += taxable_slice * rate
            prev_limit = limit
        else:
            break
    income_tax = round(income_tax, 2)

    # 6. Total Tax (Line 24c = Income Tax - Credits + Self-Employment Tax)
    tax_after_credits = round(max(0.0, income_tax - total_credits), 2)
    total_tax = round(tax_after_credits + se_tax, 2)

    # 7. Total Payments (Line 33), Refund (Line 34), Amount Owed (Line 37) & Effective Rate
    total_payments = round(withheld + est_payments, 2)
    refund = round(max(0.0, total_payments - total_tax), 2)
    amount_owed = round(max(0.0, total_tax - total_payments), 2)
    effective_rate = round((total_tax / total_income) * 100.0, 2) if total_income > 0 else 0.0

    return {
        "filing_status": status,
        "wages_w2": wages,
        "interest_income": interest,
        "dividend_income": dividends,
        "other_income": other,
        "total_income": total_income,
        "se_tax": se_tax,
        "se_deduction": se_deduction,
        "se_deductible_half": se_deduction,
        "agi": agi,
        "standard_deduction": std_ded,
        "deduction_used": deduction_used,
        "taxable_income": taxable_income,
        "income_tax": income_tax,
        "total_credits": total_credits,
        "total_tax": total_tax,
        "federal_tax_withheld": withheld,
        "estimated_tax_payments": est_payments,
        "total_payments": total_payments,
        "refund": refund,
        "amount_owed": amount_owed,
        "effective_rate": effective_rate,
    }


def amount_to_check_words(amount):
    """Converts a USD float (e.g., 2645.50) into official US check wording."""
    val = round(max(0.0, float(amount or 0.0)), 2)
    dollars = int(val)
    cents = int(round((val - dollars) * 100))

    ones = [
        "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
        "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
        "Seventeen", "Eighteen", "Nineteen"
    ]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]
    scales = ["", "Thousand", "Million", "Billion"]

    def _chunk_to_words(n):
        parts = []
        if n >= 100:
            parts.append(ones[n // 100] + " Hundred")
            n %= 100
        if n >= 20:
            t = tens[n // 10]
            o = ones[n % 10]
            parts.append(f"{t}-{o}" if o else t)
        elif n > 0:
            parts.append(ones[n])
        return " ".join(parts)

    if dollars == 0:
        dollar_words = "Zero"
    else:
        chunks = []
        scale_idx = 0
        temp = dollars
        while temp > 0:
            rem = temp % 1000
            if rem > 0:
                chunk_str = _chunk_to_words(rem)
                if scales[scale_idx]:
                    chunk_str += " " + scales[scale_idx]
                chunks.append(chunk_str)
            temp //= 1000
            scale_idx += 1
        dollar_words = " ".join(reversed(chunks))

    return f"{dollar_words} and {cents:02d}/100"

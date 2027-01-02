import os
import io
import re
import base64
import shutil
import requests
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfStreamError
from pypdf.generic import BooleanObject, NameObject
try:
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.utils import ImageReader
except ImportError:
    rl_canvas = None
    ImageReader = None

SUPPORTED_IRS_FORMS = {"f1040", "fw4", "fw2", "f1099nec", "f941"}
IRS_FORM_URLS = {
    code: "/".join(["https:", "", "www.irs.gov", "pub", "irs-pdf", f"{code}.pdf"])
    for code in SUPPORTED_IRS_FORMS
}

# Maps semantic keys from our app to official IRS AcroForm field name fragments
IRS_FIELD_HINTS = {
    "f1040": {
        "first_name": ["Page1[0].f1_14[0]"],
        "last_name": ["Page1[0].f1_15[0]"],
        "ssn": ["Page1[0].f1_16[0]"],
        "address": ["Address_ReadOrder[0].f1_20[0]"],
        "city": ["Address_ReadOrder[0].f1_22[0]"],
        "state": ["Address_ReadOrder[0].f1_23[0]"],
        "zip_code": ["Address_ReadOrder[0].f1_24[0]"],
        "wages_w2": ["Page1[0].f1_47[0]"],
        "interest_income": ["Page1[0].f1_59[0]"],
        "dividend_income": ["Page1[0].f1_61[0]"],
        "other_income": ["Page1[0].f1_72[0]"],
        "total_income": ["Page1[0].f1_73[0]"],
        "agi": ["Page1[0].f1_75[0]"],
        "deduction_used": ["Page2[0].f2_02[0]"],
        "taxable_income": ["Page2[0].f2_07[0]"],
        "income_tax": ["Page2[0].f2_08[0]"],
        "total_credits": ["Page2[0].f2_11[0]"],
        "se_tax": ["Page2[0].f2_17[0]"],
        "total_tax": ["Page2[0].f2_19[0]"],
        "federal_tax_withheld": ["Line25_ReadOrder[0].f2_20[0]"],
        "estimated_tax_payments": ["Estimated_ReadOrder[0].f2_25[0]"],
        "total_payments": ["Page2[0].f2_34[0]"],
        "refund": ["Page2[0].f2_35[0]"],
        "amount_owed": ["Page2[0].f2_41[0]"],
    },
    "fw4": {
        "first_name": ["f1_01[0]", "f1_1[0]", "FirstName"],
        "last_name": ["f1_02[0]", "f1_2[0]", "LastName"],
        "address": ["f1_03[0]", "f1_3[0]", "Address"],
        "city_state_zip": ["f1_04[0]", "f1_4[0]", "CityStateZip"],
        "ssn": ["f1_05[0]", "f1_5[0]", "SSN"],
        "step3_dependents_credit": ["f1_06[0]", "f1_6[0]", "Step3"],
        "step4a_other_income": ["f1_09[0]", "f1_9[0]", "Step4a"],
        "step4b_deductions": ["f1_10[0]", "f1_10", "Step4b"],
        "step4c_extra_withholding": ["f1_11[0]", "f1_11", "Step4c"],
        "employer_name_address": ["f1_12[0]", "f1_12", "Employer"],
        "first_date_of_employment": ["f1_13[0]", "f1_13"],
        "ein": ["f1_14[0]", "f1_14", "EIN"],
    },
    "fw2": {
        "ssn": ["BoxA_ReadOrder[0].f1_01[0]", "BoxA_ReadOrder[0].f2_01[0]"],
        "ein": ["Col_Left[0].f1_02[0]", "Col_Left[0].f2_02[0]"],
        "employer_name_address": ["Col_Left[0].f1_03[0]", "Col_Left[0].f2_03[0]"],
        "first_name": ["FirstName_ReadOrder[0].f1_05[0]", "FirstName_ReadOrder[0].f2_05[0]"],
        "last_name": ["LastName_ReadOrder[0].f1_06[0]", "LastName_ReadOrder[0].f2_06[0]"],
        "employee_address": ["Col_Left[0].f1_08[0]", "Col_Left[0].f2_08[0]"],
        "box1": ["Box1_ReadOrder[0].f1_09[0]", "Box1_ReadOrder[0].f2_09[0]"],
        "box2": ["Col_Right[0].f1_10[0]", "Col_Right[0].f2_10[0]"],
        "box3": ["Box3_ReadOrder[0].f1_11[0]", "Box3_ReadOrder[0].f2_11[0]"],
        "box4": ["Col_Right[0].f1_12[0]", "Col_Right[0].f2_12[0]"],
        "box5": ["Box5_ReadOrder[0].f1_13[0]", "Box5_ReadOrder[0].f2_13[0]"],
        "box6": ["Col_Right[0].f1_14[0]", "Col_Right[0].f2_14[0]"],
        "box12": ["Line12_ReadOrder[0].f1_20[0]", "Box12_ReadOrder[0].f2_20[0]"],
        "box15_state": ["Box15_ReadOrder[0].f1_32[0]", "Box15_ReadOrder[0].f2_32[0]"],
        "box15_ein": ["Boxes15_ReadOrder[0].f1_33[0]", "Boxes15_ReadOrder[0].f2_33[0]"],
        "box16": ["Box16_ReadOrder[0].f1_36[0]", "Box16_ReadOrder[0].f2_36[0]"],
        "box17": ["Box17_ReadOrder[0].f1_38[0]", "Box17_ReadOrder[0].f2_38[0]"],
    },
    "f1099nec": {
        "payer_name_address": ["f2_01", "Payer"],
        "payer_tin": ["f2_02", "PayerTIN"],
        "recipient_tin": ["f2_03", "RecipientTIN"],
        "recipient_name": ["f2_04", "RecipientName"],
        "recipient_address": ["f2_05", "RecipientAddress"],
        "box1": ["f2_08", "Box1", "Nonemployee"],
        "box4": ["f2_09", "Box4", "FedTax"],
        "box7": ["f2_12", "Box7", "StateIncome"],
    },
    "f941": {},
}


# Maps filing status & boolean flags to IRS AcroForm Checkbox field names
IRS_CHECKBOX_HINTS = {
    "f1040": {
        "single": ["Page1[0].c1_8[0]"],
        "married_joint": ["Page1[0].c1_8[1]"],
        "married_separate": ["Page1[0].c1_8[2]"],
        "head_of_household": ["HOH-QSS_ReadOrder[0].c1_8[0]"],
    },
    "fw4": {
        "single": ["c1_1[0]", "c1_01[0]"],
        "married_separate": ["c1_1[0]", "c1_01[0]"],
        "married_joint": ["c1_1[1]", "c1_01[1]"],
        "head_of_household": ["c1_1[2]", "c1_01[2]"],
        "step2_multiple_jobs": ["c1_2[0]", "c1_02[0]"],
    },
}

# Signature & Date overlay coordinates: (page_index, sig_x, sig_y, width, height, date_x, date_y)
IRS_SIGNATURE_POSITIONS = {
    "f1040": (1, 124, 105, 160, 38, 259, 118),   # Page 2 - Signature & Date centered inside boxes
    "fw4":   (0, 130, 118, 155, 38, 435, 125),   # Page 1 - Step 5 Employee's signature
    "f941":  (1, 140, 135, 155, 38, 430, 142),   # Page 2 - Part 5 Sign Here
}


def _forms_dir():
    """Returns persistent /data/us_forms when configured in Flask, or local static/us_forms."""
    try:
        from flask import current_app
        cfg_dir = current_app.config.get("US_FORMS_DIR")
        if cfg_dir:
            os.makedirs(cfg_dir, exist_ok=True)
            return cfg_dir
    except Exception:
        pass

    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    is_render = "RENDER" in os.environ
    if is_render and os.path.exists("/data"):
        target = os.path.join("/data", "us_forms")
    else:
        target = os.path.join(base_dir, "static", "us_forms")
    os.makedirs(target, exist_ok=True)
    return target


def _is_valid_pdf_file(path):
    """Checks that file exists, is > 5KB, starts with %PDF-, and parses cleanly with PdfReader."""
    if not os.path.exists(path) or os.path.getsize(path) < 5_000:
        return False
    try:
        with open(path, "rb") as f:
            header = f.read(5)
        if header != b"%PDF-":
            return False
        PdfReader(path)
        return True
    except Exception:
        return False


def _pdf_matches_year(path, expected_year):
    """Verifies that a cached PDF actually belongs to expected_year."""
    if not expected_year or not expected_year.isdigit():
        return True
    try:
        reader = PdfReader(path)
        check_pages = reader.pages[:2]
        combined_text = "\n".join((p.extract_text() or "") for p in check_pages)
        wrong_years = [str(y) for y in range(2024, 2030) if str(y) != expected_year]
        if expected_year not in combined_text and any(wy in combined_text for wy in wrong_years):
            return False
        return True
    except Exception:
        return True


def ensure_irs_template(form_code, tax_year=None):
    """Downloads and caches the official fillable PDF from irs.gov matching the requested tax_year."""
    code = str(form_code or "").lower().strip()
    if code not in IRS_FORM_URLS:
        raise ValueError(f"Unsupported IRS form code: {code}")

    yr_str = str(tax_year or "").strip()
    cache_name = f"{code}_{yr_str}.pdf" if yr_str.isdigit() else f"{code}.pdf"

    target_dir = _forms_dir()
    local_path = os.path.join(target_dir, cache_name)

    if _is_valid_pdf_file(local_path):
        if _pdf_matches_year(local_path, yr_str):
            return local_path
        try:
            os.remove(local_path)
        except OSError:
            pass

    # Seed from bundled static/us_forms if deployed to server /data disk
    bundled_path = os.path.join(
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        "static",
        "us_forms",
        cache_name,
    )
    if bundled_path != local_path and _is_valid_pdf_file(bundled_path) and _pdf_matches_year(bundled_path, yr_str):
        shutil.copy2(bundled_path, local_path)
        return local_path

    if os.path.exists(local_path):
        try:
            os.remove(local_path)
        except OSError:
            pass

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/pdf,*/*",
    }

    # Try year-specific IRS prior/archive URLs first, then search IRS prior-year catalog, then fallback to main URL
    candidate_urls = []
    if yr_str.isdigit():
        irs_root = "/".join(["https:", "", "www.irs.gov"])
        candidate_urls.append("/".join([irs_root, "pub", "irs-prior", f"{code}--{yr_str}.pdf"]))
        try:
            search_term = code.lstrip("f")
            cat_resp = requests.get(
                f"{irs_root}/prior-year-forms-and-instructions?find={search_term}&items_per_page=200",
                headers=headers,
                timeout=15,
            )
            if cat_resp.ok:
                found_pdfs = re.findall(r'https://www\.irs\.gov/pub/irs-prior/[^"\']+\.pdf', cat_resp.text, re.I)
                for pdf_u in found_pdfs:
                    low_u = pdf_u.lower()
                    if yr_str in low_u and code in low_u and "instr" not in low_u and pdf_u not in candidate_urls:
                        candidate_urls.append(pdf_u)
        except Exception:
            pass
    candidate_urls.append(IRS_FORM_URLS[code])

    last_err = None
    for url in candidate_urls:
        try:
            resp = requests.get(url, headers=headers, timeout=25, allow_redirects=True)
            resp.raise_for_status()
            if resp.content.startswith(b"%PDF-"):
                with open(local_path, "wb") as f:
                    f.write(resp.content)
                return local_path
        except Exception as err:
            last_err = err

    raise ValueError(f"Could not download valid IRS PDF for {code} ({yr_str}): {last_err}")


def inspect_pdf_fields(form_code):
    """Returns a list of all AcroForm field names inside an official IRS PDF."""
    pdf_path = ensure_irs_template(form_code)
    reader = PdfReader(pdf_path)
    fields = reader.get_fields() or {}
    return list(fields.keys())


def _get_checkbox_on_value(reader, field_name):
    """Finds the exact PDF /On state (e.g., /1, /2, /Yes) for a checkbox widget."""
    for page in reader.pages:
        annots = page.get("/Annots") or []
        for annot_ref in annots:
            annot = annot_ref.get_object()
            parent = annot.get("/Parent")
            t_name = annot.get("/T") or (parent.get_object().get("/T") if parent else None)
            if t_name and field_name.endswith(str(t_name)):
                ap = annot.get("/AP")
                if ap and "/N" in ap:
                    for key in ap["/N"].keys():
                        if str(key) != "/Off":
                            return NameObject(str(key))
    return NameObject("/1")


def _map_f941_auto(reader, clean_values):
    """
    Auto-discovers exact AcroForm field names on Form 941 by reading each widget's
    actual PDF page coordinates (EIN boxes, Quarter checkboxes, Name/Address, Part 1 lines, and Part 2 Line 16).
    """
    f941_payload = {}
    widgets_by_page = {0: [], 1: [], 2: []}

    for p_idx in range(min(3, len(reader.pages))):
        annots = reader.pages[p_idx].get("/Annots") or []
        for annot_ref in annots:
            annot = annot_ref.get_object()
            rect = annot.get("/Rect")
            if not rect or len(rect) != 4:
                continue
            parts = []
            curr = annot
            while curr:
                t = curr.get("/T")
                if t:
                    parts.append(str(t))
                parent = curr.get("/Parent")
                curr = parent.get_object() if parent else None
            if not parts:
                continue
            full_name = ".".join(reversed(parts))
            ft = str(annot.get("/FT") or (annot.get("/Parent").get_object().get("/FT") if annot.get("/Parent") else ""))
            x0, y0, x1, y1 = float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3])
            widgets_by_page[p_idx].append({
                "name": full_name,
                "ft": ft,
                "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                "cx": (x0 + x1) / 2.0, "cy": (y0 + y1) / 2.0,
                "w": x1 - x0,
            })

    p1 = widgets_by_page[0]
    p2 = widgets_by_page[1]
    p3 = widgets_by_page[2]

    # 1. EIN on Page 1 (top-left: 2-digit box + 7-digit comb box), Page 2 (top-right), and Page 3 Voucher
    ein_digits = re.sub(r"\D", "", str(clean_values.get("ein") or ""))
    if len(ein_digits) == 9:
        p1_ein = sorted(
            [w for w in p1 if w["ft"] == "/Tx" and 700 <= w["cy"] <= 735 and w["x0"] < 395],
            key=lambda w: w["x0"],
        )
        if len(p1_ein) >= 9:
            for box, ch in zip(p1_ein[:9], ein_digits):
                f941_payload[box["name"]] = ch
        elif len(p1_ein) >= 2:
            f941_payload[p1_ein[0]["name"]] = ein_digits[:2]
            f941_payload[p1_ein[1]["name"]] = ein_digits[2:]

        p2_ein = sorted([w for w in p2 if w["ft"] == "/Tx" and w["cy"] >= 720 and w["x0"] >= 350], key=lambda w: w["x0"])
        if len(p2_ein) >= 2:
            f941_payload[p2_ein[0]["name"]] = ein_digits[:2]
            f941_payload[p2_ein[1]["name"]] = ein_digits[2:]

        p3_ein = sorted([w for w in p3 if w["ft"] == "/Tx" and 160 <= w["cy"] <= 210 and w["x0"] < 230], key=lambda w: w["x0"])
        if len(p3_ein) >= 2:
            f941_payload[p3_ein[0]["name"]] = ein_digits[:2]
            f941_payload[p3_ein[1]["name"]] = ein_digits[2:]
        elif len(p3_ein) == 1:
            f941_payload[p3_ein[0]["name"]] = f"{ein_digits[:2]}-{ein_digits[2:]}"

    # 2. Quarter checkbox (4 checkboxes on Page 1 top-right)
    q_num = str(clean_values.get("quarter") or "").strip()
    if q_num in ("1", "2", "3", "4"):
        q_cbs = sorted(
            [w for w in p1 if w["ft"] == "/Btn" and w["x0"] >= 400 and 615 <= w["cy"] <= 715],
            key=lambda w: -w["cy"],
        )
        idx = int(q_num) - 1
        if idx < len(q_cbs):
            cb_name = q_cbs[idx]["name"]
            f941_payload[cb_name] = _get_checkbox_on_value(reader, cb_name)
        p3_q_cbs = sorted(
            [w for w in p3 if w["ft"] == "/Btn" and w["x0"] < 230 and 90 <= w["cy"] <= 165],
            key=lambda w: (w["x0"] > 120, -w["cy"]),
        )
        if idx < len(p3_q_cbs):
            cb_name3 = p3_q_cbs[idx]["name"]
            f941_payload[cb_name3] = _get_checkbox_on_value(reader, cb_name3)

    # 3. Employer Name & Address on Page 1 (Name -> Street -> City / State / ZIP)
    emp_name = str(clean_values.get("employer_name") or "").strip()
    emp_addr = str(clean_values.get("address") or "").strip()
    if "," in emp_addr:
        emp_addr = emp_addr.split(",", 1)[0].strip()

    emp_city = str(clean_values.get("city") or "").strip()
    emp_state = str(clean_values.get("state") or "").strip()
    emp_zip = str(clean_values.get("zip_code") or "").strip()

    if "," in emp_city:
        c_part, s_part = [x.strip() for x in emp_city.split(",", 1)]
        emp_city = c_part
        if len(s_part) == 2:
            emp_state = s_part.upper()

    header_tx = sorted(
        [w for w in p1 if w["ft"] == "/Tx" and 545 <= w["cy"] <= 698 and w["x0"] < 395 and w["w"] >= 28],
        key=lambda w: (-round(w["cy"] / 6), w["x0"]),
    )
    if emp_name and len(header_tx) >= 1:
        f941_payload[header_tx[0]["name"]] = emp_name
        p2_name = [w for w in p2 if w["ft"] == "/Tx" and w["cy"] >= 720 and w["x0"] < 350]
        if p2_name:
            f941_payload[p2_name[0]["name"]] = emp_name
    if emp_addr and len(header_tx) >= 3:
        f941_payload[header_tx[2]["name"]] = emp_addr
    if len(header_tx) >= 6:
        if emp_city:
            f941_payload[header_tx[3]["name"]] = emp_city
        if emp_state:
            f941_payload[header_tx[4]["name"]] = emp_state
        if emp_zip:
            f941_payload[header_tx[5]["name"]] = emp_zip

    # 4. Part 1 Lines: group right-column boxes by row Y
    part1_tx = [w for w in p1 if w["ft"] == "/Tx" and 85 <= w["cy"] <= 515 and w["x0"] >= 200]
    rows_by_y = {}
    for w in part1_tx:
        row_key = round(w["cy"] / 6.0) * 6
        rows_by_y.setdefault(row_key, []).append(w)

    sorted_rows = [sorted(rows_by_y[k], key=lambda item: item["x0"]) for k in sorted(rows_by_y.keys(), reverse=True)]

    def _set_money_pair(pair_widgets, val):
        if val is None or str(val).strip() == "":
            return
        try:
            num = float(str(val).replace(",", ""))
        except ValueError:
            return
        if num <= 0 or len(pair_widgets) < 2:
            return
        whole, frac = f"{num:.2f}".split(".")
        f941_payload[pair_widgets[-2]["name"]] = whole
        f941_payload[pair_widgets[-1]["name"]] = frac

    emp_cnt = clean_values.get("emp_count")
    if emp_cnt and len(sorted_rows) >= 1 and sorted_rows[0]:
        f941_payload[sorted_rows[0][-1]["name"]] = str(emp_cnt).strip()

    two_box_rows = [r for r in sorted_rows[1:] if len(r) == 2]
    four_box_rows = [r for r in sorted_rows[1:] if len(r) == 4]

    if len(four_box_rows) >= 1:
        _set_money_pair(four_box_rows[0][0:2], clean_values.get("line5a_wages"))
        _set_money_pair(four_box_rows[0][2:4], clean_values.get("line5a_tax"))
    if len(four_box_rows) >= 3:
        _set_money_pair(four_box_rows[2][0:2], clean_values.get("line5c_wages"))
        _set_money_pair(four_box_rows[2][2:4], clean_values.get("line5c_tax"))

    line_to_idx = {
        "line2": 0,
        "line3": 1,
        "line5e": 2,
        "line6": 4,
        "line10": 8,
        "line12": 10,
        "line13": 11,
        "line14": 12,
        "line15a": 13,
    }
    for k_name, r_idx in line_to_idx.items():
        if r_idx < len(two_box_rows):
            _set_money_pair(two_box_rows[r_idx], clean_values.get(k_name))

    # 5. Page 2 Part 2 Line 16: check Box 1 if Line 12 < $2,500, otherwise Box 2 (Monthly depositor)
    try:
        line12_val = float(str(clean_values.get("line12") or 0).replace(",", ""))
    except ValueError:
        line12_val = 0.0

    part2_cbs = sorted(
        [w for w in p2 if w["ft"] == "/Btn" and 480 <= w["cy"] <= 690 and w["x0"] < 140],
        key=lambda w: -w["cy"],
    )
    if part2_cbs:
        chosen_cb = part2_cbs[0]["name"] if line12_val < 2500.0 else (part2_cbs[1]["name"] if len(part2_cbs) > 1 else part2_cbs[0]["name"])
        f941_payload[chosen_cb] = _get_checkbox_on_value(reader, chosen_cb)

    return f941_payload


def overlay_signature_on_pdf(writer, signature_source, signature_date="", page_index=1, x=145, y=148, width=140, height=38, date_x=315, date_y=156):
    """Stamps a PNG/base64 or typed signature and date onto the specified PDF page."""
    if rl_canvas is None or page_index >= len(writer.pages):
        return
    if not signature_source and not signature_date:
        return

    target_page = writer.pages[page_index]
    page_w = float(target_page.mediabox.width)
    page_h = float(target_page.mediabox.height)

    packet = io.BytesIO()
    c = rl_canvas.Canvas(packet, pagesize=(page_w, page_h))

    if signature_source:
        sig_str = str(signature_source).strip()
        img_reader = None
        if sig_str.startswith("data:image") and "," in sig_str:
            _, b64_data = sig_str.split(",", 1)
            img_reader = ImageReader(io.BytesIO(base64.b64decode(b64_data)))
        elif os.path.exists(sig_str):
            img_reader = ImageReader(sig_str)

        if img_reader:
            c.drawImage(img_reader, x, y, width=width, height=height, mask="auto")
        elif sig_str:
            c.setFont("Times-BoldItalic", 13)
            c.drawString(x, y + 10, sig_str)

    if signature_date:
        c.setFont("Helvetica-Bold", 10)
        c.drawString(date_x, date_y, str(signature_date).strip())

    c.save()
    packet.seek(0)
    overlay_reader = PdfReader(packet)
    target_page.merge_page(overlay_reader.pages[0])


def fill_official_irs_pdf(form_code, values_dict):
    """
    Injects text/numeric fields, checkboxes, and handwritten signature + date into the
    official IRS PDF template and returns a BytesIO stream ready for Flask send_file().
    """
    code = str(form_code or "").lower().strip()
    req_year = str((values_dict or {}).get("tax_year") or "").strip()
    pdf_path = ensure_irs_template(code, tax_year=req_year)

    try:
        reader = PdfReader(pdf_path)
    except PdfStreamError:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
        pdf_path = ensure_irs_template(code, tax_year=req_year)
        reader = PdfReader(pdf_path)

    writer = PdfWriter()
    writer.append(reader)

    # Ensure PDF viewers render updated form values immediately
    if "/AcroForm" in writer._root_object:
        writer._root_object["/AcroForm"].update({
            NameObject("/NeedAppearances"): BooleanObject(True)
        })

    # Split city_state_zip (e.g., "Miami, FL 33339") into separate city, state, and zip_code fields
    clean_values = dict(values_dict or {})
    csz = str(clean_values.get("city_state_zip") or "").strip()
    if csz and not clean_values.get("city"):
        m = re.match(r"^(.*?),\s*([A-Za-z]{2})\s+(\d{5}(?:-\d{4})?)$", csz)
        if m:
            clean_values["city"] = m.group(1).strip()
            clean_values["state"] = m.group(2).upper()
            clean_values["zip_code"] = m.group(3).strip()
        else:
            clean_values["city"] = csz

    # Strip dashes/spaces from 9-digit SSN comb fields so all 9 digits fit in IRS boxes
    for ssn_key in ("ssn", "recipient_tin"):
        if clean_values.get(ssn_key):
            digits_only = re.sub(r"\D", "", str(clean_values[ssn_key]))
            if len(digits_only) == 9:
                clean_values[ssn_key] = digits_only

    all_pdf_fields = list((reader.get_fields() or {}).keys())
    hints = IRS_FIELD_HINTS.get(code, {})
    mapped_payload = {}

    if code == "f941":
        # Auto-compute Line 6 & Line 10 if not explicitly passed
        try:
            l3 = float(str(clean_values.get("line3") or 0).replace(",", ""))
            l5e = float(str(clean_values.get("line5e") or 0).replace(",", ""))
            if l3 + l5e > 0:
                clean_values.setdefault("line6", round(l3 + l5e, 2))
                clean_values.setdefault("line10", round(l3 + l5e, 2))
        except ValueError:
            pass
        mapped_payload.update(_map_f941_auto(reader, clean_values))
    else:
        # 1. Map text & numeric fields
        for logical_key, raw_val in clean_values.items():
            if logical_key in ("signature_data", "signature_date", "filing_status", "step2_multiple_jobs"):
                continue
            if raw_val is None or str(raw_val).strip() == "":
                continue
            if isinstance(raw_val, (int, float)) and float(raw_val) == 0.0:
                continue
            val_str = f"{raw_val:,.2f}" if isinstance(raw_val, float) else str(raw_val).strip()

            if logical_key in all_pdf_fields:
                mapped_payload[logical_key] = val_str
                continue

            for fragment in hints.get(logical_key, []):
                matched_list = [f for f in all_pdf_fields if f.lower().endswith(fragment.lower())]
                for m_field in matched_list:
                    mapped_payload[m_field] = val_str

        # 2. Map Checkboxes (Filing Status & Step 2 Multiple Jobs)
        cb_hints = IRS_CHECKBOX_HINTS.get(code, {})
        filing_status = str(clean_values.get("filing_status") or "").strip().lower()
        if filing_status in cb_hints:
            for fragment in cb_hints[filing_status]:
                matched_cb = next((f for f in all_pdf_fields if f.lower().endswith(fragment.lower())), None)
                if matched_cb:
                    mapped_payload[matched_cb] = _get_checkbox_on_value(reader, matched_cb)
                    break

        if code == "fw4" and clean_values.get("step2_multiple_jobs"):
            for fragment in cb_hints.get("step2_multiple_jobs", []):
                matched_cb = next((f for f in all_pdf_fields if f.lower().endswith(fragment.lower())), None)
                if matched_cb:
                    mapped_payload[matched_cb] = _get_checkbox_on_value(reader, matched_cb)
                    break

    if mapped_payload:
        for page in writer.pages:
            writer.update_page_form_field_values(page, mapped_payload, auto_regenerate=False)

    # 3. Overlay handwritten signature & US-formatted date (MM/DD/YYYY) for signed forms (1040, W-4, 941)
    sig_data = clean_values.get("signature_data")
    sig_date = str(clean_values.get("signature_date") or "").strip()

    if len(sig_date) == 10 and sig_date[4] == "-" and sig_date[7] == "-":
        yyyy, mm, dd = sig_date.split("-")
        sig_date = f"{mm}/{dd}/{yyyy}"

    if (sig_data or sig_date) and code in IRS_SIGNATURE_POSITIONS:
        p_idx, sx, sy, sw, sh, dx, dy = IRS_SIGNATURE_POSITIONS[code]
        overlay_signature_on_pdf(
            writer,
            sig_data,
            signature_date=sig_date,
            page_index=p_idx,
            x=sx,
            y=sy,
            width=sw,
            height=sh,
            date_x=dx,
            date_y=dy,
        )

    out_stream = io.BytesIO()
    writer.write(out_stream)
    out_stream.seek(0)
    return out_stream

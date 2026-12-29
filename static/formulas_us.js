// ============================================================================
// US PAYROLL & TIMESHEET ENGINE (static/formulas_us.js)
// 100% US FLSA, IRS W-4, FICA (Social Security & Medicare), State Tax & 401(k)
// ============================================================================

// === PART 1: Loop Guards, Time Formatter & US Federal Holidays ===
let _isFetchingUSDetails = false;
let _lastFetchedUSKey = '';
let _isFetchingUSHours = false;
let _lastFetchedHoursKey = '';

function formatTime(input) {
  let value = input.value.replace(/\D/g, '');
  let hours, minutes;

  if (value.length === 3) {
    hours = parseInt(value.slice(0, 1), 10);
    minutes = parseInt(value.slice(1), 10);
  } else if (value.length === 4) {
    hours = parseInt(value.slice(0, 2), 10);
    minutes = parseInt(value.slice(2), 10);
  } else {
    input.value = value;
    return;
  }

  if (hours >= 0 && hours <= 23 && minutes >= 0 && minutes <= 59) {
    input.value = hours + ':' + minutes.toString().padStart(2, '0');
  } else {
    input.value = value;
  }
}

function parseUSDate(str) {
  if (!str) return null;
  const parts = str.split('/').map(Number);
  if (parts.length !== 3 || parts.some(isNaN)) return null;
  const [month, day, year] = parts;
  return new Date(year, month - 1, day);
}

function getWeekStart(date) {
  const d = new Date(date.getFullYear(), date.getMonth(), date.getDate());
  d.setDate(d.getDate() - d.getDay()); // Sunday start (US Standard Workweek)
  return d;
}

function formatDateUS(date) {
  const mm = String(date.getMonth() + 1).padStart(2, '0');
  const dd = String(date.getDate()).padStart(2, '0');
  const yyyy = date.getFullYear();
  return `${mm}/${dd}/${yyyy}`;
}

function isHoliday(dateStr) {
  const usFederalHolidays = [
    // 2025
    '01/01/2025', '01/20/2025', '02/17/2025', '05/26/2025', '06/19/2025',
    '07/04/2025', '09/01/2025', '10/13/2025', '11/11/2025', '11/27/2025', '12/25/2025',
    // 2026
    '01/01/2026', '01/19/2026', '02/16/2026', '05/25/2026', '06/19/2026',
    '07/03/2026', '07/04/2026', '09/07/2026', '10/12/2026', '11/11/2026', '11/26/2026', '12/25/2026',
    // 2027
    '01/01/2027', '01/18/2027', '02/15/2027', '05/31/2027', '06/18/2027', '06/19/2027',
    '07/04/2027', '07/05/2027', '09/06/2027', '10/11/2027', '11/11/2027', '11/25/2027', '12/24/2027', '12/25/2027',
    // 2028
    '01/01/2028', '01/17/2028', '02/21/2028', '05/29/2028', '06/19/2028',
    '07/04/2028', '09/04/2028', '10/09/2028', '11/10/2028', '11/11/2028', '11/23/2028', '12/25/2028'
  ];
  const formatted = dateStr.split('/').map(p => p.padStart(2, '0')).join('/');
  return usFederalHolidays.includes(formatted) ? 'Holiday' : '';
}

function parseUSNumber(val) {
  if (val === null || val === undefined || val === '') return 0;
  return parseFloat(String(val).replace(/[^0-9.-]+/g, '').trim()) || 0;
}

function formatUSD(val) {
  const num = Number(val) || 0;
  return num.toLocaleString('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  });
}

// === PART 2: Build 25-Column US Timesheet Table (updateDays) ===
function updateDays() {
  const monthEl = document.getElementById('employeeMonth');
  const yearEl = document.getElementById('employeeYear');
  const tableBody = document.getElementById('table-body');
  if (!monthEl || !yearEl || !tableBody) return;

  const month = String(monthEl.value).padStart(2, '0');
  const year = String(yearEl.value);

  tableBody.innerHTML = '';

  const daysInMonth = new Date(Number(year), Number(month), 0).getDate();
  for (let day = 1; day <= daysInMonth; day++) {
    const dateStr = `${month}/${String(day).padStart(2, '0')}/${year}`;
    const dayObj = new Date(Number(year), Number(month) - 1, day);
    const dayName = dayObj.toLocaleDateString('en-US', { weekday: 'long' });
    const weekendFlag = (dayObj.getDay() === 0 || dayObj.getDay() === 6) ? 'Weekend' : '';
    const holidayFlag = isHoliday(dateStr);

    const row = document.createElement('tr');
    row.classList.add('small-row', 'row-height');
    row.innerHTML = `
      <td data-section="daily" style="font-weight: bold; width: 2.5cm; height: 0.4cm; white-space: nowrap; text-align: center;">${dayName}</td>
      <td data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;">${dateStr}</td>
      <td data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;">${weekendFlag}</td>
      <td data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;">${holidayFlag}</td>
      <td><input type="text" class="start-time time-input" maxlength="5" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; font-size: 14px; text-align: center;"></td>
      <td><input type="text" class="end-time time-input" maxlength="5" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; font-size: 14px; text-align: center;"></td>
      <td><input type="text" class="hours-calculated" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; font-size: 14px; text-align: center;" readonly></td>
      <td><input type="text" class="hours-calculated-regular-day" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;" readonly></td>
      <td><input type="text" class="total-extra-hours-regular-day" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;" readonly></td>
      <td><input type="text" class="overtime-150-day" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;" readonly></td>
      <td><input type="text" class="doubletime-200-day" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;" readonly></td>
      <td></td>
      <td></td>
      <td></td>
      <td></td>
      <td><input type="text" class="sick-day" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;"></td>
      <td><input type="text" class="day-off" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;"></td>
      <td><input type="text" class="food-break" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;" readonly></td>
      <td><input type="text" class="final-totals-hours" data-section="daily" style="font-weight: bold; width: 2.5cm; height: 0.4cm; text-align: center;" readonly></td>
      <td></td>
      <td></td>
      <td></td>
      <td><input type="text" class="work-day" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;" readonly></td>
      <td><input type="text" class="missing-work-day" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;" readonly></td>
      <td><input type="text" class="advance-payment" data-section="daily" style="font-weight: bold; width: 2.0cm; height: 0.4cm; text-align: center;"></td>
    `;

    row.style.backgroundColor = holidayFlag ? 'lightgreen' : (weekendFlag ? 'lightblue' : 'white');
    tableBody.appendChild(row);
  }

  // Row N-1: Monthly Hours Totals (25 cells)
  const monthlyRow = document.createElement('tr');
  monthlyRow.classList.add('small-row');
  monthlyRow.innerHTML = `
    <td data-section="monthly" style="font-weight: bold; text-align: left; width: 2.5cm; white-space: nowrap;">Total Hours</td>
    ${Array(5).fill('<td><input type="text" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>').join('')}
    <td><input type="text" class="hours-calculated-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="hours-calculated-regular-day-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="total-extra-hours-regular-day-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="overtime-150-day-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="doubletime-200-day-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td></td>
    <td></td>
    <td></td>
    <td></td>
    <td><input type="text" class="sick-day-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="day-off-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="food-break-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="final-totals-hours-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.5cm;" readonly></td>
    <td></td>
    <td></td>
    <td></td>
    <td><input type="text" class="work-day-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="missing-work-day-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="advance-payment-monthly" data-section="monthly" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
  `;
  tableBody.appendChild(monthlyRow);

  // Row N: Paid Totals ($) (25 cells)
  const paidRow = document.createElement('tr');
  paidRow.classList.add('small-row');
  paidRow.innerHTML = `
    <td data-section="paid" style="font-weight: bold; text-align: left; width: 2.5cm; white-space: nowrap;">Total Pay ($)</td>
    ${Array(5).fill('<td><input type="text" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>').join('')}
    <td><input type="text" class="hours-calculated-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="hours-calculated-regular-day-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="total-extra-hours-regular-day-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="overtime-150-day-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="doubletime-200-day-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td></td>
    <td></td>
    <td></td>
    <td></td>
    <td><input type="text" class="sick-day-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="day-off-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="food-break-unpaid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="final-totals-hours-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.5cm;" readonly></td>
    <td></td>
    <td></td>
    <td></td>
    <td><input type="text" class="final-totals-lunch-value-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="final-total-extra-hours-weekend-monthly" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
    <td><input type="text" class="advance-payment-paid" data-section="paid" style="font-weight: bold; text-align: center; width: 2.0cm;" readonly></td>
  `;
  tableBody.appendChild(paidRow);

  [monthlyRow, paidRow].forEach(r =>
    r.querySelectorAll('td').forEach((td, i) =>
      td.style.setProperty('background-color', i === 0 ? 'lightblue' : 'lightgreen', 'important')
    )
  );
}

// === PART 3: US FLSA Daily & Weekly Hours Calculation + 40h Warning ===
function calculateTimeDifference(startTime, endTime) {
  if (!startTime || !endTime || !startTime.includes(':') || !endTime.includes(':')) return 0;
  const [startH, startM] = startTime.split(':').map(Number);
  const [endH, endM] = endTime.split(':').map(Number);
  if ([startH, startM, endH, endM].some(isNaN)) return 0;

  let diff = (endH * 60 + endM) - (startH * 60 + startM);
  if (diff < 0) diff += 1440; // Overnight shift
  return diff / 60;
}

function getDailyRows() {
  const rows = Array.from(document.querySelectorAll('#table-body tr'));
  return rows.length >= 2 ? rows.slice(0, rows.length - 2) : rows;
}

function recalculateAllRows() {
  const dailyRows = getDailyRows();
  const empData = JSON.parse(sessionStorage.getItem('employee_data_full') || '{}');
  const otRule = empData.overtime_rule || 'flsa_40'; // 'flsa_40' or 'ca_daily'

  // Track cumulative regular hours per Sunday-Saturday workweek for 40.00h FLSA threshold
  const weeklyRegAccum = {};

  dailyRows.forEach(row => {
    const dateStr = row.cells[1]?.textContent.trim() || '';
    const startVal = row.querySelector('.start-time')?.value.trim() || '';
    const endVal = row.querySelector('.end-time')?.value.trim() || '';
    const sickVal = row.querySelector('.sick-day')?.value.trim() || '';
    const vacVal = row.querySelector('.day-off')?.value.trim() || '';

    const calcCell = row.querySelector('.hours-calculated');
    const regCell = row.querySelector('.hours-calculated-regular-day');
    const extraTotCell = row.querySelector('.total-extra-hours-regular-day');
    const ot150Cell = row.querySelector('.overtime-150-day');
    const dt200Cell = row.querySelector('.doubletime-200-day');
    const breakCell = row.querySelector('.food-break');
    const finalCell = row.querySelector('.final-totals-hours');
    const workDayCell = row.querySelector('.work-day');
    const missingCell = row.querySelector('.missing-work-day');

    // Paid Sick / PTO or Vacation day = 8.00 Regular Hours (no OT)
    if (sickVal !== '' || vacVal !== '') {
      const ptoHrs = (parseFloat(sickVal || vacVal) || 1) * 8;
      if (calcCell) calcCell.value = ptoHrs.toFixed(2);
      if (regCell) regCell.value = ptoHrs.toFixed(2);
      if (extraTotCell) extraTotCell.value = '';
      if (ot150Cell) ot150Cell.value = '';
      if (dt200Cell) dt200Cell.value = '';
      if (breakCell) breakCell.value = '';
      if (finalCell) finalCell.value = ptoHrs.toFixed(2);
      if (workDayCell) workDayCell.value = '1.00';
      if (missingCell) missingCell.value = ptoHrs.toFixed(2);
      return;
    }

    if (!startVal || !endVal) {
      [calcCell, regCell, extraTotCell, ot150Cell, dt200Cell, breakCell, finalCell, missingCell].forEach(c => {
        if (c) c.value = '';
      });
      if (workDayCell) workDayCell.value = '0.00';
      return;
    }

    const rawHrs = calculateTimeDifference(startVal, endVal);
    if (calcCell) calcCell.value = rawHrs > 0 ? rawHrs.toFixed(2) : '';

    // US Standard Unpaid Meal Break: 30 min (0.50h) if shift > 6 hours
    const unpaidBreak = rawHrs > 6 ? 0.5 : 0;
    if (breakCell) breakCell.value = unpaidBreak > 0 ? unpaidBreak.toFixed(2) : '';

    const netWorked = Math.max(0, rawHrs - unpaidBreak);
    if (finalCell) finalCell.value = netWorked > 0 ? netWorked.toFixed(2) : '';
    if (workDayCell) workDayCell.value = netWorked > 0 ? '1.00' : '0.00';

    let regHrs = 0;
    let ot150Hrs = 0;
    let dt200Hrs = 0;

    if (otRule === 'ca_daily') {
      // California Daily Overtime: >12h = 2.0x, 8h..12h = 1.5x, <=8h = 1.0x
      dt200Hrs = Math.max(0, netWorked - 12);
      ot150Hrs = Math.max(0, Math.min(netWorked, 12) - 8);
      regHrs = Math.min(netWorked, 8);
    } else {
      // Federal FLSA Weekly Overtime: First 40.00 hrs in Sun-Sat week = 1.0x, above 40.00 = 1.5x
      const dObj = parseUSDate(dateStr);
      const wkKey = dObj ? formatDateUS(getWeekStart(dObj)) : 'default';
      const usedBefore = weeklyRegAccum[wkKey] || 0;
      const remainingRegCap = Math.max(0, 40 - usedBefore);

      regHrs = Math.min(netWorked, remainingRegCap);
      ot150Hrs = Math.max(0, netWorked - regHrs);
      weeklyRegAccum[wkKey] = usedBefore + regHrs;
    }

    const totalExtra = ot150Hrs + dt200Hrs;
    if (regCell) regCell.value = regHrs > 0 ? regHrs.toFixed(2) : '';
    if (extraTotCell) extraTotCell.value = totalExtra > 0 ? totalExtra.toFixed(2) : '';
    if (ot150Cell) ot150Cell.value = ot150Hrs > 0 ? ot150Hrs.toFixed(2) : '';
    if (dt200Cell) dt200Cell.value = dt200Hrs > 0 ? dt200Hrs.toFixed(2) : '';
    if (missingCell) missingCell.value = regHrs > 0 ? regHrs.toFixed(2) : '';
  });

  if (typeof updateMonthlyAndPaidTotals === 'function') updateMonthlyAndPaidTotals();
  if (typeof validateAndCalculateForm === 'function') validateAndCalculateForm();
  if (typeof checkWeeklyHours === 'function') checkWeeklyHours();
}

function updateHours() {
  recalculateAllRows();
}

function calculateHours() {
  recalculateAllRows();
}

let _lastWeeklyTotals = {};

function checkWeeklyHours() {
  const dailyRows = getDailyRows();
  const weeklyTotals = {};

  dailyRows.forEach(row => {
    const dateStr = row.cells[1]?.textContent.trim();
    const finalCell = row.querySelector('.final-totals-hours');
    if (!dateStr || !finalCell || !finalCell.value) return;

    const dObj = parseUSDate(dateStr);
    if (!dObj) return;
    const wkKey = formatDateUS(getWeekStart(dObj));
    const hrs = parseFloat(finalCell.value) || 0;
    weeklyTotals[wkKey] = (weeklyTotals[wkKey] || 0) + hrs;
  });

  const container = document.getElementById('weekly-warning');
  if (!container) return;

  container.querySelectorAll('.warning-line[data-week]').forEach(line => {
    const wk = line.getAttribute('data-week');
    if (!weeklyTotals[wk] || weeklyTotals[wk] <= 40) {
      clearTimeout(line._autoHideTimer);
      line.remove();
    }
  });

  Object.entries(weeklyTotals).slice(0, 4).forEach(([weekStart, total]) => {
    const rounded = Number(total.toFixed(2));
    const prevRounded = _lastWeeklyTotals[weekStart];

    if (rounded > 40 && rounded !== prevRounded) {
      const existing = container.querySelector(`.warning-line[data-week="${weekStart}"]`);
      if (existing) {
        clearTimeout(existing._autoHideTimer);
        existing.remove();
      }

      const line = document.createElement('div');
      line.className = 'warning-line';
      line.setAttribute('data-week', weekStart);

      const text = document.createElement('span');
      text.textContent = `⚠️ Week starting ${weekStart} has ${rounded.toFixed(2)} hrs — exceeds 40.00 hrs (1.5x FLSA Overtime applies)!`;

      const closeLine = () => {
        clearTimeout(line._autoHideTimer);
        line.remove();
        if (container.children.length === 0) container.style.display = 'none';
      };

      const confirmBtn = document.createElement('button');
      confirmBtn.type = 'button';
      confirmBtn.textContent = 'OK';
      confirmBtn.className = 'confirm-button';
      confirmBtn.onclick = closeLine;

      line.appendChild(text);
      line.appendChild(confirmBtn);
      container.appendChild(line);
      container.style.display = 'flex';

      line._autoHideTimer = setTimeout(closeLine, 3000);
    }
  });

  _lastWeeklyTotals = {};
  Object.entries(weeklyTotals).forEach(([wk, tot]) => {
    _lastWeeklyTotals[wk] = Number(tot.toFixed(2));
  });

  if (container.children.length === 0) container.style.display = 'none';
}


// === PART 4: Monthly Hours & Paid Totals ($) Calculation ===
function sumColumn(selector) {
  let total = 0;
  getDailyRows().forEach(row => {
    const el = row.querySelector(selector);
    if (el && el.value) {
      total += parseUSNumber(el.value);
    }
  });
  return total;
}

function setCellValue(selector, val, forceZero = false) {
  const el = document.querySelector(selector);
  if (!el) return;
  if (!forceZero && (!val || Math.abs(val) < 0.0001)) {
    el.value = '';
  } else {
    el.value = Number(val || 0).toFixed(2);
  }
}

function updateMonthlyAndPaidTotals() {
  const hourlyRate = parseUSNumber(document.getElementById('hourly_rate')?.value);

  const totRawHrs = sumColumn('.hours-calculated');
  const totRegHrs = sumColumn('.hours-calculated-regular-day');
  const totExtraHrs = sumColumn('.total-extra-hours-regular-day');
  const totOt150Hrs = sumColumn('.overtime-150-day');
  const totDt200Hrs = sumColumn('.doubletime-200-day');
  const totSickDays = sumColumn('.sick-day');
  const totVacDays = sumColumn('.day-off');
  const totBreakHrs = sumColumn('.food-break');
  const totFinalHrs = sumColumn('.final-totals-hours');
  const totWorkDays = sumColumn('.work-day');
  const totAdvPay = sumColumn('.advance-payment');

  // Populate Row N-1: Total Hours
  setCellValue('.hours-calculated-monthly', totRawHrs);
  setCellValue('.hours-calculated-regular-day-monthly', totRegHrs);
  setCellValue('.total-extra-hours-regular-day-monthly', totExtraHrs);
  setCellValue('.overtime-150-day-monthly', totOt150Hrs);
  setCellValue('.doubletime-200-day-monthly', totDt200Hrs);
  setCellValue('.sick-day-monthly', totSickDays);
  setCellValue('.day-off-monthly', totVacDays);
  setCellValue('.food-break-monthly', totBreakHrs);
  setCellValue('.final-totals-hours-monthly', totFinalHrs);
  setCellValue('.work-day-monthly', totWorkDays);
  setCellValue('.missing-work-day-monthly', totRegHrs);
  setCellValue('.advance-payment-monthly', totAdvPay);

  // Calculate Pay ($) per category (US FLSA Rates: 1.0x Regular, 1.5x OT, 2.0x Double-Time)
  const regPay = totRegHrs * hourlyRate;
  const ot150Pay = totOt150Hrs * hourlyRate * 1.5;
  const dt200Pay = totDt200Hrs * hourlyRate * 2.0;
  const sickPay = totSickDays * 8 * hourlyRate;
  const vacPay = totVacDays * 8 * hourlyRate;
  const totalGrossHoursPay = regPay + ot150Pay + dt200Pay;

  // Populate Row N: Total Pay ($)
  setCellValue('.hours-calculated-regular-day-paid', regPay, true);
  setCellValue('.overtime-150-day-paid', ot150Pay);
  setCellValue('.doubletime-200-day-paid', dt200Pay);
  setCellValue('.total-extra-hours-regular-day-paid', ot150Pay + dt200Pay);
  setCellValue('.sick-day-paid', sickPay);
  setCellValue('.day-off-paid', vacPay);
  setCellValue('.final-totals-hours-paid', totalGrossHoursPay, true);
  setCellValue('.advance-payment-paid', totAdvPay);
}

// === PART 5: 100% US IRS Federal, FICA (Social Security & Medicare), State Tax & 401(k) ===

// 2026 US State Income Tax Effective Rates (0% for No-Income-Tax States)
const US_STATE_TAX_RATES = {
  AK: 0.000, FL: 0.000, NV: 0.000, NH: 0.000, SD: 0.000, TN: 0.000, TX: 0.000, WA: 0.000, WY: 0.000,
  AL: 0.045, AZ: 0.025, AR: 0.039, CA: 0.065, CO: 0.044, CT: 0.050, DE: 0.052, GA: 0.0519, HI: 0.065,
  ID: 0.05695, IL: 0.0495, IN: 0.030, IA: 0.038, KS: 0.052, KY: 0.040, LA: 0.030, ME: 0.058, MD: 0.0475,
  MA: 0.050, MI: 0.0425, MN: 0.068, MS: 0.044, MO: 0.047, MT: 0.055, NE: 0.052, NJ: 0.055, NM: 0.049,
  NY: 0.0585, NC: 0.0425, ND: 0.0195, OH: 0.035, OK: 0.0475, OR: 0.075, PA: 0.0307, RI: 0.0475,
  SC: 0.060, UT: 0.0455, VT: 0.060, VA: 0.050, WV: 0.0482, WI: 0.053, DC: 0.065
};

// 2026 Annualized IRS Federal Tax Brackets & Standard Deductions (IRS Pub. 15-T)
function computeAnnualFederalTaxIRS(annualTaxableWages, filingStatus) {
  if (annualTaxableWages <= 0) return 0;

  let brackets;
  if (filingStatus === 'married_joint') {
    brackets = [
      { upTo: 24800, rate: 0.10 },
      { upTo: 100800, rate: 0.12 },
      { upTo: 211400, rate: 0.22 },
      { upTo: 403550, rate: 0.24 },
      { upTo: 512450, rate: 0.32 },
      { upTo: 768700, rate: 0.35 },
      { upTo: Infinity, rate: 0.37 }
    ];
  } else if (filingStatus === 'head_of_household') {
    brackets = [
      { upTo: 17700, rate: 0.10 },
      { upTo: 67450, rate: 0.12 },
      { upTo: 105700, rate: 0.22 },
      { upTo: 201750, rate: 0.24 },
      { upTo: 256200, rate: 0.32 },
      { upTo: 640600, rate: 0.35 },
      { upTo: Infinity, rate: 0.37 }
    ];
  } else {
    // Single or Married Filing Separately
    brackets = [
      { upTo: 12400, rate: 0.10 },
      { upTo: 50400, rate: 0.12 },
      { upTo: 105700, rate: 0.22 },
      { upTo: 201775, rate: 0.24 },
      { upTo: 256225, rate: 0.32 },
      { upTo: 640600, rate: 0.35 },
      { upTo: Infinity, rate: 0.37 }
    ];
  }

  let tax = 0;
  let prev = 0;
  for (const b of brackets) {
    const slice = Math.min(annualTaxableWages, b.upTo) - prev;
    if (slice > 0) tax += slice * b.rate;
    prev = b.upTo;
    if (annualTaxableWages <= b.upTo) break;
  }
  return tax;
}

function getEffectiveFederalBracketPct(annualTaxableWages, filingStatus) {
  if (annualTaxableWages <= 0) return '0.00%';
  if (filingStatus === 'married_joint') {
    if (annualTaxableWages <= 24800) return '10.00%';
    if (annualTaxableWages <= 100800) return '12.00%';
    if (annualTaxableWages <= 211400) return '22.00%';
    if (annualTaxableWages <= 403550) return '24.00%';
    if (annualTaxableWages <= 512450) return '32.00%';
    if (annualTaxableWages <= 768700) return '35.00%';
    return '37.00%';
  }
  if (annualTaxableWages <= 12400) return '10.00%';
  if (annualTaxableWages <= 50400) return '12.00%';
  if (annualTaxableWages <= 105700) return '22.00%';
  if (annualTaxableWages <= 201775) return '24.00%';
  if (annualTaxableWages <= 256225) return '32.00%';
  if (annualTaxableWages <= 640600) return '35.00%';
  return '37.00%';
}

// === PART 6: Full US Payroll & IRS Tax Calculation Engine (validateAndCalculateForm) ===
function setVal(id, numVal) {
  const el = document.getElementById(id);
  if (!el) return;
  const formatted = formatUSD(numVal);
  el.value = formatted;
  el.dataset.rawValue = Number(numVal || 0).toFixed(2);
}

function validateAndCalculateForm() {
  const empData = JSON.parse(sessionStorage.getItem('employee_data_full') || '{}');
  const contractStatus = (document.getElementById('contract_status')?.value || empData.contract_status || 'contract_personal').trim();
  const is1099 = (contractStatus === 'contract_employment' || contractStatus === '1099');

  // 1. Pull Hours & Pay Totals from Timesheet
  const regHours = sumColumn('.hours-calculated-regular-day');
  const ot150Hours = sumColumn('.overtime-150-day');
  const dt200Hours = sumColumn('.doubletime-200-day');
  const sickDays = sumColumn('.sick-day');
  const vacDays = sumColumn('.day-off');
  const workDays = sumColumn('.work-day');
  const advancePay = sumColumn('.advance-payment');

  const regularWages = parseUSNumber(document.querySelector('.hours-calculated-regular-day-paid')?.value);
  const ot150Pay = parseUSNumber(document.querySelector('.overtime-150-day-paid')?.value);
  const dt200Pay = parseUSNumber(document.querySelector('.doubletime-200-day-paid')?.value);
  const overtimeTotalPay = ot150Pay + dt200Pay;

  // Optional Bonus / Reimbursements / Extra Earnings
  const bonusPay = parseUSNumber(document.getElementById('thirteenth_salary')?.value);
  const grossEarnings = regularWages + overtimeTotalPay + bonusPay;

  // 2. Pre-Tax Deductions (401k + Medical/Dental Insurance)
  const k401Pct = parseUSNumber(empData.retirement_401k_pct) / 100;
  const healthDed = parseUSNumber(empData.health_insurance_deduction);
  const k401Amount = is1099 ? 0 : (grossEarnings * k401Pct);

  // FICA Taxable Wages (401k is subject to FICA; Section 125 Health Insurance is exempt)
  const ficaTaxableWages = Math.max(0, grossEarnings - healthDed);
  // Federal & State Income Tax Taxable Wages (both 401k and Health Insurance are pre-tax)
  const incomeTaxableWages = Math.max(0, grossEarnings - k401Amount - healthDed);

  // 3. Employee FICA Taxes (Social Security 6.2% up to $184,500 annual cap + Medicare 1.45%)
  const SS_RATE = 0.062;
  const MEDICARE_RATE = 0.0145;
  const ssEmployee = is1099 ? 0 : (ficaTaxableWages * SS_RATE);
  const medicareEmployee = is1099 ? 0 : (ficaTaxableWages * MEDICARE_RATE);

  // 4. IRS Federal Income Tax Withholding (Annualized W-4 Formula)
  const filingStatus = empData.filing_status || 'single';
  const standardDedAnnual =
    filingStatus === 'married_joint' ? 32200 :
    filingStatus === 'head_of_household' ? 24150 : 16100;

  const annualizedTaxable = Math.max(0, (incomeTaxableWages * 12) - standardDedAnnual);
  const annualFedTaxRaw = is1099 ? 0 : computeAnnualFederalTaxIRS(annualizedTaxable, filingStatus);
  const annualDepCredit = parseUSNumber(empData.dependents_credit);
  const extraFedMonthly = parseUSNumber(empData.extra_withholding);

  const federalTaxMonthly = is1099
    ? 0
    : Math.max(0, ((annualFedTaxRaw - annualDepCredit) / 12) + extraFedMonthly);

  // 5. State Income Tax Withholding
  const empState = (empData.state || 'NY').toUpperCase();
  const stateOverridePct = parseUSNumber(empData.state_tax_rate_override);
  const stateRate = stateOverridePct > 0
    ? (stateOverridePct / 100)
    : (US_STATE_TAX_RATES[empState] ?? 0.05);
  const stateTaxMonthly = is1099 ? 0 : (incomeTaxableWages * stateRate);

  // 6. Total Employee Withholdings & Net Take-Home Pay ($)
  const otherDed = parseUSNumber(document.getElementById('miscellaneous_deductions')?.value);
  const totalWithholdings =
    k401Amount +
    healthDed +
    ssEmployee +
    medicareEmployee +
    federalTaxMonthly +
    stateTaxMonthly +
    otherDed +
    advancePay;

  const netTakeHome = grossEarnings - totalWithholdings;

  // 7. Employer Payroll Taxes & Match (FICA Match 7.65% + FUTA 0.6% + SUTA 2.7% + 401k Match)
  const employerSS = ssEmployee;
  const employerMedicare = medicareEmployee;
  const employerFUTA = is1099 ? 0 : (Math.min(grossEarnings, 7000) * 0.006);
  const employerSUTA = is1099 ? 0 : (Math.min(grossEarnings, 14000) * 0.027);
  const employer401kMatch = is1099 ? 0 : (k401Amount * 0.5); // 50% match on employee 401(k)
  const totalEmployerTaxes = employerSS + employerMedicare + employerFUTA + employerSUTA + employer401kMatch;
  const totalLaborCost = grossEarnings + totalEmployerTaxes;

  // 8. Write Calculated Values into US Tax Form & Paystub Inputs
  setVal('basic_salary', regularWages);
  setVal('additional_payments', overtimeTotalPay + bonusPay);
  setVal('gross_salary', grossEarnings);
  setVal('net_value', grossEarnings);
  setVal('gross_taxable', incomeTaxableWages);

  // Overtime & Attendance Summary Fields
  setVal('hours125_regular_salary', ot150Pay);
  setVal('hours150_regular_salary', dt200Pay);
  if (document.getElementById('final_extra_hours_regular')) {
    document.getElementById('final_extra_hours_regular').value = (ot150Hours + dt200Hours).toFixed(2);
  }
  if (document.getElementById('total_work_days')) {
    document.getElementById('total_work_days').value = workDays.toFixed(1);
  }
  if (document.getElementById('sick_days_salary')) {
    document.getElementById('sick_days_salary').value = sickDays > 0 ? sickDays.toFixed(2) : '';
  }
  if (document.getElementById('vacation_days_salary')) {
    document.getElementById('vacation_days_salary').value = vacDays > 0 ? vacDays.toFixed(2) : '';
  }

  // Employee Taxes & Deductions Fields
  setVal('employee_pension_fund', k401Amount);               // 401(k) Pre-Tax Contribution
  setVal('study_fund_deductions', healthDed);                // Pre-Tax Medical/Dental Insurance
  setVal('national_insurance_deductions', ssEmployee);       // Employee Social Security (6.2%)
  setVal('health_insurance_deductions', medicareEmployee);   // Employee Medicare (1.45%)
  setVal('income_tax_before_credit', federalTaxMonthly);     // IRS Federal Income Tax
  setVal('income_tax', federalTaxMonthly);                   // IRS Federal Withholding
  setVal('final_city_tax_benefit', stateTaxMonthly);         // State Income Tax
  setVal('advance_payment_salary', advancePay);
  setVal('total_deductions', totalWithholdings);
  setVal('net_payment', netTakeHome);

  if (document.getElementById('tax_level_precente')) {
    document.getElementById('tax_level_precente').value = is1099
      ? '0.00% (1099)'
      : getEffectiveFederalBracketPct(annualizedTaxable, filingStatus);
  }

  // Employer Taxes & Match Fields
  setVal('national_insurance', employerSS + employerMedicare); // Employer FICA Match (7.65%)
  setVal('salary_tax', employerFUTA + employerSUTA);           // Employer FUTA + SUTA Unemployment
  setVal('pension_fund', employer401kMatch);                   // Employer 401(k) Match
  setVal('total_employer_contributions', totalEmployerTaxes);
  setVal('total_salary_cost', totalLaborCost);

  // Sync Paystub Display Elements if present
  if (typeof syncUSPaystubTable === 'function') {
    syncUSPaystubTable({
      regHours, ot150Hours, dt200Hours,
      regularWages, ot150Pay, dt200Pay, bonusPay, grossEarnings,
      incomeTaxableWages, totalEmployerTaxes,
      k401Amount, healthDed, ssEmployee, medicareEmployee,
      federalTaxMonthly, stateTaxMonthly, advancePay,
      totalWithholdings, netTakeHome
    });
  }
}

function updateBasicSalary() {
  validateAndCalculateForm();
}

// === PART 7: US Paystub Sync & Annual YTD Summary Calculations ===
function syncUSPaystubTable(calc) {
  const hourlyRate = parseUSNumber(document.getElementById('hourly_rate')?.value);

  const setTextOrVal = (id, val) => {
    const el = document.getElementById(id);
    if (!el) return;
    if ('value' in el) el.value = val;
    else el.textContent = val;
  };

  // Hours & Rates on Paystub
  setTextOrVal('paystub_reg_hours', calc.regHours.toFixed(2));
  setTextOrVal('paystub_reg_rate', '$' + formatUSD(hourlyRate));
  setTextOrVal('paystub_reg_amount', '$' + formatUSD(calc.regularWages));

  setTextOrVal('paystub_ot_hours', calc.ot150Hours.toFixed(2));
  setTextOrVal('paystub_ot_rate', '$' + formatUSD(hourlyRate * 1.5));
  setTextOrVal('paystub_ot_amount', '$' + formatUSD(calc.ot150Pay));

  setTextOrVal('paystub_dt_hours', calc.dt200Hours.toFixed(2));
  setTextOrVal('paystub_dt_rate', '$' + formatUSD(hourlyRate * 2.0));
  setTextOrVal('paystub_dt_amount', '$' + formatUSD(calc.dt200Pay));

  setTextOrVal('paystub_gross_pay', '$' + formatUSD(calc.grossEarnings));
  setTextOrVal('paystub_401k', '-$' + formatUSD(calc.k401Amount));
  setTextOrVal('paystub_health', '-$' + formatUSD(calc.healthDed));
  setTextOrVal('paystub_ss', '-$' + formatUSD(calc.ssEmployee));
  setTextOrVal('paystub_medicare', '-$' + formatUSD(calc.medicareEmployee));
  setTextOrVal('paystub_fed_tax', '-$' + formatUSD(calc.federalTaxMonthly));
  setTextOrVal('paystub_state_tax', '-$' + formatUSD(calc.stateTaxMonthly));
  setTextOrVal('paystub_advance', '-$' + formatUSD(calc.advancePay));
  setTextOrVal('paystub_total_deductions', '-$' + formatUSD(calc.totalWithholdings));
  setTextOrVal('paystub_net_pay', '$' + formatUSD(calc.netTakeHome));

  // Bottom Paystub Summary & Memo Boxes
  const ytdTaxable = document.getElementById('gross_taxable_yearly')?.value || formatUSD(calc.incomeTaxableWages);
  setTextOrVal('paystub_taxable_gross', '$' + formatUSD(calc.incomeTaxableWages));
  setTextOrVal('paystub_taxable_gross_ytd', '$' + ytdTaxable);
  setTextOrVal('paystub_employer_match', '$' + formatUSD(calc.totalEmployerTaxes));
}

function calculateSickDayYearlySummary() {
  const empData = JSON.parse(sessionStorage.getItem('employee_data_full') || '{}');
  const monthlyAccrual = parseUSNumber(empData.pto_accrual_rate) || 8.0;
  const annualPtoHours = monthlyAccrual * 12;

  const usedEl = document.getElementById('sick_days_salary_yearly');
  const entEl = document.getElementById('sick_days_entitlement');
  const balEl = document.getElementById('sick_days_balance_yearly');

  const used = parseUSNumber(usedEl?.value);
  const balance = Math.max(0, annualPtoHours - used);

  if (entEl) entEl.value = annualPtoHours.toFixed(2);
  if (balEl) balEl.value = balance.toFixed(2);
}

function calculateVacationDayYearlySummary() {
  const usedEl = document.getElementById('vacation_days_salary_yearly');
  const entEl = document.getElementById('vacation_days_entitlement');
  const balEl = document.getElementById('vacation_balance_yearly');

  const annualVacationDays = 10.0; // Standard US 2-week (10 business days) PTO benchmark
  const used = parseUSNumber(usedEl?.value);
  const balance = Math.max(0, annualVacationDays - used);

  if (entEl) entEl.value = annualVacationDays.toFixed(2);
  if (balEl) balEl.value = balance.toFixed(2);
}

function integrateYearlyTotals(payload, allHours) {
  const yearlyFields = [
    'sick_days_salary', 'vacation_days_salary', 'gross_taxable',
    'employee_pension_fund', 'study_fund_deductions',
    'national_insurance_deductions', 'health_insurance_deductions',
    'income_tax', 'final_city_tax_benefit',
    'pension_fund', 'national_insurance', 'salary_tax',
    'total_employer_contributions', 'total_salary_cost', 'net_payment'
  ];

  const employeeId = String(payload.employee_id);
  const year = String(payload.year);
  const month = parseInt(payload.month, 10);

  const src = (allHours && typeof allHours === 'object') ? allHours : {};
  const employeeData = (src[employeeId] && typeof src[employeeId] === 'object') ? src[employeeId] : src;

  yearlyFields.forEach(field => {
    let sum = 0;

    Object.entries(employeeData).forEach(([monthKey, monthData]) => {
      if (!/^\d{4}-\d{2}$/.test(monthKey)) return;
      if (!monthKey.startsWith(year)) return;
      const monthNum = parseInt(monthKey.split('-')[1], 10);
      if (monthNum < month) {
        const rawVal = monthData?.hours_table?.tax?.[field] || 0;
        sum += parseUSNumber(rawVal);
      }
    });

    sum += parseUSNumber(payload.hours_table?.tax?.[field] || 0);

    const formatted = formatUSD(sum);
    payload.hours_table.tax[field + '_yearly'] = formatted;

    const yearlyEl = document.getElementById(field + '_yearly');
    if (yearlyEl) {
      yearlyEl.dataset.rawValue = sum.toFixed(2);
      yearlyEl.value = formatted;
    }
  });

  return payload;
}

// === PART 8: Collect, Populate & Clear US Table & Tax Fields ===
const DAILY_FIELDS_US = [
  'day', 'date', 'saturday', 'holiday', 'start-time', 'end-time',
  'hours-calculated', 'hours-calculated-regular-day', 'total-extra-hours-regular-day',
  'overtime-150-day', 'doubletime-200-day',
  'sick-day', 'day-off', 'food-break', 'final-totals-hours',
  'work-day', 'missing-work-day', 'advance-payment'
];

const MONTHLY_FIELDS_US = [
  'hours-calculated-monthly', 'hours-calculated-regular-day-monthly', 'total-extra-hours-regular-day-monthly',
  'overtime-150-day-monthly', 'doubletime-200-day-monthly',
  'sick-day-monthly', 'day-off-monthly', 'food-break-monthly', 'final-totals-hours-monthly',
  'work-day-monthly', 'missing-work-day-monthly', 'advance-payment-monthly'
];

const PAID_FIELDS_US = [
  'hours-calculated-paid', 'hours-calculated-regular-day-paid', 'total-extra-hours-regular-day-paid',
  'overtime-150-day-paid', 'doubletime-200-day-paid',
  'sick-day-paid', 'day-off-paid', 'food-break-unpaid', 'final-totals-hours-paid',
  'final-totals-lunch-value-paid', 'final-total-extra-hours-weekend-monthly', 'advance-payment-paid'
];

const US_FORM_FIELD_IDS = [
  'employee_name', 'id_number', 'address', 'city', 'postal_code', 'phone', 'mobile_phone', 'email',
  'hourly_rate', 'pay_type', 'contract_status',
  'thirteenth_salary', 'miscellaneous_deductions',
  'basic_salary', 'additional_payments', 'gross_salary', 'net_value', 'gross_taxable',
  'hours125_regular_salary', 'hours150_regular_salary', 'final_extra_hours_regular',
  'total_work_days', 'sick_days_salary', 'vacation_days_salary',
  'employee_pension_fund', 'study_fund_deductions',
  'national_insurance_deductions', 'health_insurance_deductions',
  'income_tax_before_credit', 'income_tax', 'final_city_tax_benefit',
  'advance_payment_salary', 'total_deductions', 'net_payment', 'tax_level_precente',
  'national_insurance', 'salary_tax', 'pension_fund',
  'total_employer_contributions', 'total_salary_cost',
  'sick_days_salary_yearly', 'sick_days_entitlement', 'sick_days_balance_yearly',
  'vacation_days_salary_yearly', 'vacation_days_entitlement', 'vacation_balance_yearly',
  'gross_taxable_yearly', 'employee_pension_fund_yearly', 'study_fund_deductions_yearly',
  'national_insurance_deductions_yearly', 'health_insurance_deductions_yearly',
  'income_tax_yearly', 'final_city_tax_benefit_yearly', 'net_payment_yearly'
];

function snakeToKebab(str) {
  return String(str).replace(/_/g, '-');
}

function kebabToSnake(str) {
  return String(str).replace(/-/g, '_');
}

function findRowInput(row, field) {
  if (!row) return null;
  const kebab = snakeToKebab(field);
  const snake = kebabToSnake(field);
  return row.querySelector(`input.${CSS.escape(kebab)}`)
      || row.querySelector(`input.${CSS.escape(snake)}`)
      || row.querySelector(`input[name="${kebab}"], input[name="${snake}"]`);
}

function collectHoursTable() {
  const rows = Array.from(document.querySelectorAll('#table-body tr'));
  const work_day_entries = [];
  const monthly_totals = {};
  const paid_totals = {};

  if (rows.length >= 2) {
    const dailyCount = rows.length - 2;
    for (let i = 0; i < dailyCount; i++) {
      const row = rows[i];
      const cells = row.querySelectorAll('td');
      const rowData = {
        day: cells[0]?.textContent.trim() || '',
        date: cells[1]?.textContent.trim() || '',
        saturday: cells[2]?.textContent.trim() || '',
        holiday: cells[3]?.textContent.trim() || ''
      };

      DAILY_FIELDS_US.forEach(field => {
        if (['day', 'date', 'saturday', 'holiday'].includes(field)) return;
        const input = findRowInput(row, field);
        rowData[kebabToSnake(field)] = input ? (input.value || '').trim() : '';
      });

      work_day_entries.push(rowData);
    }

    const monthlyRow = rows[rows.length - 2];
    MONTHLY_FIELDS_US.forEach(field => {
      const input = findRowInput(monthlyRow, field);
      monthly_totals[kebabToSnake(field)] = input ? (input.value || '').trim() : '';
    });

    const paidRow = rows[rows.length - 1];
    PAID_FIELDS_US.forEach(field => {
      const input = findRowInput(paidRow, field);
      paid_totals[kebabToSnake(field)] = input ? (input.value || '').trim() : '';
    });
  }

  return { work_day_entries, monthly_totals, paid_totals };
}

function collectTaxFormFields() {
  const taxData = {};
  US_FORM_FIELD_IDS.forEach(id => {
    const el = document.getElementById(id);
    taxData[id] = el ? (el.value || '').trim() : '';
  });
  return taxData;
}

function updateTaxFormFields(data) {
  if (!data) return;
  US_FORM_FIELD_IDS.forEach(id => {
    const el = document.getElementById(id);
    if (el && data[id] !== undefined && data[id] !== null) {
      el.value = data[id];
    }
  });
}

function populateExistingHours(data) {
  if (!data) return;
  const rows = Array.from(document.querySelectorAll('#table-body tr'));

  if (rows.length && Array.isArray(data.work_day_entries)) {
    data.work_day_entries.forEach(entry => {
      const entryDate = (entry.date || '').trim();
      rows.forEach(row => {
        const rowDate = row.cells[1]?.textContent.trim();
        if (rowDate !== entryDate) return;

        Object.entries(entry).forEach(([key, value]) => {
          if (['day', 'date', 'saturday', 'holiday'].includes(key)) return;
          const input = findRowInput(row, key);
          if (input) input.value = value ?? '';
        });
      });
    });

    if (rows.length >= 2) {
      const monthlyRow = rows[rows.length - 2];
      Object.entries(data.monthly_totals || {}).forEach(([key, value]) => {
        const input = findRowInput(monthlyRow, key);
        if (input) input.value = value ?? '';
      });

      const paidRow = rows[rows.length - 1];
      Object.entries(data.paid_totals || {}).forEach(([key, value]) => {
        const input = findRowInput(paidRow, key);
        if (input) input.value = value ?? '';
      });
    }
  }

  if (data.tax) {
    updateTaxFormFields(data.tax);
  }
}

function clearTableInputs() {
  document.querySelectorAll('#table-body input').forEach(input => {
    input.value = '';
  });
}

function clearAllFields() {
  US_FORM_FIELD_IDS.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.value = '';
  });
}

function showWindowsSuccess(message) {
  const successDiv = document.getElementById('windows-success-box');
  if (!successDiv) {
    alert(message);
    return;
  }
  successDiv.innerHTML = '';

  const messageSpan = document.createElement('span');
  messageSpan.textContent = message;
  messageSpan.style.flex = '1';

  const confirmBtn = document.createElement('button');
  confirmBtn.type = 'button';
  confirmBtn.textContent = 'OK';
  confirmBtn.classList.add('confirm-button');
  confirmBtn.onclick = () => {
    successDiv.style.display = 'none';
    successDiv.innerHTML = '';
  };

  successDiv.appendChild(messageSpan);
  successDiv.appendChild(confirmBtn);
  successDiv.style.display = 'flex';
}

// === PART 9: Loop-Free Server Communication (/us/... Endpoints) ===
function updateMonthResult() {
  const monthEl = document.getElementById('employeeMonth');
  const yearEl = document.getElementById('employeeYear');
  const monthResult = document.getElementById('monthResult');
  if (!monthEl || !yearEl) return;

  const month = String(monthEl.value).padStart(2, '0');
  const year = String(yearEl.value);
  const monthName = new Date(Number(year), Number(month) - 1, 1).toLocaleString('en-US', { month: 'long' });

  if (monthResult) {
    monthResult.value = `${monthName} ${year}`;
  }

  updateDays();

  fetch('/us/update_month_year', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ employeeMonth: month, employeeYear: year })
  }).then(res => {
    const ct = res.headers.get('content-type') || '';
    return (res.ok && ct.includes('application/json')) ? res.json() : null;
  });
}

function updateEmployeeDetails(force = false) {
  const employeeId = document.getElementById('employee_id')?.value?.trim();
  const month = (document.getElementById('employeeMonth')?.value || '01').trim().padStart(2, '0');
  const year = (document.getElementById('employeeYear')?.value || new Date().getFullYear()).toString().trim();

  if (!employeeId) {
    _lastFetchedUSKey = '';
    document.querySelectorAll('#hours-table input, #table-body input').forEach(input => input.disabled = false);
    clearAllFields();
    return;
  }

  const reqKey = `${employeeId}_${month}_${year}`;
  if (!force && (_isFetchingUSDetails || _lastFetchedUSKey === reqKey)) return;

  _isFetchingUSDetails = true;
  _lastFetchedUSKey = reqKey;

  const setField = (ids, val) => {
    for (const id of ids) {
      const el = document.getElementById(id);
      if (el) {
        if ('value' in el) el.value = val;
        else el.textContent = val;
      }
    }
  };

  const url = `/us/get_employee_details/${encodeURIComponent(employeeId)}/${encodeURIComponent(month)}/${encodeURIComponent(year)}`;

  fetch(url, { cache: 'no-store' })
    .then(res => {
      const ct = res.headers.get('content-type') || '';
      return (res.ok && ct.includes('application/json')) ? res.json() : null;
    })
    .then(data => {
      if (!data) return;

      sessionStorage.setItem('employee_data_full', JSON.stringify(data));

      // Fill top employee header bar fields
      setField(['employee_name', 'employeeName'], data.employee_name || '');
      setField(['id_number', 'ssn'], data.id_number || '');
      setField(['address', 'employee_address'], data.address || '');
      setField(['city', 'employee_city'], data.city || '');
      setField(['postal_code', 'zip_code'], data.postal_code || '');
      setField(['phone', 'mobile_phone'], data.mobile_phone || data.phone || '');
      setField(['email', 'employee_email'], data.email || '');
      setField(['hourly_rate', 'hourlyRate'], Number(data.hourly_rate || 0).toFixed(2));
      setField(['pay_type', 'payType'], (data.pay_type || 'Hourly').toUpperCase());
      setField(['contract_status'], data.contract_status || 'contract_personal');

      if (data.existing_record_found && data.hours_table) {
        clearTableInputs();
        populateExistingHours(data.hours_table);
        document.querySelectorAll('#hours-table input, #table-body input').forEach(input => input.disabled = true);
      } else {
        document.querySelectorAll('#hours-table input, #table-body input').forEach(input => input.disabled = false);
      }

      recalculateAllRows();
    })
    .finally(() => {
      _isFetchingUSDetails = false;
    });
}

function loadHoursFromJson(force = false) {
  const employeeId = document.getElementById('employee_id')?.value?.trim();
  const month = (document.getElementById('employeeMonth')?.value || '01').trim().padStart(2, '0');
  const year = (document.getElementById('employeeYear')?.value || new Date().getFullYear()).toString().trim();

  if (!employeeId) {
    _lastFetchedHoursKey = '';
    clearTableInputs();
    return;
  }

  const hoursKey = `${employeeId}_${month}_${year}`;
  if (!force && (_isFetchingUSHours || _lastFetchedHoursKey === hoursKey)) return;

  _isFetchingUSHours = true;
  _lastFetchedHoursKey = hoursKey;

  const url = `/us/get_hours_data?employee_id=${encodeURIComponent(employeeId)}&month=${encodeURIComponent(month)}&year=${encodeURIComponent(year)}`;

  fetch(url, { cache: 'no-store' })
    .then(res => {
      const ct = res.headers.get('content-type') || '';
      return (res.ok && ct.includes('application/json')) ? res.json() : { empty: true };
    })
    .then(data => {
      if (!data || data.empty || !Array.isArray(data.work_day_entries) || data.work_day_entries.length === 0) {
        clearTableInputs();
        recalculateAllRows();
        return;
      }

      clearTableInputs();
      populateExistingHours(data);
      recalculateAllRows();
    })
    .finally(() => {
      _isFetchingUSHours = false;
    });
}

function loadClockIntoIndex() {
  const employeeId = document.getElementById('employee_id')?.value?.trim();
  const month = (document.getElementById('employeeMonth')?.value || '01').trim().padStart(2, '0');
  const year = (document.getElementById('employeeYear')?.value || new Date().getFullYear()).toString().trim();

  if (!employeeId) {
    clearTableInputs();
    alert('Please select an employee first.');
    return;
  }

  const url = `/us/get_clock_hours?employee_id=${encodeURIComponent(employeeId)}&month=${encodeURIComponent(month)}&year=${encodeURIComponent(year)}`;

  fetch(url, { cache: 'no-store' })
    .then(res => {
      const ct = res.headers.get('content-type') || '';
      return (res.ok && ct.includes('application/json')) ? res.json() : {};
    })
    .then(clockData => {
      if (clockData.error === 'existing_record_found') {
        alert('⚠️ Hours record already exists for this month — Clock punches will not overwrite it.');
        return;
      }

      if (!clockData || Object.keys(clockData).length === 0) {
        alert('No clock punch records found for this period.');
        return;
      }

      const dailyRows = getDailyRows();
      Object.entries(clockData).forEach(([dateKey, entry]) => {
        const targetDate = (entry.date || dateKey || '').trim();
        dailyRows.forEach(row => {
          const rowDate = row.cells[1]?.textContent.trim();
          if (rowDate === targetDate) {
            const startInput = row.querySelector('input.start-time');
            const endInput = row.querySelector('input.end-time');
            if (startInput) startInput.value = entry.start_time || entry.start || '';
            if (endInput) endInput.value = entry.end_time || entry.end || '';
          }
        });
      });

      recalculateAllRows();
    });
}

function saveTable(event) {
  if (event) event.preventDefault();

  const employeeSelect = document.getElementById('employee_id');
  const employeeId = employeeSelect?.value?.trim();
  const employeeName =
    employeeSelect?.selectedOptions?.[0]?.text?.trim() ||
    document.getElementById('employee_name')?.value?.trim() ||
    '';

  if (!employeeId) {
    alert('Please select an employee first.');
    return;
  }

  recalculateAllRows();

  const selectedMonth = (document.getElementById('employeeMonth')?.value || '01').trim().padStart(2, '0');
  const selectedYear = (document.getElementById('employeeYear')?.value || new Date().getFullYear()).toString().trim();

  const { work_day_entries, monthly_totals, paid_totals } = collectHoursTable();
  const taxData = collectTaxFormFields();

  let payload = {
    employee_id: employeeId,
    employee_name: employeeName,
    month: selectedMonth,
    year: selectedYear,
    hours_table: {
      work_day_entries,
      monthly_totals,
      paid_totals,
      tax: taxData
    }
  };

  payload = integrateYearlyTotals(payload, typeof all_hours !== 'undefined' ? all_hours : {});
  calculateSickDayYearlySummary();
  calculateVacationDayYearlySummary();
  payload.hours_table.tax.sick_days_balance_yearly = document.getElementById('sick_days_balance_yearly')?.value || '';
  payload.hours_table.tax.vacation_balance_yearly = document.getElementById('vacation_balance_yearly')?.value || '';

  fetch('/us/save_hours', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  })
    .then(async res => {
      const ct = res.headers.get('content-type') || '';
      const rawText = await res.text();
      if (!res.ok || !ct.includes('application/json')) {
        return {
          ok: false,
          data: { success: false, message: `Server error (${res.status}): ${rawText.replace(/<[^>]*>/g, ' ').trim().slice(0, 140)}` }
        };
      }
      return { ok: true, data: JSON.parse(rawText) };
    })
    .then(({ ok, data }) => {
      if (!ok || data.success === false) {
        alert('❌ ' + (data.message || 'Error saving US payroll record'));
        return;
      }
      showWindowsSuccess(`✅ ${data.message || 'US Payroll & Hours saved successfully!'}`);
      setTimeout(() => {
        window.location.href = `/us/hourscard?employee_id=${encodeURIComponent(employeeId)}&month=${encodeURIComponent(selectedMonth)}&year=${encodeURIComponent(selectedYear)}&_t=${Date.now()}`;
      }, 400);
    });
}

// === PART 10: Event Delegation, Excel Paste & Single Clean Startup ===
let _recalcTimer = null;
function scheduleRecalculate() {
  clearTimeout(_recalcTimer);
  _recalcTimer = setTimeout(() => {
    recalculateAllRows();
  }, 80);
}

// Single delegated listener on #table-body for all time, sick, vacation & advance pay edits
document.addEventListener('input', e => {
  const target = e.target;
  if (!target || !target.closest('#table-body')) return;

  if (target.classList.contains('start-time') || target.classList.contains('end-time')) {
    formatTime(target);
    scheduleRecalculate();
    return;
  }

  if (target.classList.contains('sick-day')) {
    const row = target.closest('tr');
    const vacInput = row?.querySelector('.day-off');
    if (vacInput && target.value.trim() !== '') vacInput.value = '';
    scheduleRecalculate();
    return;
  }

  if (target.classList.contains('day-off')) {
    const row = target.closest('tr');
    const sickInput = row?.querySelector('.sick-day');
    if (sickInput && target.value.trim() !== '') sickInput.value = '';
    scheduleRecalculate();
    return;
  }

  if (target.classList.contains('advance-payment')) {
    scheduleRecalculate();
  }
});

// Recalculate when Bonus, Miscellaneous Deductions, Hourly Rate, or Contract Type changes
['hourly_rate', 'thirteenth_salary', 'miscellaneous_deductions', 'contract_status'].forEach(id => {
  const el = document.getElementById(id);
  if (el) {
    el.addEventListener('input', scheduleRecalculate);
    el.addEventListener('change', scheduleRecalculate);
  }
});

// Excel Paste Support into Clock In / Clock Out columns
document.addEventListener('paste', e => {
  const target = e.target;
  if (!target || !target.closest('#table-body')) return;
  if (!target.classList.contains('start-time') && !target.classList.contains('end-time')) return;

  e.preventDefault();
  const clipboard = e.clipboardData || window.clipboardData;
  const pastedData = clipboard.getData('Text') || '';
  const pastedRows = pastedData.trim().split(/\r?\n/);

  const startInputs = Array.from(document.querySelectorAll('#table-body .start-time'));
  const endInputs = Array.from(document.querySelectorAll('#table-body .end-time'));
  const targetRow = target.closest('tr');
  const targetStart = targetRow ? targetRow.querySelector('.start-time') : null;
  const baseIndex = Math.max(0, startInputs.indexOf(targetStart));

  pastedRows.forEach((line, i) => {
    const [start, end] = line.split('\t');
    const idx = baseIndex + i;
    if (startInputs[idx] && start !== undefined) {
      startInputs[idx].value = start.trim();
      formatTime(startInputs[idx]);
    }
    if (endInputs[idx] && end !== undefined) {
      endInputs[idx].value = end.trim();
      formatTime(endInputs[idx]);
    }
  });

  scheduleRecalculate();
});

// Employee Dropdown Change
document.addEventListener('change', e => {
  if (e.target && e.target.id === 'employee_id') {
    _lastFetchedUSKey = '';
    _lastFetchedHoursKey = '';
    _lastWeeklyTotals = {};
    updateEmployeeDetails(true);
  }

  if (e.target && (e.target.id === 'employeeMonth' || e.target.id === 'employeeYear')) {
    _lastFetchedUSKey = '';
    _lastFetchedHoursKey = '';
    _lastWeeklyTotals = {};
    updateMonthResult();
    if (document.getElementById('employee_id')?.value) {
      updateEmployeeDetails(true);
    }
  }
});

// Single Clean Startup on Page Load (Zero Loops)
document.addEventListener('DOMContentLoaded', () => {
  updateMonthResult();
  const empId = document.getElementById('employee_id')?.value?.trim();
  if (empId) {
    updateEmployeeDetails(true);
  } else {
    recalculateAllRows();
  }
});

// static/hourscard_us.js — PART 1 OF 2
// US Employee Time Clock & Shift Tracking (100% English, No i18n)

let localClockState = {
  isClockedIn: false,
  startTime: null,
  endTime: null,
  task: ""
};

let CURRENT_EMPLOYEE_ID = null;
let CURRENT_COMPANY_ID = null;
let CURRENT_ID_NUMBER = null;

// Retrieve live GPS coordinates from browser
function getUserLocation() {
  return new Promise((resolve) => {
    if (!navigator.geolocation) {
      resolve("Not Supported");
      return;
    }

    navigator.geolocation.getCurrentPosition(
      (position) => {
        const lat = position.coords.latitude.toFixed(6);
        const lng = position.coords.longitude.toFixed(6);
        resolve(`${lat},${lng}`);
      },
      () => {
        resolve("Denied");
      },
      { enableHighAccuracy: true, timeout: 5000, maximumAge: 0 }
    );
  });
}

document.addEventListener("DOMContentLoaded", async function () {
  const clockInBtn = document.getElementById("clock-in-btn");
  const clockOutBtn = document.getElementById("clock-out-btn");
  const saveBtn = document.getElementById("save-btn");

  if (clockInBtn) clockInBtn.addEventListener("click", handleClockIn);
  if (clockOutBtn) clockOutBtn.addEventListener("click", handleClockOut);
  if (saveBtn) saveBtn.addEventListener("click", handleSave);

  const empInput = document.getElementById("employee-id") || document.getElementById("employee_id");
  const compInput = document.getElementById("company-id") || document.getElementById("company_id");
  const idInput = document.getElementById("id-number") || document.getElementById("id_number");

  CURRENT_EMPLOYEE_ID = empInput ? empInput.value : null;
  CURRENT_COMPANY_ID = compInput ? compInput.value : null;
  CURRENT_ID_NUMBER = idInput ? idInput.value : null;

  if (!CURRENT_EMPLOYEE_ID) {
    try {
      const res = await fetch("/api/current_user_info");
      const ct = res.headers.get("content-type") || "";
      if (res.ok && ct.includes("application/json")) {
        const data = await res.json();
        if (data && data.employee_id) {
          CURRENT_EMPLOYEE_ID = data.employee_id;
          CURRENT_COMPANY_ID = data.company_id || CURRENT_COMPANY_ID;

          if (empInput) empInput.value = data.employee_id;
          if (compInput && data.company_id) compInput.value = data.company_id;
        }
      }
    } catch (err) {
      // Handled silently
    }
  }

  // Fetch live shift state from server
  if (CURRENT_EMPLOYEE_ID) {
    try {
      const statusRes = await fetch("/api/shiftstate");
      const ct = statusRes.headers.get("content-type") || "";
      if (statusRes.ok && ct.includes("application/json")) {
        const shiftData = await statusRes.json();
        if (shiftData && (shiftData.isClockedIn === true || shiftData.isClockedIn === "true")) {
          localClockState.isClockedIn = true;
          localClockState.startTime = shiftData.startTime;
          localClockState.task = shiftData.task || "";

          const taskInp = document.getElementById("task");
          if (taskInp && shiftData.task) {
            taskInp.value = shiftData.task;
          }
        }
      }
    } catch (err) {
      // Handled silently
    }
  }

  if (typeof updateDays === "function") {
    updateDays();
  }

  updateButtonsUI();
});

// Update Clock In / Clock Out / Save UI Controls
function updateButtonsUI() {
  const statusText = document.getElementById("status-text");
  if (!statusText) return;

  if (localClockState.isClockedIn === true || localClockState.isClockedIn === "true") {
    statusText.textContent = "🟢 Clocked In (Active Shift)";
    statusText.style.color = "lightgreen";
  } else if (localClockState.endTime && !localClockState.isClockedIn) {
    statusText.textContent = "🟠 Clocked Out — Please Save Shift";
    statusText.style.color = "orange";
  } else {
    statusText.textContent = "🔴 Off Shift";
    statusText.style.color = "red";
  }

  const inBtn = document.getElementById("clock-in-btn");
  const outBtn = document.getElementById("clock-out-btn");
  const saveBtn = document.getElementById("save-btn");
  const taskInp = document.getElementById("task");

  if (inBtn) {
    inBtn.disabled = localClockState.isClockedIn;
    inBtn.classList.toggle("disabled", localClockState.isClockedIn);
  }
  if (outBtn) {
    outBtn.disabled = !localClockState.isClockedIn;
    outBtn.classList.toggle("disabled", !localClockState.isClockedIn);
  }
  if (taskInp) {
    taskInp.disabled = !localClockState.isClockedIn;
  }

  const canSave = localClockState.endTime && !localClockState.isClockedIn;
  if (saveBtn) {
    saveBtn.disabled = !canSave;
    saveBtn.classList.toggle("disabled", !canSave);
  }

  const startDisplay = document.getElementById("start-time-display");
  const endDisplay = document.getElementById("end-time-display");
  if (startDisplay) startDisplay.textContent = formatShiftTime(localClockState.startTime);
  if (endDisplay) endDisplay.textContent = formatShiftTime(localClockState.endTime);
}

// static/hourscard_us.js — PART 2 OF 2
// Clock In, Clock Out, Save Shift & Timesheet History Row (100% English, No i18n)

// Clock In Handler
async function handleClockIn() {
  const locationCoords = await getUserLocation();

  const now = new Date();
  const hours = String(now.getHours()).padStart(2, "0");
  const minutes = String(now.getMinutes()).padStart(2, "0");
  const seconds = String(now.getSeconds()).padStart(2, "0");
  const localTimeStr = `${hours}:${minutes}:${seconds}`;

  localClockState.isClockedIn = true;
  localClockState.startTime = localTimeStr;
  localClockState.task = "";

  updateButtonsUI();

  await fetch("/api/clockin", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      employee_id: CURRENT_EMPLOYEE_ID,
      startTime: localClockState.startTime,
      location: locationCoords
    })
  });

  await fetch("/api/record_time", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      type: "START",
      time: localClockState.startTime,
      location: locationCoords
    })
  });

  alert("Clocked in successfully! Active shift started.");
}

// Clock Out Handler
async function handleClockOut() {
  const taskInpElement = document.getElementById("task");
  const taskVal = taskInpElement ? taskInpElement.value.trim() : "";

  if (!taskVal) {
    alert("Please enter a task or shift note before clocking out.");
    updateButtonsUI();
    return;
  }

  const locationCoords = await getUserLocation();

  const now = new Date();
  const hours = String(now.getHours()).padStart(2, "0");
  const minutes = String(now.getMinutes()).padStart(2, "0");
  const seconds = String(now.getSeconds()).padStart(2, "0");
  const localTimeStr = `${hours}:${minutes}:${seconds}`;

  localClockState.isClockedIn = false;
  localClockState.endTime = localTimeStr;
  localClockState.task = taskVal;

  updateButtonsUI();

  await fetch("/api/clockout", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      employee_id: CURRENT_EMPLOYEE_ID,
      endTime: localClockState.endTime,
      task: taskVal,
      location: locationCoords
    })
  });

  await fetch("/api/record_time", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      type: "END",
      time: localClockState.endTime,
      location: locationCoords
    })
  });

  alert("Clocked out recorded. Please click Save Shift to submit your hours.");
}

// Save Shift Handler
async function handleSave() {
  if (!localClockState.startTime || !localClockState.endTime) {
    alert("No completed shift ready to save.");
    return;
  }

  const todayObj = new Date();
  const yearStr = todayObj.getFullYear();
  const monthStr = String(todayObj.getMonth() + 1).padStart(2, "0");
  const dayStr = String(todayObj.getDate()).padStart(2, "0");
  const isoDateStr = `${yearStr}-${monthStr}-${dayStr}`;
  const usDateStr = `${monthStr}/${dayStr}/${yearStr}`;

  const start = new Date(`${isoDateStr}T${localClockState.startTime}`);
  const end = new Date(`${isoDateStr}T${localClockState.endTime}`);
  let diffHrs = (end - start) / (1000 * 60 * 60);

  // Handle overnight shifts crossing midnight
  if (diffHrs < 0) {
    diffHrs += 24;
  }
  diffHrs = diffHrs.toFixed(2);

  const locationCoords = await getUserLocation();

  const timesheetData = {
    employee_id: CURRENT_EMPLOYEE_ID,
    company_id: CURRENT_COMPANY_ID,
    id_number: CURRENT_ID_NUMBER,
    date: isoDateStr,
    usDate: usDateStr,
    startTime: localClockState.startTime,
    endTime: localClockState.endTime,
    startLocation: locationCoords,
    endLocation: locationCoords,
    task: localClockState.task,
    totalHours: diffHrs
  };

  await fetch("/api/savetimesheet", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(timesheetData)
  });

  addTimesheetRow(timesheetData);

  // Reset local clock state for next shift
  localClockState = { isClockedIn: false, startTime: null, endTime: null, task: "" };

  const taskInpElement = document.getElementById("task");
  if (taskInpElement) taskInpElement.value = "";

  if (typeof updateDays === "function") {
    updateDays();
  }

  updateButtonsUI();
  alert("Shift report saved successfully!");
}

// Format HH:MM Display
function formatShiftTime(timeStr) {
  if (!timeStr) return "--:--";
  return String(timeStr).trim().split("T").pop().substring(0, 5);
}

// Append Saved Shift Row to History Table
function addTimesheetRow(data) {
  const tableBody = document.getElementById("timesheets-list");
  if (!tableBody) return;

  const noDataRow = tableBody.querySelector("tr td.text-center");
  if (noDataRow) {
    noDataRow.parentElement.remove();
  }

  const displayDate = data.usDate || data.date;
  const newRow = document.createElement("tr");
  newRow.innerHTML = `
    <td>${displayDate}</td>
    <td>${data.startTime.substring(0, 5)} - ${data.endTime.substring(0, 5)}</td>
    <td>${data.task}</td>
    <td>${data.totalHours} hrs</td>
    <td>✔</td>
  `;

  tableBody.insertBefore(newRow, tableBody.firstChild);
}

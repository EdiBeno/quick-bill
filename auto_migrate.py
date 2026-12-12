import time
import os

# 1. הוספת us_app/models.py לרשימת הקבצים המנוטרים למיגרציה אוטומטית
WATCHED_FILES = ["database.py", "models.py", "main.py", os.path.join("us_app", "models.py")]

# 2. הגדרת משתנה סביבה כדי שפלאסק תדע איפה האפליקציה (קריטי!)
os.environ["FLASK_APP"] = "main.py"

last_modified = {f: os.path.getmtime(f) for f in WATCHED_FILES if os.path.exists(f)}

print("Auto-migrate watcher running on main.py & us_app/models.py...")

while True:
    for f in WATCHED_FILES:
        if os.path.exists(f):
            current = os.path.getmtime(f)
            if current != last_modified.get(f):
                print(f"\nDetected change in {f} → running migration...")
                os.system("flask db migrate -m 'auto update'")
                os.system("flask db upgrade")
                last_modified[f] = current
    time.sleep(1)

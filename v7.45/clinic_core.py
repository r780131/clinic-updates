"""安馨診所體重管理系統 v7.0 共用核心。

管理程式 (main.py) 與獨立備援轉入前端 (import_standalone.py) 共用本模組：
- 資料表結構 (ensure_schema)：唯一定義來源，不再兩支程式各維護一份。
- 密碼雜湊、日期/性別正規化。
- 原始檔自動篩選轉入：使用者不需預先刪欄位或改欄名；本模組自動找表頭列、
  對應欄位、略過無關與敏感欄位，並在寫入前產生差異預覽。
"""
import csv
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
from datetime import date, datetime, timedelta


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 120_000)
    return f"pbkdf2${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if not stored:
        return False
    if stored.startswith("pbkdf2$"):
        try:
            _, salt, hexdk = stored.split("$", 2)
            dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 120_000)
            return hmac.compare_digest(dk.hex(), hexdk)
        except Exception:
            return False
    return hmac.compare_digest(password, stored)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _valid_ymd(y, m, d):
    try:
        date(y, m, d)
        return 1900 <= y <= 2100
    except Exception:
        return False


def parse_any_date(raw) -> str:
    """民國/西元各種格式 -> YYYY.MM.DD；無法判別回傳 ''。"""
    if raw is None:
        return ""
    if hasattr(raw, "strftime"):
        return raw.strftime("%Y.%m.%d")
    s = str(raw).strip()
    if not s or s.lower() in ("nan", "none", "null", "nat", "-"):
        return ""
    if re.match(r"^\d+\.0$", s):
        s = s[:-2]
    m = re.match(r"^(?:民國)?\s*(\d{2,4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?$", s)
    if m:
        y = int(m.group(1))
        y = y + 1911 if y < 1900 else y
        if _valid_ymd(y, int(m.group(2)), int(m.group(3))):
            return f"{y:04d}.{int(m.group(2)):02d}.{int(m.group(3)):02d}"
        return ""
    m = re.match(r"^(\d{2,4})[-/.](\d{1,2})[-/.](\d{1,2})(?:\s+.*)?$", s)
    if m:
        y = int(m.group(1))
        y = y + 1911 if y < 1900 else y
        if _valid_ymd(y, int(m.group(2)), int(m.group(3))):
            return f"{y:04d}.{int(m.group(2)):02d}.{int(m.group(3)):02d}"
        return ""
    digits = re.sub(r"\D", "", s)
    if len(digits) == 8:
        y, mo, d = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
    elif len(digits) == 7:
        y, mo, d = int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7])
    elif len(digits) == 6:
        y, mo, d = int(digits[:2]) + 1911, int(digits[2:4]), int(digits[4:6])
    else:
        return ""
    return f"{y:04d}.{mo:02d}.{d:02d}" if _valid_ymd(y, mo, d) else ""


def roc_to_ad_date(roc_str: str):
    s = parse_any_date(roc_str)
    if not s:
        return None
    y, m, d = (int(x) for x in s.split("."))
    return date(y, m, d)


def ad_to_roc_str(d: date) -> str:
    return f"{d.year - 1911:03d}.{d.month:02d}.{d.day:02d}"


def compute_due(exec_date_roc: str, remind_days) -> str:
    base = roc_to_ad_date(exec_date_roc or "")
    if base is None:
        return ""
    try:
        days = int(remind_days or 0)
    except Exception:
        return ""
    return (base + timedelta(days=days)).isoformat()


def parse_gender(raw) -> str:
    if raw is None:
        return ""
    s = str(raw).strip()
    if re.match(r"^\d+\.0$", s):
        s = s[:-2]
    low = s.lower()
    if low in ("男", "男性", "m", "male", "1", "boy"):
        return "male"
    if low in ("女", "女性", "f", "female", "2", "girl"):
        return "female"
    m = re.match(r"^[A-Za-z]([12])\d{8}$", s)
    if m:
        return "male" if m.group(1) == "1" else "female"
    return ""


def gender_from_id_number(raw) -> str:
    """由證號判別性別（證號本身不儲存）：
    國民身分證 [A-Z]1=男 [A-Z]2=女；
    新式外來人口統一證號（居留證）[A-Z]8=男 [A-Z]9=女；
    舊式統一證號第2碼 A/C=男 B/D=女。其他格式回傳空字串待人工判別。"""
    v = clean_str(raw).upper().replace(" ", "").replace("-", "")
    m = re.fullmatch(r"[A-Z]([1289])\d{8}", v)
    if m:
        return "male" if m.group(1) in "18" else "female"
    m = re.fullmatch(r"[A-Z]([ABCD])\d{8}", v)
    if m:
        return "male" if m.group(1) in "AC" else "female"
    return ""


def clean_str(raw) -> str:
    if raw is None:
        return ""
    s = str(raw).strip()
    if s.lower() in ("nan", "none", "null", "nat"):
        return ""
    if re.match(r"^\d+\.0$", s):
        s = s[:-2]
    s = "".join(chr(ord(c) - 0xFEE0) if "！" <= c <= "～" else c for c in s)
    return s.strip()


def clean_patient_id(raw) -> str:
    pid = clean_str(raw).replace(" ", "")
    if pid.isdigit():
        # 日核對表「掛號證」為 7 碼（前導 0），與主檔 6 碼病歷號對應：
        # 去前導 0 後補滿 6 碼；有效位數超過 6 碼者保留原號。
        pid = pid.lstrip("0").zfill(6)
    return pid


def _ensure_column(cur, table, column, definition):
    cur.execute(f"PRAGMA table_info({table})")
    cols = [c[1] for c in cur.fetchall()]
    if column not in cols:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


DEFAULT_TEMPLATES = [
    ("抽血日期", "下次回診", 7, 3),
    ("抽血日期", "下次抽血", 90, 14),
    ("代謝收案日期", "預計下次收案", 180, 30),
    ("早期腎病變收案日期", "預計下次收案", 180, 30),
]


def ensure_schema(conn: sqlite3.Connection, seed_defaults: bool = True):
    cur = conn.cursor()
    # v7.43：預設藥品/範本/admin 只在全新資料庫首次建立時種入。
    # 建表前先看核心表是否已存在；既有 DB（更新重啟）永遠不再自動加入，
    # 使用者刪除的測試藥品不會被加回，刪光也不加回。
    _existing = {r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    _is_fresh_db = not ({"users", "patients", "medications"} & _existing)
    cur.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        username TEXT PRIMARY KEY, password TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'user', is_active INTEGER DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY, username TEXT NOT NULL,
        expires_at TIMESTAMP NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS medications (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL);
    CREATE TABLE IF NOT EXISTS patients (
        patient_id TEXT PRIMARY KEY, name TEXT NOT NULL,
        gender TEXT DEFAULT '', birth_date TEXT DEFAULT '',
        height_cm REAL, target_weight_kg REAL,
        stored_med_none INTEGER DEFAULT 0,
        stored_med1_name TEXT DEFAULT '', stored_med1_opened INTEGER DEFAULT 0,
        stored_med2_name TEXT DEFAULT '', stored_med2_qty REAL DEFAULT 0,
        stored_med3_name TEXT DEFAULT '', stored_med3_qty REAL DEFAULT 0,
        loc_mounjaro TEXT DEFAULT '', loc_wegovy TEXT DEFAULT '', loc_ozempic TEXT DEFAULT '',
        stored_med_locked INTEGER DEFAULT 0, show_stored_on_a4 INTEGER DEFAULT 1,
        medical_history_text TEXT DEFAULT '', current_meds_text TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS records (
        record_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id TEXT NOT NULL, record_date TEXT NOT NULL,
        weight_kg REAL, body_fat_pct REAL, visceral_fat REAL,
        skeletal_muscle_pct REAL, body_age INTEGER, bmr INTEGER, bmi REAL, waist_cm REAL,
        medication TEXT, dosage REAL, unit TEXT DEFAULT 'mg',
        injection_site TEXT, site_confirmed INTEGER DEFAULT 0, doctor_notes TEXT,
        sglt2_med TEXT DEFAULT '無',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(patient_id, record_date),
        FOREIGN KEY (patient_id) REFERENCES patients (patient_id));
    CREATE TABLE IF NOT EXISTS stored_med_logs (
        log_id INTEGER PRIMARY KEY AUTOINCREMENT, patient_id TEXT NOT NULL,
        username TEXT NOT NULL, change_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        detail TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS patient_reminders (
        reminder_id INTEGER PRIMARY KEY AUTOINCREMENT, patient_id TEXT NOT NULL,
        sort_order INTEGER DEFAULT 1, is_enabled INTEGER DEFAULT 0,
        item_name TEXT DEFAULT '', exec_date_roc TEXT DEFAULT '',
        remind_days INTEGER DEFAULT 0, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (patient_id) REFERENCES patients (patient_id));
    CREATE TABLE IF NOT EXISTS reminder_templates (
        template_id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_name TEXT NOT NULL, action_label TEXT DEFAULT '',
        default_days INTEGER DEFAULT 30, advance_days INTEGER DEFAULT 7,
        is_active INTEGER DEFAULT 1, sort_order INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(item_name, action_label, default_days));
    CREATE TABLE IF NOT EXISTS import_logs (
        log_id INTEGER PRIMARY KEY AUTOINCREMENT, operator TEXT DEFAULT '',
        filename TEXT DEFAULT '', sheet_name TEXT DEFAULT '', import_type TEXT DEFAULT '',
        inserted INTEGER DEFAULT 0, updated INTEGER DEFAULT 0,
        skipped INTEGER DEFAULT 0, conflicts INTEGER DEFAULT 0, errors INTEGER DEFAULT 0,
        ignored_columns TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS extra_tests (
        test_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id TEXT NOT NULL, record_date TEXT DEFAULT '',
        injection_count INTEGER NOT NULL,
        sleep_ok INTEGER DEFAULT 0, water_ok INTEGER DEFAULT 0,
        protein_ok INTEGER DEFAULT 0, exercise_ok INTEGER DEFAULT 0,
        grip_kg REAL, created_by TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(patient_id, record_date),
        FOREIGN KEY (patient_id) REFERENCES patients (patient_id));
    CREATE TABLE IF NOT EXISTS registrations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        reg_date TEXT NOT NULL,
        seq_no INTEGER NOT NULL,
        patient_id TEXT NOT NULL,
        patient_name TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'waiting',
        note TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
        created_by TEXT DEFAULT '',
        updated_at TIMESTAMP DEFAULT (datetime('now','localtime')));
    CREATE TABLE IF NOT EXISTS chronic_prescriptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id TEXT NOT NULL,
        start_date TEXT NOT NULL,
        total_days INTEGER NOT NULL,
        interval_days INTEGER NOT NULL,
        total_times INTEGER NOT NULL,
        taken_count INTEGER NOT NULL DEFAULT 1,
        last_taken_date TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active',
        note TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
        updated_at TIMESTAMP DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (patient_id) REFERENCES patients (patient_id));
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    # v7.6：額外檢測改為同一天只能檢測一次（舊版以注射次數唯一，自動遷移）
    row = cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='extra_tests'").fetchone()
    if row and row[0] and "UNIQUE(patient_id, injection_count)" in row[0].replace(" ", "").replace("UNIQUE(patient_id,injection_count)", "UNIQUE(patient_id, injection_count)"):
        cur.executescript("""
        ALTER TABLE extra_tests RENAME TO extra_tests_old;
        CREATE TABLE extra_tests (
            test_id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL, record_date TEXT DEFAULT '',
            injection_count INTEGER NOT NULL DEFAULT 0,
            sleep_ok INTEGER DEFAULT 0, water_ok INTEGER DEFAULT 0,
            protein_ok INTEGER DEFAULT 0, exercise_ok INTEGER DEFAULT 0,
            grip_kg REAL, created_by TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(patient_id, record_date),
            FOREIGN KEY (patient_id) REFERENCES patients (patient_id));
        INSERT OR REPLACE INTO extra_tests
            (patient_id, record_date, injection_count, sleep_ok, water_ok, protein_ok, exercise_ok, grip_kg, created_by, created_at)
            SELECT patient_id, record_date, injection_count, sleep_ok, water_ok, protein_ok, exercise_ok, grip_kg, created_by, created_at
            FROM extra_tests_old ORDER BY test_id;
        DROP TABLE extra_tests_old;
        """)
    for col, definition in [("is_active", "INTEGER DEFAULT 1"), ("created_at", "TIMESTAMP")]:
        _ensure_column(cur, "users", col, definition)
    for col, definition in [
        ("gender", "TEXT DEFAULT ''"), ("birth_date", "TEXT DEFAULT ''"),
        ("height_cm", "REAL"), ("target_weight_kg", "REAL"),
        ("stored_med_none", "INTEGER DEFAULT 0"),
        ("stored_med1_name", "TEXT DEFAULT ''"), ("stored_med1_opened", "INTEGER DEFAULT 0"),
        ("stored_med2_name", "TEXT DEFAULT ''"), ("stored_med2_qty", "REAL DEFAULT 0"),
        ("stored_med3_name", "TEXT DEFAULT ''"), ("stored_med3_qty", "REAL DEFAULT 0"),
        ("loc_mounjaro", "TEXT DEFAULT ''"), ("loc_wegovy", "TEXT DEFAULT ''"),
        ("loc_ozempic", "TEXT DEFAULT ''"), ("stored_med_locked", "INTEGER DEFAULT 0"),
        ("show_stored_on_a4", "INTEGER DEFAULT 1"),
        ("medical_history_text", "TEXT DEFAULT ''"), ("current_meds_text", "TEXT DEFAULT ''"),
    ]:
        _ensure_column(cur, "patients", col, definition)
    for col, definition in [
        ("visceral_fat", "REAL"), ("skeletal_muscle_pct", "REAL"), ("body_age", "INTEGER"),
        ("bmr", "INTEGER"), ("bmi", "REAL"), ("waist_cm", "REAL"), ("medication", "TEXT"),
        ("dosage", "REAL"), ("unit", "TEXT DEFAULT 'mg'"), ("injection_site", "TEXT"),
        ("site_confirmed", "INTEGER DEFAULT 0"), ("doctor_notes", "TEXT"),
        ("sglt2_med", "TEXT DEFAULT '無'"),
    ]:
        _ensure_column(cur, "records", col, definition)
    for col, definition in [
        ("template_id", "INTEGER"), ("action_label", "TEXT DEFAULT ''"),
        ("due_date", "TEXT DEFAULT ''"), ("advance_days", "INTEGER"),
        ("status", "TEXT DEFAULT 'pending'"), ("note", "TEXT DEFAULT ''"),
        ("completed_date", "TEXT DEFAULT ''"), ("completed_by", "TEXT DEFAULT ''"),
        ("created_by", "TEXT DEFAULT ''"), ("updated_by", "TEXT DEFAULT ''"),
    ]:
        _ensure_column(cur, "patient_reminders", col, definition)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_reminders_due ON patient_reminders(status, is_enabled, due_date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_reminders_patient ON patient_reminders(patient_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_registrations_date_seq ON registrations(reg_date, seq_no)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_chronic_patient_status ON chronic_prescriptions(patient_id, status)")
    cur.execute("SELECT reminder_id, exec_date_roc, remind_days FROM patient_reminders WHERE COALESCE(due_date,'')=''")
    for rid, exec_roc, days in cur.fetchall():
        due = compute_due(exec_roc or "", days or 0)
        if due:
            cur.execute("UPDATE patient_reminders SET due_date=? WHERE reminder_id=?", (due, rid))
    cur.execute("UPDATE patient_reminders SET status='pending' WHERE COALESCE(status,'')=''")
    cur.execute("SELECT username, password FROM users")
    for username, pw in cur.fetchall():
        if pw and not pw.startswith("pbkdf2$"):
            cur.execute("UPDATE users SET password=? WHERE username=?", (hash_password(pw), username))
    if seed_defaults and _is_fresh_db:
        # 全新 DB 才種入預設 admin/藥品/提示範本；既有 DB 不種入，
        # 避免使用者刪除（或改名）後每次更新重啟又被加回。
        # 範本刪除本為軟停用（is_active=0），但改名/改天數後原範本也會被
        # INSERT OR IGNORE 加回，故一併只在全新 DB 種入。
        cur.execute("SELECT COUNT(*) FROM users")
        if cur.fetchone()[0] == 0:
            cur.execute("INSERT INTO users (username, password, role, is_active) VALUES ('010', ?, 'admin', 1)",
                        (hash_password("010010"),))
        for med in ['Mounjaro', 'Saxenda', 'Wegovy', 'Ozempic', '善纖達', '猛力達', 'M 2.5mg', 'M 3.0mg', 'M 5.0mg']:
            cur.execute("INSERT OR IGNORE INTO medications (name) VALUES (?)", (med,))
        for i, (item, action, days, adv) in enumerate(DEFAULT_TEMPLATES, start=1):
            cur.execute(
                "INSERT OR IGNORE INTO reminder_templates (item_name, action_label, default_days, advance_days, sort_order) VALUES (?,?,?,?,?)",
                (item, action, days, adv, i))
    if seed_defaults:
        # settings 預設值：只補缺、不覆寫既有值，保留每次啟動補齊
        defaults = {
            "line_template": "【安馨診所關懷】親愛的 {name} 您好：提醒您距離上次回診施打已過 {days} 天，為了維持最佳減重效果，歡迎撥空預約次回看診時間喔！",
            "line_overdue_days": "28",
            "reminder_advance_days": "7",
            "reminder_login_popup": "1",
        }
        for k, v in defaults.items():
            cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?,?)", (k, v))
    conn.commit()


FIELD_SYNONYMS = {
    "patient_id": ["病歷號", "病歷編號", "病歷號碼", "病歷", "chart", "mrn", "patient_id", "掛號號碼", "掛號證", "掛號証", "就診證號"],
    "name": ["姓名", "病患姓名", "患者姓名", "名字", "patient_name", "name"],
    "gender": ["性別", "男女", "gender", "sex"],
    "birth_date": ["出生年月日", "出生日期", "生日", "出生", "birth", "birthday", "dob"],
    "height_cm": ["身高", "height"],
    "target_weight_kg": ["目標體重", "減重目標", "target_weight"],
    "item_name": ["提示項目", "執行項目", "項目名稱", "項目", "註記項目", "item_name"],
    "action_label": ["到期動作", "下次動作", "提醒動作", "action_label"],
    "exec_date": ["執行日期", "抽血日期", "收案日期", "事件日期", "exec_date"],
    "remind_days": ["提示天數", "提醒天數", "間隔天數", "天數", "remind_days"],
    "advance_days": ["提前天數", "提前提示", "advance_days"],
    "note": ["備註", "註記", "note"],
}
SENSITIVE_KEYWORDS = ["身分證", "身份證", "證號", "健保卡", "地址", "住址", "電話", "手機", "聯絡", "email", "信箱", "血型", "職業", "婚姻"]


def _norm_header(h) -> str:
    return clean_str(h).lower().replace(" ", "").replace("　", "")


def detect_mapping(headers):
    mapping, used = {}, set()
    normed = [_norm_header(h) for h in headers]
    fields = sorted(FIELD_SYNONYMS, key=lambda f: -max(len(k) for k in FIELD_SYNONYMS[f]))
    for field in fields:
        best = None
        for kw in sorted(FIELD_SYNONYMS[field], key=len, reverse=True):
            for idx, nh in enumerate(normed):
                if idx in used or not nh:
                    continue
                if nh == kw.lower():
                    best = idx
                    break
            if best is not None:
                break
            for idx, nh in enumerate(normed):
                if idx in used or not nh:
                    continue
                if kw.lower() in nh and not any(sk in nh for sk in SENSITIVE_KEYWORDS):
                    if field == "patient_id" and kw == "病歷" and not nh.startswith("病歷"):
                        continue
                    best = idx
                    break
            if best is not None:
                break
        if best is not None:
            mapping[field] = best
            used.add(best)
    ignored, sensitive = [], []
    for idx, h in enumerate(headers):
        if idx in used:
            continue
        label = clean_str(h) or f"未命名欄_{idx+1}"
        if any(sk in _norm_header(h) for sk in SENSITIVE_KEYWORDS):
            sensitive.append(label)
        else:
            ignored.append(label)
    return mapping, ignored, sensitive


def _find_header_row(rows, max_scan=20):
    best_idx, best_score, best_map = None, -1, None
    for i, row in enumerate(rows[:max_scan]):
        headers = [clean_str(c) for c in row]
        if sum(1 for h in headers if h) < 2:
            continue
        mapping, _, _ = detect_mapping(headers)
        score = len(mapping) * 10 + (50 if "patient_id" in mapping else 0) + (20 if "name" in mapping else 0)
        if score > best_score:
            best_idx, best_score, best_map = i, score, mapping
    return best_idx, best_map


def read_table_file(path_or_bytes, filename=""):
    name = (filename or (path_or_bytes if isinstance(path_or_bytes, str) else "")).lower()
    if name.endswith((".xlsx", ".xlsm")):
        import openpyxl
        src = io.BytesIO(path_or_bytes) if isinstance(path_or_bytes, (bytes, bytearray)) else path_or_bytes
        wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
        out = {}
        for ws in wb.worksheets:
            out[ws.title] = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
        return out
    if name.endswith(".csv") or isinstance(path_or_bytes, (bytes, bytearray)):
        raw = path_or_bytes if isinstance(path_or_bytes, (bytes, bytearray)) else open(path_or_bytes, "rb").read()
        for enc in ("utf-8-sig", "utf-8", "cp950", "big5"):
            try:
                text = raw.decode(enc)
                rows = list(csv.reader(io.StringIO(text)))
                if rows and any(any(clean_str(c) for c in r) for r in rows[:5]):
                    return {"CSV": rows}
            except Exception:
                continue
        raise ValueError("無法辨識 CSV 編碼，請另存為 UTF-8 CSV 或 Excel (.xlsx)")
    raise ValueError("僅支援 .xlsx / .xlsm / .csv 檔案")


def analyze_import(conn, sheets: dict, sheet_name: str = ""):
    candidates = []
    for sname, rows in sheets.items():
        if sheet_name and sname != sheet_name:
            continue
        hidx, mapping = _find_header_row(rows)
        if hidx is None or "patient_id" not in (mapping or {}):
            continue
        data_rows = [r for r in rows[hidx + 1:] if any(clean_str(c) for c in r)]
        candidates.append((len(data_rows), sname, rows, hidx, mapping))
    if not candidates:
        raise ValueError("找不到含「病歷號」欄位的工作表/表頭列，請確認檔案內容")
    candidates.sort(key=lambda x: -x[0])
    _, sname, rows, hidx, mapping = candidates[0]
    headers = [clean_str(c) for c in rows[hidx]]
    _, ignored, sensitive = detect_mapping(headers)
    data_rows = [r for r in rows[hidx + 1:] if any(clean_str(c) for c in r)]
    is_reminder_file = "item_name" in mapping and "exec_date" in mapping
    cur = conn.cursor()
    existing = {}
    cur.execute("SELECT patient_id, name, gender, birth_date, height_cm, target_weight_kg FROM patients")
    for r in cur.fetchall():
        existing[r[0]] = {"name": r[1] or "", "gender": r[2] or "", "birth_date": r[3] or "",
                          "height_cm": r[4], "target_weight_kg": r[5]}

    def val(row, field):
        idx = mapping.get(field)
        return row[idx] if idx is not None and idx < len(row) else ""

    out_rows, conflicts, errors = [], [], []
    seen = {}
    counts = {"total": len(data_rows), "insert": 0, "update": 0, "unchanged": 0,
              "conflict": 0, "error": 0, "duplicate_in_file": 0, "renamed": 0,
              "gender_from_id": 0, "gender_unknown": 0}
    # 證號欄（僅用於判別性別，不儲存）與就診日欄（改名以最新就診姓名為準）
    id_col = visit_col = None
    for i, h in enumerate(headers):
        nh = _norm_header(h)
        if id_col is None and any(k in nh for k in ("身份證", "身分證", "統一證號", "居留證")):
            id_col = i
        if visit_col is None and any(k in nh for k in ("就診日", "看診日", "門診日")):
            visit_col = i
    for n, row in enumerate(data_rows, start=hidx + 2):
        pid = clean_patient_id(val(row, "patient_id"))
        if not pid:
            counts["error"] += 1
            errors.append({"row": n, "patient_id": "", "reason": "缺病歷號"})
            continue
        if is_reminder_file:
            item = clean_str(val(row, "item_name"))
            exec_ad = parse_any_date(val(row, "exec_date"))
            if pid not in existing:
                counts["error"] += 1
                errors.append({"row": n, "patient_id": pid, "reason": "病歷號不存在於病患主檔"})
                continue
            if not item or not exec_ad:
                counts["error"] += 1
                errors.append({"row": n, "patient_id": pid, "reason": "缺提示項目或執行日期無法判別"})
                continue

            def _int(field, default=0):
                try:
                    return int(float(clean_str(val(row, field))))
                except Exception:
                    return default

            exec_roc = ad_to_roc_str(date.fromisoformat(exec_ad.replace(".", "-")))
            out_rows.append({
                "patient_id": pid, "item_name": item,
                "action_label": clean_str(val(row, "action_label")),
                "exec_date_roc": exec_roc, "remind_days": _int("remind_days", 0),
                "advance_days": _int("advance_days", 7) if "advance_days" in mapping else None,
                "note": clean_str(val(row, "note")),
            })
            counts["insert"] += 1
            continue
        name = clean_str(val(row, "name"))
        if not name:
            counts["error"] += 1
            errors.append({"row": n, "patient_id": pid, "reason": "缺姓名"})
            continue
        birth_raw = val(row, "birth_date") if "birth_date" in mapping else ""
        birth = parse_any_date(birth_raw)
        if clean_str(birth_raw) and not birth:
            counts["error"] += 1
            errors.append({"row": n, "patient_id": pid, "reason": "生日無法判別"})
            continue
        rec = {"patient_id": pid, "name": name,
               "gender": parse_gender(val(row, "gender")) if "gender" in mapping else "",
               "birth_date": birth}
        for f in ("height_cm", "target_weight_kg"):
            if f in mapping:
                try:
                    v = float(clean_str(val(row, f)))
                    rec[f] = v if v > 0 else None
                except Exception:
                    rec[f] = None
        visit_date = parse_any_date(row[visit_col]) if visit_col is not None and visit_col < len(row) else ""
        gender = rec["gender"] or (gender_from_id_number(row[id_col]) if id_col is not None and id_col < len(row) else "")
        rec["gender"] = gender
        if pid in seen:
            prev = seen[pid]
            counts["duplicate_in_file"] += 1
            # 同一病患多列就診紀錄合併；姓名/生日/性別以最新就診日期那列為準（改名）
            if visit_date and visit_date >= prev["visit_date"]:
                if prev["rec"]["name"] != name:
                    prev["renamed_in_file"] = True
                prev["rec"]["name"] = name
                if birth:
                    prev["rec"]["birth_date"] = birth
                if gender:
                    prev["rec"]["gender"] = gender
                prev["visit_date"] = visit_date
            elif not visit_date and (prev["rec"]["name"] != name or (birth and prev["rec"]["birth_date"] and prev["rec"]["birth_date"] != birth)):
                counts["conflict"] += 1
                conflicts.append({"row": n, "patient_id": pid,
                                  "reason": "檔案內同一病歷號姓名/生日不一致且無就診日可判別（以第一筆為準）"})
            continue
        seen[pid] = {"rec": rec, "visit_date": visit_date, "renamed_in_file": False}
        out_rows.append(rec)
    if not is_reminder_file:
        # 全部列合併完成後才比對主檔：姓名已是最新就診姓名
        for rec in out_rows:
            pid = rec["patient_id"]
            if rec.get("gender"):
                counts["gender_from_id"] += 1
            else:
                counts["gender_unknown"] += 1
            old = existing.get(pid)
            if old is None:
                rec["_action"] = "insert"
                counts["insert"] += 1
                continue
            diffs = {}
            for f in ("name", "gender", "birth_date", "height_cm", "target_weight_kg"):
                new_v = rec.get(f)
                if new_v in ("", None):
                    continue
                if str(old.get(f) or "") != str(new_v):
                    diffs[f] = new_v
            birth_conflict = "birth_date" in diffs and bool(old.get("birth_date"))
            if birth_conflict:
                rec["_action"] = "conflict"
                rec["_diffs"] = diffs
                counts["conflict"] += 1
                conflicts.append({"row": 0, "patient_id": pid,
                                  "reason": "與現有資料不同：生日（預設不覆寫）"})
            elif diffs:
                rec["_action"] = "update"
                rec["_diffs"] = diffs
                counts["update"] += 1
                if "name" in diffs:
                    # 生日相同、姓名不同 = 病患改名，以最新就診姓名更新
                    counts["renamed"] += 1
            else:
                rec["_action"] = "unchanged"
                counts["unchanged"] += 1
    return {
        "import_type": "reminders" if is_reminder_file else "patients",
        "sheet": sname, "header_row": hidx + 1,
        "mapping": {**{f: headers[i] for f, i in mapping.items()},
                    **({"gender_source": headers[id_col] + "（判別性別，不儲存證號）"} if id_col is not None and "gender" not in mapping else {})},
        "ignored_columns": ignored,
        "sensitive_columns": [c for c in sensitive if id_col is None or c != headers[id_col]],
        "counts": counts, "rows": out_rows,
        "conflicts": conflicts[:200], "errors": errors[:200],
    }


def apply_import(conn, preview: dict, operator: str = "", overwrite_conflicts: bool = False):
    cur = conn.cursor()
    inserted = updated = skipped = 0
    if preview["import_type"] == "reminders":
        for rec in preview["rows"]:
            cur.execute(
                """SELECT 1 FROM patient_reminders WHERE patient_id=? AND item_name=?
                   AND exec_date_roc=? AND remind_days=? AND COALESCE(status,'pending')='pending'""",
                (rec["patient_id"], rec["item_name"], rec["exec_date_roc"], rec["remind_days"]))
            if cur.fetchone():
                skipped += 1
                continue
            cur.execute(
                """INSERT INTO patient_reminders
                   (patient_id, sort_order, is_enabled, item_name, action_label, exec_date_roc,
                    remind_days, advance_days, due_date, status, note, created_by, updated_by)
                   VALUES (?,?,1,?,?,?,?,?,?,'pending',?,?,?)""",
                (rec["patient_id"], 1, rec["item_name"], rec["action_label"], rec["exec_date_roc"],
                 rec["remind_days"], rec["advance_days"],
                 compute_due(rec["exec_date_roc"], rec["remind_days"]),
                 rec["note"], operator, operator))
            inserted += 1
    else:
        for rec in preview["rows"]:
            action = rec.get("_action")
            if action == "insert":
                cur.execute(
                    """INSERT INTO patients (patient_id, name, gender, birth_date, height_cm, target_weight_kg)
                       VALUES (?,?,?,?,?,?)""",
                    (rec["patient_id"], rec["name"], rec["gender"], rec["birth_date"],
                     rec.get("height_cm"), rec.get("target_weight_kg")))
                inserted += 1
            elif action == "update" or (action == "conflict" and overwrite_conflicts):
                diffs = rec.get("_diffs") or {}
                if not diffs:
                    skipped += 1
                    continue
                set_clause = ", ".join(f"{k}=?" for k in diffs)
                cur.execute(f"UPDATE patients SET {set_clause} WHERE patient_id=?",
                            list(diffs.values()) + [rec["patient_id"]])
                updated += 1
            else:
                skipped += 1
    conn.commit()
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


def backup_db_file(db_path: str, backup_dir: str, tag: str = "before_import") -> str:
    os.makedirs(backup_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = os.path.join(backup_dir, f"{tag}_{ts}.db")
    src = sqlite3.connect(db_path, timeout=15)
    try:
        out = sqlite3.connect(dst)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    return dst

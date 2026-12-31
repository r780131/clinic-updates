import os
import re
import sys
import traceback
import ctypes
import socket
import threading
import uvicorn
import sqlite3
import webbrowser
import shutil
import time
import atexit
import hashlib
import io
import json
import urllib.request
import zipfile
from datetime import datetime, timedelta, date
from fastapi import FastAPI, HTTPException, UploadFile, File, Header, Query, Request
from fastapi.responses import JSONResponse
import clinic_core as core
from fastapi.responses import HTMLResponse, FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, List, Dict, Any

APP_VERSION = "v7.45"
PORT = 8000

def find_available_port(start=8000, end=8010):
    import socket
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    return start

# 1. 防止無黑視窗模式下 sys.stdout/stderr 為 None 導致 Uvicorn 崩潰
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# 2. 鎖定執行檔或腳本所在目錄，確保資料庫與備份檔存放在同層資料夾
if getattr(sys, 'frozen', False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

DB_FILE = os.path.join(APP_DIR, "clinic_weight.db")
BACKUP_DIR = os.path.join(APP_DIR, "backups")
ERROR_LOG_FILE = os.path.join(APP_DIR, "error_log.txt")

# 同一資料夾只允許一套系統執行：8000 被占用自動跳埠後，
# 誤按兩次 start_system.bat 會在同一資料夾開出第二套、共用同一
# clinic_weight.db 與備份資料夾。鎖檔以作業系統檔案鎖判定，
# 程式關閉或當機後鎖自動釋放，不會留下假鎖；不同資料夾各有
# 自己的鎖檔，仍可同時執行並自動跳埠。
_instance_lock_handle = None
INSTANCE_LOCK_FILE = os.path.join(APP_DIR, ".clinic_instance.lock")
INSTANCE_INFO_FILE = os.path.join(APP_DIR, ".clinic_instance.port")

def acquire_instance_lock():
    """回傳 (是否取得鎖, 既有實例的埠號或 None)。"""
    global _instance_lock_handle
    try:
        handle = open(INSTANCE_LOCK_FILE, "a+", encoding="utf-8")
    except OSError:
        return True, None  # 鎖檔建不起來時不擋啟動，維持舊行為
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        for _ in range(10):  # 既有實例可能剛啟動、還沒寫入埠號
            try:
                port = int(open(INSTANCE_INFO_FILE, encoding="utf-8").read().strip())
                if 1 <= port <= 65535:
                    return False, port
            except (OSError, ValueError):
                pass
            time.sleep(0.2)
        return False, None
    _instance_lock_handle = handle
    return True, None

def record_instance_port(port):
    try:
        with open(INSTANCE_INFO_FILE, "w", encoding="utf-8") as f:
            f.write(str(port))
    except OSError:
        pass


# 備份必須涵蓋的所有核心資料表
ALL_CORE_TABLES = [
    "users",
    "medications",
    "patients",
    "records",
    "stored_med_logs",
    "patient_reminders",
    "settings",
    "reminder_templates",
    "import_logs",
]

# 寄存編號驗證規則：M/W/O + 3碼數字（001~999）+ 可選(-1 ~ -3)
STORAGE_CODE_PATTERN = re.compile(r"^([MWO])([0-9]{3})(-[1-3])?$")
STORAGE_PREFIX_MAP = {
    "M": ("loc_mounjaro", "猛健樂"),
    "W": ("loc_wegovy", "週纖達"),
    "O": ("loc_ozempic", "胰妥讚"),
}


def parse_base_storage_code(code: str) -> str:
    """將 'M001-2' 轉為基底位置 'M001'"""
    return code.strip().upper().split("-")[0]


def validate_storage_code(code: str, expected_prefix: str, med_label: str) -> str:
    """驗證單一寄存編號格式與前綴是否合法，回傳標準化大寫字串"""
    norm = (code or "").strip().upper()
    if not norm:
        return ""
    match = STORAGE_CODE_PATTERN.match(norm)
    if not match or match.group(1) != expected_prefix or int(match.group(2)) < 1:
        raise HTTPException(
            status_code=400,
            detail=f"{med_label}寄存位置編號格式錯誤「{norm}」！格式為 {expected_prefix}001~{expected_prefix}999 三碼數字（同位置可加 -1 ~ -3）"
        )
    return f"{expected_prefix}{int(match.group(2)):03d}{match.group(3) or ''}"


def show_fatal_error(title: str, msg: str):
    """發生嚴重錯誤時寫入日誌並跳出提示視窗，避免靜默退出"""
    try:
        with open(ERROR_LOG_FILE, "w", encoding="utf-8") as f:
            f.write(f"[{datetime.now()}] {title}\n{msg}\n")
    except Exception:
        pass
    print(f"[ERROR] {title}: {msg}")
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, msg, title, 0x10)
        except Exception:
            pass


def get_resource_path(relative_path: str) -> str:
    """取得開發環境或打包後的正確資源檔案路徑"""
    if getattr(sys, 'frozen', False):
        external_path = os.path.join(APP_DIR, relative_path)
        if os.path.exists(external_path):
            return external_path
        meipass_dir = getattr(sys, '_MEIPASS', APP_DIR)
        internal_path = os.path.join(meipass_dir, relative_path)
        if os.path.exists(internal_path):
            return internal_path
    return os.path.join(APP_DIR, relative_path)


def get_db():
    """
    統一資料庫連線函式
    1. timeout=10 : 遇寫入排隊時自動等待最多 10 秒重試，避免 database is locked 錯誤
    2. journal_mode=WAL : 啟用 Write-Ahead Logging 模式，允許讀寫同時並行
    """
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def _extract_token(authorization=None, x_auth_token=None, query_token=None) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return (x_auth_token or query_token or "").strip()


def authenticate(authorization=None, x_auth_token=None, query_token=None) -> Dict[str, Any]:
    """以登入 token 驗證身份（v7.43：不再信任前端送來的帳號名稱）。"""
    token = _extract_token(authorization, x_auth_token, query_token)
    if not token:
        raise HTTPException(status_code=401, detail="尚未登入或登入已逾時，請重新登入！")
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """SELECT u.username, u.role, u.is_active FROM sessions s
           JOIN users u ON u.username = s.username
           WHERE s.token_hash = ? AND s.expires_at > CURRENT_TIMESTAMP""",
        (core.token_hash(token),))
    row = cur.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=401, detail="登入已逾時或無效，請重新登入！")
    if row["is_active"] == 0:
        raise HTTPException(status_code=403, detail="該帳號已被停用！")
    return {"username": row["username"], "role": row["role"]}


def require_admin(authorization=None, x_auth_token=None, query_token=None) -> str:
    user = authenticate(authorization, x_auth_token, query_token)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="權限不足：僅限最高權限執行此功能！")
    return user["username"]

def ensure_column(cursor, table: str, column: str, definition: str):
    """安全檢查並自動補齊舊版資料庫缺少的欄位"""
    cursor.execute(f"PRAGMA table_info({table})")
    cols = [col[1] for col in cursor.fetchall()]
    if column not in cols:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db():
    conn = get_db()
    try:
        core.ensure_schema(conn)
    finally:
        conn.close()

def get_db_table_counts(db_path: str) -> Dict[str, int]:
    """統計指定資料庫檔案中所有核心資料表的筆數，確認資料完整備份"""
    counts: Dict[str, int] = {}
    if not os.path.exists(db_path):
        return counts
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        cursor = conn.cursor()
        for tbl in ALL_CORE_TABLES:
            try:
                cursor.execute(f"SELECT COUNT(*) FROM {tbl}")
                counts[tbl] = int(cursor.fetchone()[0])
            except Exception:
                counts[tbl] = -1
        conn.close()
    except Exception:
        pass
    return counts


def get_current_modules_summary() -> Dict[str, int]:
    """取得目前主資料庫五大模組統計數據供前端即時顯示"""
    summary = {
        "users_count": 0,
        "patients_count": 0,
        "records_count": 0,
        "medications_count": 0,
        "notes_patients_count": 0,
        "reminders_count": 0,
        "stored_med_patients_count": 0,
    }
    if not os.path.exists(DB_FILE):
        return summary
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM users")
        summary["users_count"] = int(cursor.fetchone()[0])

        cursor.execute("SELECT COUNT(*) FROM patients")
        summary["patients_count"] = int(cursor.fetchone()[0])

        cursor.execute("SELECT COUNT(*) FROM records")
        summary["records_count"] = int(cursor.fetchone()[0])

        cursor.execute("SELECT COUNT(*) FROM medications")
        summary["medications_count"] = int(cursor.fetchone()[0])

        cursor.execute("""
            SELECT COUNT(*) FROM patients
            WHERE (medical_history_text IS NOT NULL AND TRIM(medical_history_text) != '')
               OR (current_meds_text IS NOT NULL AND TRIM(current_meds_text) != '')
        """)
        summary["notes_patients_count"] = int(cursor.fetchone()[0])

        cursor.execute("SELECT COUNT(*) FROM patient_reminders")
        summary["reminders_count"] = int(cursor.fetchone()[0])

        cursor.execute("""
            SELECT COUNT(*) FROM patients
            WHERE stored_med_none = 0 AND (
                TRIM(COALESCE(stored_med1_name, '')) != '' OR
                TRIM(COALESCE(stored_med2_name, '')) != '' OR
                TRIM(COALESCE(stored_med3_name, '')) != '' OR
                TRIM(COALESCE(loc_mounjaro, '')) != '' OR
                TRIM(COALESCE(loc_wegovy, '')) != '' OR
                TRIM(COALESCE(loc_ozempic, '')) != ''
            )
        """)
        summary["stored_med_patients_count"] = int(cursor.fetchone()[0])
        conn.close()
    except Exception:
        pass
    return summary


def detect_backup_type(filename: str) -> str:
    """依據備份檔名識別備份類型標籤"""
    lower = filename.lower()
    if "_exit" in lower:
        return "關閉程式自動備份"
    if "_hourly" in lower:
        return "定時自動備份"
    if "_pre_restore" in lower:
        return "還原前保護備份"
    if "_manual" in lower:
        return "手動備份"
    return "手動備份"


def verify_sqlite_backup_integrity(db_path: str) -> bool:
    """檢查備份檔案的 SQLite 結構完整性及所有核心資料表是否齊全"""
    if not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
        return False
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        cursor = conn.cursor()
        cursor.execute("PRAGMA integrity_check;")
        res = cursor.fetchone()
        if not res or str(res[0]).lower() != "ok":
            conn.close()
            return False
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        existing_tables = {row[0] for row in cursor.fetchall()}
        conn.close()
        return all(tbl in existing_tables for tbl in ALL_CORE_TABLES)
    except Exception:
        return False


def _remove_wal_sidecars(db_path: str):
    """清除殘留的 SQLite WAL/SHM 暫存檔，防止還原後舊暫存覆蓋資料"""
    for suffix in ("-wal", "-shm"):
        sidecar = db_path + suffix
        if os.path.exists(sidecar):
            try:
                os.remove(sidecar)
            except Exception:
                pass


def create_timestamped_backup(tag: str = "manual") -> Optional[str]:
    """
    建立帶有日期時間與類型標籤檔名的完整資料庫備份：
    1. 先執行 WAL Checkpoint 將所有暫存交易寫入主檔
    2. 使用 SQLite online backup API 進行原子級完整快照備份
    3. 驗證備份檔完整性及 7 張核心資料表齊全
    """
    if not os.path.exists(DB_FILE):
        return None

    os.makedirs(BACKUP_DIR, exist_ok=True)
    now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"clinic_weight_backup_{now_str}_{tag}.db"
    filepath = os.path.join(BACKUP_DIR, filename)

    if os.path.exists(filepath):
        ms = int((time.time() % 1) * 1000)
        filename = f"clinic_weight_backup_{now_str}_{ms:03d}_{tag}.db"
        filepath = os.path.join(BACKUP_DIR, filename)

    try:
        src_conn = sqlite3.connect(DB_FILE, timeout=15)
        try:
            src_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            src_conn.commit()
        except Exception:
            pass

        dst_conn = sqlite3.connect(filepath)
        with dst_conn:
            src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode=DELETE;")
        dst_conn.commit()
        dst_conn.close()
        src_conn.close()

        if not verify_sqlite_backup_integrity(filepath):
            raise RuntimeError("Backup integrity check failed")

        # 自動清理過舊的自動備份（保留最新 30 份自動備份，手動備份完整保留）
        if tag in ("hourly", "exit"):
            auto_backups = sorted(
                f for f in os.listdir(BACKUP_DIR)
                if f.startswith("clinic_weight_backup_") and f.endswith(".db")
                and ("_hourly.db" in f or "_exit.db" in f)
            )
            if len(auto_backups) > 30:
                for old_f in auto_backups[:-30]:
                    try:
                        os.remove(os.path.join(BACKUP_DIR, old_f))
                    except Exception:
                        pass

        return filename
    except Exception:
        try:
            tmp_conn = sqlite3.connect(DB_FILE, timeout=15)
            tmp_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            tmp_conn.close()
        except Exception:
            pass
        try:
            shutil.copy2(DB_FILE, filepath)
            if verify_sqlite_backup_integrity(filepath):
                return filename
        except Exception:
            pass
        return None


def scan_valid_backups(clean_broken: bool = False) -> List[Dict[str, Any]]:
    """
    掃描 BACKUP_DIR 中真實存在的備份檔案：
    - 自動排除已不存在或大小為 0 的無效檔案
    - 若 clean_broken=True，順便清理磁碟上的 0 位元組壞檔與殘留暫存檔
    """
    os.makedirs(BACKUP_DIR, exist_ok=True)
    items: List[Dict[str, Any]] = []

    try:
        raw_files = sorted(os.listdir(BACKUP_DIR), reverse=True)
    except Exception:
        return items

    for fname in raw_files:
        fpath = os.path.join(BACKUP_DIR, fname)

        # 清理臨時上傳殘留檔
        if fname.startswith("_tmp_restore_"):
            if clean_broken and os.path.isfile(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass
            continue

        if not fname.endswith(".db"):
            continue

        # 嚴格確認檔案真實存在於磁碟中
        if not os.path.exists(fpath) or not os.path.isfile(fpath):
            continue

        try:
            stat = os.stat(fpath)
            if stat.st_size == 0:
                if clean_broken:
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
                continue

            items.append({
                "filename": fname,
                "backup_type": detect_backup_type(fname),
                "size_kb": round(stat.st_size / 1024, 1),
                "modified_at": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                "table_counts": get_db_table_counts(fpath),
            })
        except FileNotFoundError:
            continue
        except Exception:
            continue

    return items


def perform_exit_backup():
    """關閉伺服器時自動建立帶日期時間檔名的完整備份"""
    create_timestamped_backup(tag="exit")


def start_hourly_backup_thread():
    """每 1 小時自動建立帶日期時間檔名的完整備份"""
    def backup_loop():
        while True:
            time.sleep(3600)
            create_timestamped_backup(tag="hourly")
    t = threading.Thread(target=backup_loop, daemon=True)
    t.start()


app = FastAPI(title=f"安馨診所減重管理系統 API {APP_VERSION}")

PUBLIC_API_PATHS = {"/api/login", "/api/version", "/api/network-info"}
ADMIN_ONLY_PREFIXES = ("/api/admin/", "/api/users")


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in PUBLIC_API_PATHS:
        try:
            user = authenticate(
                request.headers.get("authorization"),
                request.headers.get("x-auth-token"),
                request.query_params.get("token"),
            )
        except HTTPException as e:
            return JSONResponse(status_code=e.status_code, content={"detail": e.detail})
        is_admin_area = path.startswith(ADMIN_ONLY_PREFIXES) or (
            path.startswith("/api/reminder_templates") and request.method != "GET") or (
            path == "/api/settings" and request.method != "GET") or (
            path.startswith("/api/medications") and request.method != "GET")
        if user["role"] == "kiosk" and not (
                path.startswith("/api/selfreg/") or path == "/api/logout"):
            return JSONResponse(status_code=403, content={
                "detail": "自助掛號帳號僅可使用自助掛號功能，無法瀏覽其他功能！"})
        if is_admin_area and user["role"] != "admin":
            return JSONResponse(status_code=403, content={"detail": "權限不足：僅限最高權限執行此功能！"})
        request.state.user = user
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class LoginSchema(BaseModel):
    username: str
    password: str


class VerifyUserSchema(BaseModel):
    username: str
    password: str


class UserSchema(BaseModel):
    username: str
    password: str
    role: str = "user"


class MedSchema(BaseModel):
    name: str


class MedUpdateSchema(BaseModel):
    name: str


class PatientSchema(BaseModel):
    patient_id: str
    name: str
    gender: Optional[str] = ""
    birth_date: Optional[str] = ""
    height_cm: Optional[float] = None
    target_weight_kg: Optional[float] = None
    stored_med_none: Optional[int] = 0
    stored_med1_name: Optional[str] = ""
    stored_med1_opened: Optional[int] = 0
    stored_med2_name: Optional[str] = ""
    stored_med2_qty: Optional[float] = 0.0
    stored_med3_name: Optional[str] = ""
    stored_med3_qty: Optional[float] = 0.0
    loc_mounjaro: Optional[str] = ""
    loc_wegovy: Optional[str] = ""
    loc_ozempic: Optional[str] = ""
    stored_med_locked: Optional[int] = 0
    show_stored_on_a4: Optional[int] = 1
    operator_username: Optional[str] = ""
    clear_sibling_bases: Optional[List[str]] = []
    confirm_changes: Optional[bool] = False


class ClearStorageSchema(BaseModel):
    patient_id: str
    prefix: str
    code: str
    clear_all: bool = False
    operator_username: Optional[str] = ""


class ReminderItemSchema(BaseModel):
    reminder_id: Optional[int] = None
    template_id: Optional[int] = None
    sort_order: int = 1
    is_enabled: int = 0
    item_name: str = ""
    action_label: str = ""
    exec_date_roc: str = ""
    remind_days: int = 0
    advance_days: Optional[int] = None
    status: str = "pending"
    note: str = ""


class ReminderTemplateSchema(BaseModel):
    item_name: str
    action_label: str = ""
    default_days: int = 30
    advance_days: int = 7


class ReminderCompleteSchema(BaseModel):
    create_next: bool = False
    note: str = ""


class ReminderSnoozeSchema(BaseModel):
    days: int = 7


class RegistrationCreateSchema(BaseModel):
    patient_id: str
    seq_no: Optional[int] = None
    note: str = ""
    reg_date: str = ""


class RegistrationPatchSchema(BaseModel):
    status: Optional[str] = None
    seq_no: Optional[int] = None
    note: Optional[str] = None


class QuickPassSchema(BaseModel):
    patient_id: str
    mark_registration_done: bool = False
    registration_id: Optional[int] = None


class SelfRegRegisterSchema(BaseModel):
    patient_id: str = ""
    birth: str = ""
    selected_index: Optional[int] = None


class SelfRegCancelSchema(BaseModel):
    registration_id: int
    birth: str = ""

class ChronicCreateSchema(BaseModel):
    patient_id: str
    start_date: str = ""
    total_days: int
    interval_days: Optional[int] = None
    note: str = ""
    replace_existing: bool = False
    coexist: bool = False


class SelfRegChronicSchema(BaseModel):
    registration_id: int
    chronic_id: int
    expected_seq: Optional[int] = None


class ChronicTakenSchema(BaseModel):
    expected_seq: Optional[int] = None


class ImportConfirmSchema(BaseModel):
    preview_id: str
    overwrite_conflicts: bool = False


class PatientNotesRemindersSchema(BaseModel):
    medical_history_text: Optional[str] = ""
    current_meds_text: Optional[str] = ""
    reminders: List[ReminderItemSchema] = []


class RecordSchema(BaseModel):
    patient_id: str
    record_date: str
    weight_kg: Optional[float] = None
    body_fat_pct: Optional[float] = None
    visceral_fat: Optional[float] = None
    skeletal_muscle_pct: Optional[float] = None
    body_age: Optional[int] = None
    bmr: Optional[int] = None
    bmi: Optional[float] = None
    waist_cm: Optional[float] = None
    medication: Optional[str] = ""
    dosage: Optional[float] = None
    unit: Optional[str] = "mg"
    injection_site: Optional[str] = ""
    site_confirmed: Optional[int] = 0
    doctor_notes: Optional[str] = ""
    sglt2_med: Optional[str] = "無"


class ExtraTestSchema(BaseModel):
    patient_id: str
    record_date: Optional[str] = ""
    injection_count: int
    sleep_ok: int = 0
    water_ok: int = 0
    protein_ok: int = 0
    exercise_ok: int = 0
    grip_kg: Optional[float] = None


class DeductStoredMedSchema(BaseModel):
    med_slot: int
    deduct_qty: float = 1.0
    operator_username: str


class SettingsSchema(BaseModel):
    line_template: Optional[str] = None
    line_overdue_days: Optional[str] = None
    reminder_advance_days: Optional[str] = None
    reminder_login_popup: Optional[str] = None
    update_manifest_url: Optional[str] = None
    update_github_token: Optional[str] = None


class DeleteBackupsBatchSchema(BaseModel):
    filenames: List[str]


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def _serve_frontend_html() -> str:
    for candidate in ("index.html", "Index.html", "index_11.html", "index_6.html"):
        html_path = get_resource_path(candidate)
        if os.path.exists(html_path):
            with open(html_path, "r", encoding="utf-8") as f:
                return f.read()
    return f"<h1>找不到 index.html 檔案</h1><p>請確認 index.html 是否已放入程式目錄中：{APP_DIR}</p>"


@app.get("/", response_class=HTMLResponse)
def get_web_app():
    return _serve_frontend_html()


@app.get("/index.html", response_class=HTMLResponse)
def get_web_app_alias():
    return _serve_frontend_html()


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


@app.get("/api/version")
def get_version():
    return {"version": APP_VERSION, "status": "ok"}


@app.get("/api/network-info")
def get_network_info():
    local_ip = get_local_ip()
    return {
        "local_url": f"http://127.0.0.1:{PORT}",
        "lan_url": f"http://{local_ip}:{PORT}",
        "ip": local_ip,
        "port": PORT
    }


@app.post("/api/login")
def login(data: LoginSchema):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE username = ?", (data.username.strip(),))
    user = cursor.fetchone()
    if not user or not core.verify_password(data.password, user["password"]):
        conn.close()
        raise HTTPException(status_code=401, detail="帳號或密碼錯誤！")
    if user["is_active"] == 0:
        conn.close()
        raise HTTPException(status_code=403, detail="該帳號已被『停用』，無法登入系統！請洽管理者。")
    if not user["password"].startswith("pbkdf2$"):
        cursor.execute("UPDATE users SET password=? WHERE username=?",
                       (core.hash_password(data.password), user["username"]))
    import secrets as _secrets
    token = _secrets.token_urlsafe(32)
    cursor.execute("DELETE FROM sessions WHERE expires_at <= CURRENT_TIMESTAMP")
    cursor.execute(
        "INSERT INTO sessions (token_hash, username, expires_at) VALUES (?,?, datetime('now','+12 hours'))",
        (core.token_hash(token), user["username"]))
    conn.commit()
    conn.close()
    return {"status": "success", "username": user["username"], "role": user["role"], "token": token}


@app.post("/api/logout")
def logout(authorization: Optional[str] = Header(default=None),
           x_auth_token: Optional[str] = Header(default=None)):
    token = _extract_token(authorization, x_auth_token)
    if token:
        conn = get_db()
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (core.token_hash(token),))
        conn.commit(); conn.close()
    return {"status": "success"}


@app.post("/api/verify_user")
def verify_user(data: VerifyUserSchema):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE username = ?", (data.username.strip(),))
    user = cursor.fetchone()
    conn.close()
    if not user or not core.verify_password(data.password, user["password"]):
        raise HTTPException(status_code=401, detail="帳號或密碼驗證失敗！無法解鎖變更。")
    if user["is_active"] == 0:
        raise HTTPException(status_code=403, detail="該驗證帳號已被『停用』，無法進行解鎖操作！")
    return {"status": "success", "username": user["username"], "role": user["role"]}


# ============================================================
# 遠端更新（檢查 manifest -> 下載更新包 -> SHA256 驗證 -> 備份舊程式 -> 覆蓋）
# manifest 範例: {"version":"v7.43","notes":"更新說明","url":"https://.../update.zip","sha256":"..."}
# ============================================================
UPDATE_ALLOWED_FILES = {"main.py", "Index.html", "index.html", "clinic_core.py",
                        "import_standalone.py", "requirements.txt", "README.txt",
                        "setup_env.bat", "start_system.bat", "run_importer_rescue.bat"}

def _version_tuple(v: str):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))) or (0,)

def _update_request(url: str, accept: str = "application/vnd.github+json"):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key='update_github_token'")
    row = cur.fetchone(); conn.close()
    # api.github.com contents API needs the raw media type to return file
    # bytes; raw.githubusercontent.com ignores Accept. Support both URL forms.
    if "api.github.com" in url:
        accept = "application/vnd.github.raw+json"
    headers = {"User-Agent": "ClinicWeightSystem-Updater", "Accept": accept}
    if row and row[0]:
        headers["Authorization"] = f"Bearer {row[0].strip()}"
    return urllib.request.Request(url, headers=headers)


def _update_error_hint(e: Exception) -> str:
    code = getattr(e, "code", None)
    if code in (401, 403):
        return "（權杖無效或權限不足：請確認權杖只選更新倉庫且 Contents 為 Read-only、未過期）"
    if code == 404:
        return "（找不到檔案：私人倉庫 404 通常是帳號/倉庫名/分支/檔名打錯，或權杖沒選到這個倉庫）"
    return ""

def _fetch_update_manifest():
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key='update_manifest_url'")
    row = cur.fetchone(); conn.close()
    url = (row[0] if row else "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="尚未設定更新來源網址（manifest URL），請先在系統更新卡片填入。")
    if not url.lower().startswith("https://"):
        raise HTTPException(status_code=400, detail="更新來源必須是 https 網址。")
    try:
        with urllib.request.urlopen(_update_request(url), timeout=20) as resp:
            manifest = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"無法讀取更新來源：{e}{_update_error_hint(e)}")
    if not manifest.get("version") or not ((manifest.get("url") and manifest.get("sha256")) or manifest.get("files")):
        raise HTTPException(status_code=502, detail="更新來源格式不完整（需 version，及 url/sha256 或 files 清單）。")
    return manifest

@app.get("/api/admin/update/check")
def check_update():
    manifest = _fetch_update_manifest()
    mv, cv = _version_tuple(manifest["version"]), _version_tuple(APP_VERSION)
    return {"current_version": APP_VERSION, "latest_version": manifest["version"],
            "has_update": mv > cv, "is_downgrade": mv < cv, "same_version": mv == cv,
            "notes": manifest.get("notes", "")}

class UpdateApplySchema(BaseModel):
    force: bool = False

@app.post("/api/admin/update/apply")
def apply_update(data: UpdateApplySchema = UpdateApplySchema()):
    manifest = _fetch_update_manifest()
    if not data.force and _version_tuple(manifest["version"]) <= _version_tuple(APP_VERSION):
        return {"status": "up_to_date", "current_version": APP_VERSION}
    # 收集要覆蓋的程式檔：files 清單模式（逐檔下載）或 zip 更新包模式
    payloads = {}
    if manifest.get("files"):
        for entry in manifest["files"]:
            name = os.path.basename(str(entry.get("path", "")))
            url = str(entry.get("url", ""))
            if name not in UPDATE_ALLOWED_FILES or not url.lower().startswith("https://"):
                raise HTTPException(status_code=400, detail=f"更新清單含有不允許的檔案，已取消：{name}")
            try:
                with urllib.request.urlopen(_update_request(url, "application/octet-stream"), timeout=60) as resp:
                    data = resp.read()
            except Exception as e:
                raise HTTPException(status_code=502, detail=f"{name} 下載失敗：{e}{_update_error_hint(e)}")
            if hashlib.sha256(data).hexdigest().lower() != str(entry.get("sha256", "")).lower():
                raise HTTPException(status_code=400, detail=f"{name} SHA256 驗證失敗，已取消更新。")
            payloads[name] = data
        if not payloads:
            raise HTTPException(status_code=400, detail="更新清單是空的，已取消更新。")
    else:
        url = str(manifest["url"])
        if not url.lower().startswith("https://"):
            raise HTTPException(status_code=400, detail="更新包必須是 https 網址。")
        try:
            with urllib.request.urlopen(_update_request(url, "application/octet-stream"), timeout=60) as resp:
                data = resp.read()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"更新包下載失敗：{e}{_update_error_hint(e)}")
        if hashlib.sha256(data).hexdigest().lower() != str(manifest["sha256"]).lower():
            raise HTTPException(status_code=400, detail="更新包 SHA256 驗證失敗，已取消更新。")
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except Exception:
            raise HTTPException(status_code=400, detail="更新包不是有效的 zip 檔。")
        names = [n for n in zf.namelist() if not n.endswith("/")]
        bad = [n for n in names if os.path.basename(n) not in UPDATE_ALLOWED_FILES or ".." in n]
        if bad or not names:
            raise HTTPException(status_code=400, detail=f"更新包含有不允許的檔案，已取消：{bad}")
        for n in names:
            payloads[os.path.basename(n)] = zf.read(n)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    backup_dir = os.path.join(base_dir, "backups", "program_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
    os.makedirs(backup_dir, exist_ok=True)
    for name in payloads:
        dst = os.path.join(base_dir, name)
        if os.path.exists(dst):
            shutil.copy2(dst, os.path.join(backup_dir, name))
    for name, data in payloads.items():
        with open(os.path.join(base_dir, name), "wb") as f:
            f.write(data)
    return {"status": "updated", "from_version": APP_VERSION,
            "to_version": manifest["version"], "backup_dir": backup_dir,
            "restart_required": True}

@app.get("/api/settings")
def get_settings():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT key, value FROM settings")
    rows = cursor.fetchall()
    conn.close()
    out = {r["key"]: r["value"] for r in rows if r["key"] != "update_github_token"}
    out["update_github_token_set"] = "1" if any(r["key"] == "update_github_token" and r["value"] for r in rows) else "0"
    return out


@app.post("/api/settings")
def update_settings(data: SettingsSchema):
    conn = get_db()
    cursor = conn.cursor()
    if data.line_template is not None:
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('line_template', ?)", (data.line_template,))
    if data.line_overdue_days is not None:
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('line_overdue_days', ?)", (data.line_overdue_days,))
    if data.update_github_token is not None and str(data.update_github_token).strip():
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('update_github_token', ?)", (str(data.update_github_token).strip(),))
    if data.update_manifest_url is not None and str(data.update_manifest_url).strip():
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('update_manifest_url', ?)", (str(data.update_manifest_url).strip(),))
    if data.reminder_advance_days is not None:
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('reminder_advance_days', ?)", (str(data.reminder_advance_days),))
    if data.reminder_login_popup is not None:
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('reminder_login_popup', ?)", (str(data.reminder_login_popup),))
    conn.commit()
    conn.close()
    return {"status": "success"}


# ============================================================
# 帳號管理 API（新增、停用/啟用僅限最高權限）
# ============================================================
@app.get("/api/users")
def get_users(authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    require_admin(authorization, x_auth_token)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT username, role, is_active, created_at FROM users ORDER BY username ASC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.post("/api/users")
def create_user(data: UserSchema, authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    require_admin(authorization, x_auth_token)
    role_val = data.role if data.role in ("admin", "user", "kiosk") else "user"
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO users (username, password, role, is_active) VALUES (?, ?, ?, 1)",
            (data.username.strip(), core.hash_password(data.password), role_val)
        )
        conn.commit()
    except Exception:
        conn.close()
        raise HTTPException(status_code=400, detail="帳號已存在或寫入失敗")
    conn.close()
    return {"status": "success"}


@app.post("/api/users/{username}/toggle_status")
def toggle_user_status(username: str, authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    require_admin(authorization, x_auth_token)
    if username == "010":
        raise HTTPException(status_code=400, detail="預設最高權限帳號 010 不可停用！")
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT is_active FROM users WHERE username = ?", (username,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="找不到該帳號")
    new_status = 0 if row["is_active"] == 1 else 1
    cursor.execute("UPDATE users SET is_active = ? WHERE username = ?", (new_status, username))
    conn.commit()
    conn.close()
    return {"status": "success", "is_active": new_status}


@app.delete("/api/users/{username}")
def delete_user(username: str, authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    require_admin(authorization, x_auth_token)
    if username == "010":
        raise HTTPException(status_code=400, detail="預設最高權限帳號 010 不可停用！")
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET is_active = 0 WHERE username = ?", (username,))
    conn.commit()
    conn.close()
    return {"status": "success", "message": "為維護藥品履歷與異動紀錄完整性，帳號不可刪除，已成功變更為『停用』狀態！"}


# 藥品品項選取列表 CRUD API
@app.get("/api/medications")
def get_medications():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, name FROM medications ORDER BY id ASC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.post("/api/medications")
def add_medication(data: MedSchema):
    name = data.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="藥品名稱不可空白！")
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO medications (name) VALUES (?)", (name,))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        raise HTTPException(status_code=400, detail="該藥品名稱已存在選取清單中！")
    conn.close()
    return {"status": "success"}


@app.put("/api/medications/{med_id}")
def update_medication(med_id: int, data: MedUpdateSchema):
    name = data.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="藥品名稱不可空白！")
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("UPDATE medications SET name = ? WHERE id = ?", (name, med_id))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        raise HTTPException(status_code=400, detail="改後的藥品名稱與現有項目重複！")
    conn.close()
    return {"status": "success"}


@app.delete("/api/medications/{med_id}")
def delete_medication(med_id: int):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM medications WHERE id = ?", (med_id,))
    conn.commit()
    conn.close()
    return {"status": "success"}


# ============================================================
# 寄存位置自動配號、同位置子編號檢查與連動清空 API
# ============================================================
@app.get("/api/storage/next/{prefix}")
def get_next_storage_code(prefix: str):
    prefix = prefix.upper().strip()
    if prefix not in STORAGE_PREFIX_MAP:
        raise HTTPException(status_code=400, detail="無效的藥品代碼，僅限 M (猛健樂) / W (週纖達) / O (胰妥讚)")

    col_name, med_label = STORAGE_PREFIX_MAP[prefix]
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(f"SELECT {col_name} FROM patients WHERE {col_name} IS NOT NULL AND {col_name} != ''")
    rows = cursor.fetchall()
    conn.close()

    used_numbers = set()
    for row in rows:
        code = (row[col_name] or "").strip().upper()
        match = STORAGE_CODE_PATTERN.match(code)
        if match and match.group(1) == prefix:
            used_numbers.add(int(match.group(2)))

    for num in range(1, 1000):
        if num not in used_numbers:
            return {"next_code": f"{prefix}{num:03d}"}

    raise HTTPException(status_code=409, detail=f"{med_label} ({prefix}001~{prefix}999) 寄存位置已全部額滿！")


@app.get("/api/storage/check")
def check_storage_code_bound(prefix: str, code: str, exclude_pid: str = ""):
    """v7.45：手動填寄存編號離開欄位時檢查是否已被其他病患綁定。"""
    prefix = prefix.upper().strip()
    norm_code = (code or "").upper().strip()
    if prefix not in STORAGE_PREFIX_MAP or not norm_code:
        return {"bound": False}
    col_name, med_label = STORAGE_PREFIX_MAP[prefix]
    conn = get_db(); cursor = conn.cursor()
    cursor.execute(f"SELECT patient_id, name FROM patients WHERE {col_name} = ? AND patient_id != ?",
                   (norm_code, core.clean_patient_id(exclude_pid or "")))
    dup = cursor.fetchone(); conn.close()
    if dup:
        return {"bound": True, "code": norm_code, "patient_id": dup["patient_id"], "name": dup["name"],
                "message": f"此號碼已綁定：病歷號 {dup['patient_id']}（{dup['name']}）"}
    return {"bound": False, "code": norm_code}


@app.get("/api/storage/siblings")
def check_storage_siblings(prefix: str, code: str, exclude_pid: str = ""):
    prefix = prefix.upper().strip()
    norm_code = (code or "").upper().strip()
    if prefix not in STORAGE_PREFIX_MAP or not norm_code:
        return {"has_siblings": False, "base_code": "", "siblings": []}

    col_name, med_label = STORAGE_PREFIX_MAP[prefix]
    base_code = parse_base_storage_code(norm_code)

    if norm_code != base_code:
        return {"has_siblings": False, "base_code": base_code, "siblings": []}

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT patient_id, name, {col_name} AS storage_code FROM patients WHERE {col_name} LIKE ? AND patient_id != ? ORDER BY {col_name} ASC",
        (f"{base_code}-%", exclude_pid.strip())
    )
    rows = cursor.fetchall()
    conn.close()

    return {
        "has_siblings": len(rows) > 0,
        "base_code": base_code,
        "med_label": med_label,
        "siblings": [dict(r) for r in rows]
    }


@app.post("/api/storage/clear")
def clear_storage_slot(data: ClearStorageSchema):
    prefix = data.prefix.upper().strip()
    norm_code = (data.code or "").upper().strip()
    if prefix not in STORAGE_PREFIX_MAP:
        raise HTTPException(status_code=400, detail="無效的藥品代碼")

    col_name, med_label = STORAGE_PREFIX_MAP[prefix]
    base_code = parse_base_storage_code(norm_code) if norm_code else ""
    pid = core.clean_patient_id(data.patient_id or "")

    conn = get_db()
    cursor = conn.cursor()

    if pid:
        cursor.execute(f"UPDATE patients SET {col_name} = '' WHERE patient_id = ?", (pid,))
        if data.operator_username and norm_code:
            cursor.execute(
                "INSERT INTO stored_med_logs (patient_id, username, detail) VALUES (?, ?, ?)",
                (pid, data.operator_username, f"【清空寄存位置】{med_label}位置 {norm_code} 已清空")
            )

    released_base = None
    if data.clear_all and base_code:
        cursor.execute(
            f"SELECT patient_id, {col_name} AS storage_code FROM patients WHERE {col_name} = ? OR {col_name} LIKE ?",
            (base_code, f"{base_code}-%")
        )
        affected = cursor.fetchall()
        cursor.execute(
            f"UPDATE patients SET {col_name} = '' WHERE {col_name} = ? OR {col_name} LIKE ?",
            (base_code, f"{base_code}-%")
        )
        if data.operator_username:
            for row in affected:
                cursor.execute(
                    "INSERT INTO stored_med_logs (patient_id, username, detail) VALUES (?, ?, ?)",
                    (row["patient_id"], data.operator_username, f"【連動清空釋放】隨主編號 {base_code} 清空，同步清除 {row['storage_code']}")
                )
        released_base = base_code

    conn.commit()
    conn.close()
    return {"status": "success", "released_base": released_base}


def _build_birth_candidates(ad_year: int, month: str, day: str) -> list:
    """產生西元與民國生日在資料庫中可能儲存的多種格式以利精準比對"""
    candidates = set()
    roc_year = ad_year - 1911
    for sep in (".", "-", "/", ""):
        candidates.add(f"{ad_year:04d}{sep}{month}{sep}{day}")
        if roc_year > 0:
            candidates.add(f"{roc_year:03d}{sep}{month}{sep}{day}")
            candidates.add(f"{roc_year}{sep}{month}{sep}{day}")
    return list(candidates)


@app.get("/api/patients")
def search_patients(q: str = ""):
    conn = get_db()
    cursor = conn.cursor()
    q_clean = (q or "").strip()
    q_padded = core.clean_patient_id(q_clean)
    if not q_clean:
        conn.close()
        return []

    rows = []
    if re.match(r"^\d{6}$", q_clean):
        stripped_num = q_clean.lstrip("0") or "0"
        like_str = f"%{q_clean}%"
        cursor.execute(
            """SELECT * FROM patients
               WHERE patient_id = ? OR LTRIM(patient_id, '0') = ? OR patient_id LIKE ?
               ORDER BY
                 CASE
                   WHEN patient_id = ? THEN 0
                   WHEN LTRIM(patient_id, '0') = ? THEN 1
                   ELSE 2
                 END,
                 CAST(patient_id AS INTEGER) ASC,
                 patient_id ASC
               LIMIT 50""",
            (q_padded, stripped_num, like_str, q_padded, stripped_num)
        )
        rows = cursor.fetchall()
        if not rows:
            try:
                ad_y = int(q_clean[:2]) + 1911
                mm, dd = q_clean[2:4], q_clean[4:6]
                cands = _build_birth_candidates(ad_y, mm, dd)
                ph = ",".join("?" for _ in cands)
                cursor.execute(
                    f"SELECT * FROM patients WHERE birth_date IN ({ph}) ORDER BY CAST(patient_id AS INTEGER) ASC LIMIT 50",
                    cands
                )
                rows = cursor.fetchall()
            except Exception:
                pass

    elif re.match(r"^\d{7}$", q_clean):
        ad_y = int(q_clean[:3]) + 1911
        mm, dd = q_clean[3:5], q_clean[5:7]
        cands = _build_birth_candidates(ad_y, mm, dd)
        ph = ",".join("?" for _ in cands)
        cursor.execute(
            f"""SELECT * FROM patients
                WHERE birth_date IN ({ph})
                ORDER BY CAST(patient_id AS INTEGER) ASC, patient_id ASC
                LIMIT 50""",
            cands
        )
        rows = cursor.fetchall()
        if not rows:
            like_str = f"%{q_clean}%"
            cursor.execute(
                "SELECT * FROM patients WHERE birth_date LIKE ? OR patient_id LIKE ? ORDER BY CAST(patient_id AS INTEGER) ASC LIMIT 50",
                (like_str, like_str)
            )
            rows = cursor.fetchall()

    elif re.match(r"^\d{8}$", q_clean):
        ad_y = int(q_clean[:4])
        mm, dd = q_clean[4:6], q_clean[6:8]
        cands = _build_birth_candidates(ad_y, mm, dd)
        ph = ",".join("?" for _ in cands)
        cursor.execute(
            f"""SELECT * FROM patients
                WHERE birth_date IN ({ph})
                ORDER BY CAST(patient_id AS INTEGER) ASC, patient_id ASC
                LIMIT 50""",
            cands
        )
        rows = cursor.fetchall()
        if not rows:
            like_str = f"%{q_clean}%"
            cursor.execute(
                "SELECT * FROM patients WHERE birth_date LIKE ? OR patient_id LIKE ? ORDER BY CAST(patient_id AS INTEGER) ASC LIMIT 50",
                (like_str, like_str)
            )
            rows = cursor.fetchall()

    elif q_clean.isdigit():
        stripped_num = q_clean.lstrip("0") or "0"
        like_str = f"%{q_clean}%"
        cursor.execute(
            """SELECT * FROM patients
               WHERE patient_id = ? OR LTRIM(patient_id, '0') = ? OR patient_id LIKE ?
               ORDER BY
                 CASE
                   WHEN patient_id = ? THEN 0
                   WHEN LTRIM(patient_id, '0') = ? THEN 1
                   ELSE 2
                 END,
                 CAST(patient_id AS INTEGER) ASC,
                 patient_id ASC
               LIMIT 50""",
            (q_padded, stripped_num, like_str, q_padded, stripped_num)
        )
        rows = cursor.fetchall()

    else:
        like_str = f"%{q_clean}%"
        prefix_str = f"{q_clean}%"
        cursor.execute(
            """SELECT * FROM patients
               WHERE name LIKE ?
               ORDER BY
                 CASE
                   WHEN name = ? THEN 0
                   WHEN name LIKE ? THEN 1
                   ELSE 2
                 END,
                 CAST(patient_id AS INTEGER) ASC,
                 patient_id ASC
               LIMIT 50""",
            (like_str, q_clean, prefix_str)
        )
        rows = cursor.fetchall()
        if not rows:
            cursor.execute(
                """SELECT * FROM patients
                   WHERE patient_id LIKE ? OR birth_date LIKE ?
                   ORDER BY CAST(patient_id AS INTEGER) ASC, patient_id ASC
                   LIMIT 50""",
                (like_str, like_str)
            )
            rows = cursor.fetchall()

    conn.close()
    return [dict(r) for r in rows]


@app.get("/api/patients_all")
def get_all_patients():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT p.*, 
               COUNT(r.record_id) as record_count, 
               MAX(r.record_date) as last_date,
               MAX(CASE WHEN r.injection_site IS NOT NULL AND r.injection_site != '' THEN r.record_date END) as last_injection_date
        FROM patients p
        LEFT JOIN records r ON p.patient_id = r.patient_id
        GROUP BY p.patient_id
        ORDER BY CAST(p.patient_id AS INTEGER) ASC, p.patient_id ASC
    """)
    patients = [dict(r) for r in cursor.fetchall()]

    # 撈取所有病患提示項目，附加給病患列表顯示狀態色點提示
    cursor.execute("""
        SELECT reminder_id, patient_id, sort_order, is_enabled, item_name, action_label, exec_date_roc, remind_days, advance_days, due_date, status, note, template_id
        FROM patient_reminders
        ORDER BY sort_order ASC, reminder_id ASC
    """)
    rem_map: Dict[str, List[Dict[str, Any]]] = {}
    for rem in cursor.fetchall():
        d = dict(rem)
        rem_map.setdefault(d["patient_id"], []).append(d)

    conn.close()

    for p in patients:
        p["reminders"] = rem_map.get(p["patient_id"], [])

    return patients


@app.get("/api/reminders_all")
def get_all_reminders():
    """取得所有病患的執行項目提示清單（供『病歷提示過濾』功能頁依自訂日期與條件篩選）"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT pr.reminder_id,
               pr.patient_id,
               pr.sort_order,
               pr.is_enabled,
               pr.item_name,
               pr.action_label,
               pr.exec_date_roc,
               pr.remind_days,
               pr.advance_days,
               pr.due_date,
               pr.status,
               pr.note,
               pr.template_id,
               p.name,
               p.gender,
               p.birth_date,
               p.medical_history_text,
               p.current_meds_text
        FROM patient_reminders pr
        INNER JOIN patients p ON pr.patient_id = p.patient_id
        ORDER BY CAST(p.patient_id AS INTEGER) ASC, p.patient_id ASC, pr.sort_order ASC, pr.reminder_id ASC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.get("/api/patients_filter_report")
def get_patients_filter_report():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT p.patient_id, p.name, p.birth_date, p.height_cm, p.target_weight_kg,
               (SELECT r1.weight_kg FROM records r1 WHERE r1.patient_id = p.patient_id ORDER BY r1.record_date DESC LIMIT 1) as latest_weight,
               (SELECT r2.record_date FROM records r2 WHERE r2.patient_id = p.patient_id AND r2.injection_site IS NOT NULL AND r2.injection_site != '' ORDER BY r2.record_date DESC LIMIT 1) as last_injection_date,
               (SELECT MAX(r3.record_date) FROM records r3 WHERE r3.patient_id = p.patient_id) as last_visit_date
        FROM patients p
        ORDER BY CAST(p.patient_id AS INTEGER) ASC, p.patient_id ASC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.get("/api/patients/by_birth")
def patients_by_birth(birth: str = Query(default="")):
    """以生日查病患（民國/西元多格式），供掛號頁生日掛號。"""
    norm = core.parse_any_date(birth)
    if not norm:
        raise HTTPException(status_code=400, detail="生日格式無法判別，請輸入如 0500101、500101、19610101 或 50/01/01")
    conn = get_db()
    rows = conn.execute(
        "SELECT patient_id, name, gender, birth_date FROM patients WHERE birth_date IS NOT NULL AND birth_date<>''"
    ).fetchall()
    conn.close()
    matched = [dict(r) for r in rows if core.parse_any_date(r["birth_date"]) == norm]
    matched.sort(key=lambda r: (str(r["patient_id"])))
    return {"birth": norm, "total": len(matched), "items": matched[:50],
            "truncated": len(matched) > 50}

@app.get("/api/patients/{patient_id}")
def get_patient_detail(patient_id: str):
    patient_id = core.clean_patient_id(patient_id)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM patients WHERE patient_id = ?", (patient_id,))
    patient = cursor.fetchone()
    if not patient:
        conn.close()
        raise HTTPException(status_code=404, detail="找不到該病患")

    cursor.execute("SELECT * FROM records WHERE patient_id = ? ORDER BY record_date ASC", (patient_id,))
    records = cursor.fetchall()

    cursor.execute(
        "SELECT * FROM patient_reminders WHERE patient_id = ? ORDER BY sort_order ASC, reminder_id ASC",
        (patient_id,)
    )
    reminders = cursor.fetchall()
    cursor.execute(
        "SELECT * FROM extra_tests WHERE patient_id = ? ORDER BY record_date ASC",
        (patient_id,)
    )
    extra_tests = cursor.fetchall()
    chronic = [ _chronic_info(r) for r in cursor.execute(
        "SELECT * FROM chronic_prescriptions WHERE patient_id=? ORDER BY id DESC",
        (patient_id,)).fetchall()]
    conn.close()

    return {
        "patient": dict(patient),
        "records": [dict(r) for r in records],
        "reminders": [dict(rem) for rem in reminders],
        "extra_tests": [dict(t) for t in extra_tests],
        "chronic_prescriptions": chronic
    }


# ============================================================
# 病患疾病/目前用藥純文字記錄 與 執行項目提醒 API
# ============================================================
@app.post("/api/patients/{patient_id}/notes_reminders")
def save_patient_notes_and_reminders(patient_id: str, data: PatientNotesRemindersSchema, request: Request):
    pid = core.clean_patient_id(patient_id)
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT patient_id FROM patients WHERE patient_id = ?", (pid,))
    if not cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="找不到該病患基本資料，請先輸入病歷號與姓名並儲存病患資料！")
    cursor.execute(
        "UPDATE patients SET medical_history_text = ?, current_meds_text = ? WHERE patient_id = ?",
        (data.medical_history_text or "", data.current_meds_text or "", pid))
    # 既有提示：保留未出現在本次清單中的已完成/已取消歷史，不直接全刪
    cursor.execute("SELECT reminder_id, status FROM patient_reminders WHERE patient_id=?", (pid,))
    existing = {r["reminder_id"]: (r["status"] or "pending") for r in cursor.fetchall()}
    kept_ids = set()
    seen_keys = set()
    for idx, item in enumerate(data.reminders, start=1):
        item_name = (item.item_name or "").strip()
        exec_roc = (item.exec_date_roc or "").strip()
        days = int(item.remind_days or 0)
        key = (item_name, exec_roc, days, (item.action_label or "").strip())
        if item_name and key in seen_keys and (item.status or "pending") == "pending":
            continue  # 同病患同項目同日期去重
        seen_keys.add(key)
        due = core.compute_due(exec_roc, days)
        status = item.status if item.status in ("pending", "done", "cancelled") else "pending"
        if item.reminder_id and item.reminder_id in existing:
            kept_ids.add(item.reminder_id)
            cursor.execute(
                """UPDATE patient_reminders SET sort_order=?, is_enabled=?, item_name=?,
                   action_label=?, exec_date_roc=?, remind_days=?, advance_days=?, due_date=?,
                   status=?, note=?, template_id=?, updated_by=?, updated_at=CURRENT_TIMESTAMP
                   WHERE reminder_id=? AND patient_id=?""",
                (idx, 1 if item.is_enabled else 0, item_name, (item.action_label or "").strip(),
                 exec_roc, days, item.advance_days, due, status, (item.note or "").strip(),
                 item.template_id, operator, item.reminder_id, pid))
        else:
            cursor.execute(
                """INSERT INTO patient_reminders
                   (patient_id, sort_order, is_enabled, item_name, action_label, exec_date_roc,
                    remind_days, advance_days, due_date, status, note, template_id, created_by, updated_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, idx, 1 if item.is_enabled else 0, item_name, (item.action_label or "").strip(),
                 exec_roc, days, item.advance_days, due, status, (item.note or "").strip(),
                 item.template_id, operator, operator))
            kept_ids.add(cursor.lastrowid)
    # 本次清單移除的 pending 提示才刪除；done/cancelled 歷史保留
    for rid, st in existing.items():
        if rid not in kept_ids and st == "pending":
            cursor.execute("DELETE FROM patient_reminders WHERE reminder_id=?", (rid,))
    conn.commit()
    cursor.execute("SELECT * FROM patient_reminders WHERE patient_id=? ORDER BY sort_order, reminder_id", (pid,))
    reminders = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return {"status": "success", "message": "病患資訊記錄與執行項目提醒已儲存！", "reminders": reminders}

@app.post("/api/patients/{patient_id}/deduct_stored")
def deduct_patient_stored_med(patient_id: str, data: DeductStoredMedSchema):
    patient_id = core.clean_patient_id(patient_id)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM patients WHERE patient_id = ?", (patient_id,))
    patient = cursor.fetchone()
    if not patient:
        conn.close()
        raise HTTPException(status_code=404, detail="找不到該病患")

    log_msg = ""
    if data.med_slot == 2:
        cur_qty = float(patient["stored_med2_qty"] or 0)
        med_name = patient["stored_med2_name"]
        if cur_qty <= 0:
            conn.close()
            raise HTTPException(status_code=400, detail="『未開封(一)』庫存已無數量可扣減！")
        new_qty = max(0.0, cur_qty - data.deduct_qty)
        cursor.execute("UPDATE patients SET stored_med2_qty = ? WHERE patient_id = ?", (new_qty, patient_id))
        log_msg = f"【醫師診間扣減庫存】未開封一 ({med_name}) 扣減 {data.deduct_qty} 瓶，剩餘 {new_qty} 瓶"
    elif data.med_slot == 3:
        cur_qty = float(patient["stored_med3_qty"] or 0)
        med_name = patient["stored_med3_name"]
        if cur_qty <= 0:
            conn.close()
            raise HTTPException(status_code=400, detail="『未開封(二)』庫存已無數量可扣減！")
        new_qty = max(0.0, cur_qty - data.deduct_qty)
        cursor.execute("UPDATE patients SET stored_med3_qty = ? WHERE patient_id = ?", (new_qty, patient_id))
        log_msg = f"【醫師診間扣減庫存】未開封二 ({med_name}) 扣減 {data.deduct_qty} 瓶，剩餘 {new_qty} 瓶"
    else:
        conn.close()
        raise HTTPException(status_code=400, detail="無效的寄存藥品欄位編號！")

    cursor.execute(
        "INSERT INTO stored_med_logs (patient_id, username, detail) VALUES (?, ?, ?)",
        (patient_id, data.operator_username, log_msg)
    )

    conn.commit()
    conn.close()
    return {"status": "success", "message": log_msg}


@app.get("/api/stored_med_logs/{patient_id}")
def get_stored_med_logs(patient_id: str):
    patient_id = core.clean_patient_id(patient_id)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM stored_med_logs WHERE patient_id = ? ORDER BY change_date DESC", (patient_id,))
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.post("/api/patients")
def create_patient(data: PatientSchema):
    """
    新增或修改病患資料：
    只需輸入『病歷號』與『姓名』即可直接存檔，其餘性別、生日、身高、目標體重、寄存藥品等欄位皆可後續再補全。
    """
    pid = core.clean_patient_id(data.patient_id or "")
    pname = (data.name or "").strip()
    if not pid or not pname:
        raise HTTPException(status_code=400, detail="新增或修改病患資料時，『病歷號』與『姓名』為必填欄位！")

    loc_m = validate_storage_code(data.loc_mounjaro, "M", "猛健樂")
    loc_w = validate_storage_code(data.loc_wegovy, "W", "週纖達")
    loc_o = validate_storage_code(data.loc_ozempic, "O", "胰妥讚")

    conn = get_db()
    cursor = conn.cursor()

    checks = [
        ("loc_mounjaro", loc_m, "猛健樂"),
        ("loc_wegovy", loc_w, "週纖達"),
        ("loc_ozempic", loc_o, "胰妥讚"),
    ]
    for col_name, code_val, med_label in checks:
        if code_val:
            cursor.execute(
                f"SELECT patient_id, name FROM patients WHERE {col_name} = ? AND patient_id != ?",
                (code_val, pid)
            )
            dup = cursor.fetchone()
            if dup:
                conn.close()
                base_c = parse_base_storage_code(code_val)
                raise HTTPException(
                    status_code=409,
                    detail=f"{med_label}寄存編號「{code_val}」此號碼已綁定：病歷號 {dup['patient_id']}（{dup['name']}），不可重複！若為同一位置請改用 {base_c}-1 ~ -3"
                )

    gender_val = (data.gender or "").strip()
    birth_val = (data.birth_date or "").strip()
    height_val = data.height_cm if (data.height_cm is not None and data.height_cm > 0) else None
    target_w_val = data.target_weight_kg if (data.target_weight_kg is not None and data.target_weight_kg > 0) else None

    # v7.44：已存在病患資料被修改時，後端比對 DB 現值，未確認先回變更清單不存
    if not data.confirm_changes:
        cursor.execute("SELECT * FROM patients WHERE patient_id = ?", (pid,))
        existing = cursor.fetchone()
        if existing:
            ex = dict(existing)
            def _fmt(v, col=None):
                if col == "gender":
                    return {"male": "男", "female": "女", "男": "男", "女": "女"}.get(str(v or ""), str(v or ""))
                if v is None or v == "":
                    return ""
                if isinstance(v, float) and v == int(v):
                    return str(int(v))
                return str(v)
            new_vals = [
                ("name", "姓名", pname), ("gender", "性別", gender_val),
                ("birth_date", "生日", birth_val), ("height_cm", "身高(cm)", height_val),
                ("target_weight_kg", "減重目標(kg)", target_w_val),
                ("stored_med_none", "寄存藥品-無", data.stored_med_none or 0),
                ("stored_med1_name", "寄存1.已開封品項", (data.stored_med1_name or "").strip()),
                ("stored_med2_name", "寄存2.未開封品項", (data.stored_med2_name or "").strip()),
                ("stored_med2_qty", "寄存2.數量", data.stored_med2_qty or 0.0),
                ("stored_med3_name", "寄存3.未開封品項", (data.stored_med3_name or "").strip()),
                ("stored_med3_qty", "寄存3.數量", data.stored_med3_qty or 0.0),
                ("loc_mounjaro", "猛健樂寄存位置", loc_m), ("loc_wegovy", "週纖達寄存位置", loc_w),
                ("loc_ozempic", "胰妥讚寄存位置", loc_o),
                ("stored_med_locked", "寄存勾選鎖定", data.stored_med_locked or 0),
                ("show_stored_on_a4", "寄存呈現在A4右上角", 1 if data.show_stored_on_a4 is None else data.show_stored_on_a4),
            ]
            changes = []
            for col, label, nv in new_vals:
                ov = ex.get(col)
                # 數值欄 None/0 視同未填，避免誤報
                if col in ("height_cm", "target_weight_kg", "stored_med2_qty", "stored_med3_qty"):
                    if (ov or 0) == (nv or 0):
                        continue
                elif _fmt(ov, col) == _fmt(nv, col):
                    continue
                changes.append({"field": col, "label": label, "before": _fmt(ov, col), "after": _fmt(nv, col)})
            if changes:
                conn.close()
                return {"status": "confirm_required", "patient_id": pid, "changes": changes}

    cursor.execute("""
        INSERT INTO patients (patient_id, name, gender, birth_date, height_cm, target_weight_kg,
                              stored_med_none, stored_med1_name, stored_med1_opened, 
                              stored_med2_name, stored_med2_qty, stored_med3_name, stored_med3_qty,
                              loc_mounjaro, loc_wegovy, loc_ozempic,
                              stored_med_locked, show_stored_on_a4)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(patient_id) DO UPDATE SET
            name=excluded.name,
            gender=excluded.gender,
            birth_date=excluded.birth_date,
            height_cm=excluded.height_cm,
            target_weight_kg=excluded.target_weight_kg,
            stored_med_none=excluded.stored_med_none,
            stored_med1_name=excluded.stored_med1_name,
            stored_med1_opened=excluded.stored_med1_opened,
            stored_med2_name=excluded.stored_med2_name,
            stored_med2_qty=excluded.stored_med2_qty,
            stored_med3_name=excluded.stored_med3_name,
            stored_med3_qty=excluded.stored_med3_qty,
            loc_mounjaro=excluded.loc_mounjaro,
            loc_wegovy=excluded.loc_wegovy,
            loc_ozempic=excluded.loc_ozempic,
            stored_med_locked=excluded.stored_med_locked,
            show_stored_on_a4=excluded.show_stored_on_a4
    """, (
        pid, pname, gender_val, birth_val, height_val, target_w_val,
        data.stored_med_none or 0,
        (data.stored_med1_name or "").strip(),
        data.stored_med1_opened or 0,
        (data.stored_med2_name or "").strip(),
        data.stored_med2_qty or 0.0,
        (data.stored_med3_name or "").strip(),
        data.stored_med3_qty or 0.0,
        loc_m, loc_w, loc_o,
        data.stored_med_locked or 0,
        1 if data.show_stored_on_a4 is None else data.show_stored_on_a4
    ))

    if data.clear_sibling_bases:
        for base_code in data.clear_sibling_bases:
            b = (base_code or "").strip().upper()
            if b and b[0] in STORAGE_PREFIX_MAP:
                col_name, _ = STORAGE_PREFIX_MAP[b[0]]
                cursor.execute(
                    f"SELECT patient_id, {col_name} AS storage_code FROM patients WHERE {col_name} LIKE ? AND patient_id != ?",
                    (f"{b}-%", pid)
                )
                siblings = cursor.fetchall()
                cursor.execute(
                    f"UPDATE patients SET {col_name} = '' WHERE {col_name} LIKE ? AND patient_id != ?",
                    (f"{b}-%", pid)
                )
                if data.operator_username:
                    for s in siblings:
                        cursor.execute(
                            "INSERT INTO stored_med_logs (patient_id, username, detail) VALUES (?, ?, ?)",
                            (s["patient_id"], data.operator_username, f"【連動清空釋放】隨主編號 {b} 清空，同步清除 {s['storage_code']}")
                        )

    if data.operator_username:
        detail_items = []
        if data.stored_med_none:
            detail_items.append("寄存狀態: 設定為『無』")
        else:
            if data.stored_med1_name:
                detail_items.append(f"1.已開封: {data.stored_med1_name}")
            if data.stored_med2_name:
                detail_items.append(f"2.未開封: {data.stored_med2_name} ({data.stored_med2_qty}個)")
            if data.stored_med3_name:
                detail_items.append(f"3.未開封: {data.stored_med3_name} ({data.stored_med3_qty}個)")
            if loc_m:
                detail_items.append(f"猛健樂位置: {loc_m}")
            if loc_w:
                detail_items.append(f"週纖達位置: {loc_w}")
            if loc_o:
                detail_items.append(f"胰妥讚位置: {loc_o}")

        if detail_items or data.stored_med_locked:
            log_detail = "【儲存/鎖定寄存藥品】" + (", ".join(detail_items) if detail_items else "未設定寄存品項")
            if data.stored_med_locked:
                log_detail += " (狀態: 已勾選鎖定)"

            cursor.execute(
                "INSERT INTO stored_med_logs (patient_id, username, detail) VALUES (?, ?, ?)",
                (pid, data.operator_username, log_detail)
            )

    conn.commit()
    conn.close()
    return {"status": "success", "patient_id": pid, "name": pname}


@app.delete("/api/patients/{patient_id}")
def delete_patient(patient_id: str, authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    require_admin(authorization, x_auth_token)
    patient_id = core.clean_patient_id(patient_id)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM records WHERE patient_id = ?", (patient_id,))
    cursor.execute("DELETE FROM patient_reminders WHERE patient_id = ?", (patient_id,))
    cursor.execute("DELETE FROM patients WHERE patient_id = ?", (patient_id,))
    cursor.execute("DELETE FROM stored_med_logs WHERE patient_id = ?", (patient_id,))
    conn.commit()
    conn.close()
    return {"status": "success"}


@app.post("/api/records")
def add_or_update_record(data: RecordSchema):
    pid = core.clean_patient_id(data.patient_id or "")
    rdate = (data.record_date or "").strip()
    if not pid or not rdate:
        raise HTTPException(status_code=400, detail="病歷號與紀錄日期不可空白！")

    sglt2 = data.sglt2_med if data.sglt2_med in ("福適佳", "恩排糖", "無") else "無"
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM records WHERE patient_id = ? AND record_date = ?", (pid, rdate))
    is_new_record = cursor.fetchone() is None

    cursor.execute("""
        INSERT INTO records (patient_id, record_date, weight_kg, body_fat_pct, visceral_fat, 
                             skeletal_muscle_pct, body_age, bmr, bmi, waist_cm, medication, dosage, unit, injection_site, site_confirmed, doctor_notes, sglt2_med)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(patient_id, record_date) DO UPDATE SET
            weight_kg=excluded.weight_kg,
            body_fat_pct=excluded.body_fat_pct,
            visceral_fat=excluded.visceral_fat,
            skeletal_muscle_pct=excluded.skeletal_muscle_pct,
            body_age=excluded.body_age,
            bmr=excluded.bmr,
            bmi=excluded.bmi,
            waist_cm=excluded.waist_cm,
            medication=excluded.medication,
            dosage=excluded.dosage,
            unit=excluded.unit,
            injection_site=excluded.injection_site,
            site_confirmed=excluded.site_confirmed,
            doctor_notes=excluded.doctor_notes,
            sglt2_med=excluded.sglt2_med
    """, (
        pid, rdate, data.weight_kg, data.body_fat_pct, data.visceral_fat,
        data.skeletal_muscle_pct, data.body_age, data.bmr, data.bmi, data.waist_cm,
        data.medication, data.dosage, data.unit or 'mg', data.injection_site, data.site_confirmed, data.doctor_notes, sglt2
    ))
    # 每登錄注射滿 10 次提示額外測試（睡眠/水分/蛋白/運動達標 + 握力）
    cursor.execute(
        "SELECT COUNT(*) FROM records WHERE patient_id = ? AND injection_site IN ('L','R')", (pid,))
    injection_count = cursor.fetchone()[0]
    extra_test_due = False
    if is_new_record and injection_count > 0 and injection_count % 10 == 0:
        cursor.execute("SELECT 1 FROM extra_tests WHERE patient_id = ? AND record_date = ?",
                       (pid, rdate))
        extra_test_due = cursor.fetchone() is None
    conn.commit()
    conn.close()
    return {"status": "success", "injection_count": injection_count,
            "extra_test_due": extra_test_due}


@app.post("/api/extra_tests")
def save_extra_test(data: ExtraTestSchema, authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    user = authenticate(authorization, x_auth_token)
    pid = core.clean_patient_id(data.patient_id or "")
    if not pid or not (data.record_date or "").strip():
        raise HTTPException(status_code=400, detail="病歷號與檢測日期不可空白！")
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO extra_tests (patient_id, record_date, injection_count,
            sleep_ok, water_ok, protein_ok, exercise_ok, grip_kg, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(patient_id, record_date) DO UPDATE SET
            injection_count=excluded.injection_count, sleep_ok=excluded.sleep_ok,
            water_ok=excluded.water_ok, protein_ok=excluded.protein_ok,
            exercise_ok=excluded.exercise_ok, grip_kg=excluded.grip_kg,
            created_by=excluded.created_by
    """, (pid, data.record_date or "", data.injection_count,
          1 if data.sleep_ok else 0, 1 if data.water_ok else 0,
          1 if data.protein_ok else 0, 1 if data.exercise_ok else 0,
          data.grip_kg, user["username"] if user else ""))
    conn.commit()
    conn.close()
    return {"status": "success"}


@app.delete("/api/records/{record_id}")
def delete_record(record_id: int, authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    # v7.43：刪除錯誤日期紀錄開放一般登入人員（kiosk 由 middleware 擋下），並寫操作紀錄
    user = authenticate(authorization, x_auth_token)
    if user["role"] == "kiosk":
        raise HTTPException(status_code=403, detail="自助掛號帳號無法刪除紀錄！")
    conn = get_db()
    try:
        row = conn.execute(
            """SELECT r.record_id, r.patient_id, r.record_date, r.weight_kg,
                      r.medication, r.dosage, COALESCE(p.name,'') AS patient_name
               FROM records r LEFT JOIN patients p ON p.patient_id = r.patient_id
               WHERE r.record_id = ?""", (record_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="找不到該筆紀錄（可能已被刪除）！")
        conn.execute("DELETE FROM records WHERE record_id = ?", (record_id,))
        detail = (f"{row['patient_id']} {row['patient_name']} {row['record_date']} "
                  f"體重{row['weight_kg']}kg {row['medication'] or ''} {row['dosage'] or ''}").strip()
        conn.execute(
            """INSERT INTO import_logs (operator, filename, sheet_name, import_type,
               inserted, updated, skipped, conflicts, errors, ignored_columns)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (user["username"], "刪除追蹤紀錄", "", "delete_record",
             0, 1, 0, 0, 0, detail[:500]))
        conn.commit()
        return {"status": "success", "deleted": dict(row)}
    except HTTPException:
        conn.rollback(); raise
    finally:
        conn.close()


# ============================================================
# 系統與備份管理 API（限最高權限執行，支援列表重整、清除不存在檔、真正刪除所選備份）
# ============================================================
def _validate_safe_backup_path(filename: str) -> str:
    """驗證備份檔名安全性並回傳絕對路徑，防止路徑穿越攻擊"""
    safe_name = os.path.basename((filename or "").strip())
    if not safe_name or not safe_name.endswith(".db"):
        raise HTTPException(status_code=400, detail="無效的備份檔案名稱！")
    fpath = os.path.abspath(os.path.join(BACKUP_DIR, safe_name))
    backup_root = os.path.abspath(BACKUP_DIR)
    if not fpath.startswith(backup_root + os.sep):
        raise HTTPException(status_code=400, detail="非法的備份檔案路徑！")
    return fpath


def _delete_backup_file_physically(filename: str) -> str:
    """
    真正從磁碟刪除指定備份檔（含可能存在的 -wal / -shm 附屬檔）：
    回傳值：
      'deleted' : 檔案原本存在，且已成功從磁碟徹底刪除
      'missing' : 檔案已不存在於磁碟（視為已從列表清除）
    """
    fpath = _validate_safe_backup_path(filename)
    if not os.path.exists(fpath):
        _remove_wal_sidecars(fpath)
        return "missing"

    try:
        os.chmod(fpath, 0o666)
    except Exception:
        pass

    os.remove(fpath)
    _remove_wal_sidecars(fpath)

    if os.path.exists(fpath):
        raise RuntimeError(f"檔案仍存在於磁碟，可能正被其他程式佔用：{os.path.basename(fpath)}")

    return "deleted"


@app.get("/api/admin/backup")
def download_backup(
    authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None)
):
    require_admin(authorization, x_auth_token, token)
    if not os.path.exists(DB_FILE):
        raise HTTPException(status_code=404, detail="資料庫檔案不存在！")
    timestamped_name = create_timestamped_backup(tag="manual")
    if not timestamped_name:
        raise HTTPException(status_code=500, detail="建立完整備份檔失敗，請稍後再試！")
    target_path = os.path.join(BACKUP_DIR, timestamped_name)
    return FileResponse(target_path, filename=timestamped_name, media_type="application/octet-stream")


@app.post("/api/admin/backup/create")
def create_server_backup(authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    require_admin(authorization, x_auth_token)
    filename = create_timestamped_backup(tag="manual")
    if not filename:
        raise HTTPException(status_code=500, detail="建立完整備份檔失敗！")
    filepath = os.path.join(BACKUP_DIR, filename)
    counts = get_db_table_counts(filepath)
    return {
        "status": "success",
        "filename": filename,
        "backup_dir": BACKUP_DIR,
        "table_counts": counts,
        "message": (
            f"已成功建立完整備份檔：{filename}（含帳號 {counts.get('users', 0)} 筆、"
            f"病患 {counts.get('patients', 0)} 人、病歷 {counts.get('records', 0)} 筆、"
            f"藥品清單 {counts.get('medications', 0)} 項、提醒 {counts.get('patient_reminders', 0)} 筆、"
            f"寄存異動 {counts.get('stored_med_logs', 0)} 筆）"
        )
    }


@app.get("/api/admin/backups")
def list_server_backups(authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    require_admin(authorization, x_auth_token)
    items = scan_valid_backups(clean_broken=True)
    return {
        "backup_dir": BACKUP_DIR,
        "current_stats": get_current_modules_summary(),
        "backups": items,
    }


@app.post("/api/admin/backups/refresh")
def refresh_server_backups(authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    """重整備份檔案列表：重新掃描資料夾、清除不存在或損毀的檔案並回傳最新有效列表"""
    require_admin(authorization, x_auth_token)
    items = scan_valid_backups(clean_broken=True)
    return {
        "status": "success",
        "backup_dir": BACKUP_DIR,
        "current_stats": get_current_modules_summary(),
        "backups": items,
        "message": f"已完成備份列表重整，目前共有 {len(items)} 個有效備份檔案。"
    }


@app.delete("/api/admin/backups/{filename}")
def delete_single_server_backup(filename: str, authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    """真正從磁碟刪除單一所選備份檔"""
    require_admin(authorization, x_auth_token)
    safe_name = os.path.basename(filename)
    try:
        result = _delete_backup_file_physically(safe_name)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"刪除備份檔失敗：{str(e)}")

    msg = (
        f"已從磁碟徹底刪除備份檔：{safe_name}"
        if result == "deleted"
        else f"備份檔 {safe_name} 已不存在於資料夾中，已從列表清除。"
    )
    return {"status": "success", "result": result, "filename": safe_name, "message": msg}


@app.post("/api/admin/backups/delete_batch")
def delete_batch_server_backups(data: DeleteBackupsBatchSchema, authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    """真正從磁碟批量刪除所勾選的多個備份檔"""
    require_admin(authorization, x_auth_token)
    if not data.filenames:
        raise HTTPException(status_code=400, detail="請先勾選要刪除的備份檔案！")

    deleted_files: List[str] = []
    missing_files: List[str] = []
    failed_files: List[str] = []

    for raw_name in data.filenames:
        safe_name = os.path.basename((raw_name or "").strip())
        if not safe_name:
            continue
        try:
            res = _delete_backup_file_physically(safe_name)
            if res == "deleted":
                deleted_files.append(safe_name)
            else:
                missing_files.append(safe_name)
        except Exception as e:
            failed_files.append(f"{safe_name} ({e})")

    if failed_files and not deleted_files and not missing_files:
        raise HTTPException(status_code=500, detail=f"刪除失敗：{'; '.join(failed_files)}")

    parts = []
    if deleted_files:
        parts.append(f"已真正從磁碟刪除 {len(deleted_files)} 個備份檔")
    if missing_files:
        parts.append(f"清除 {len(missing_files)} 個已不存在的檔案項目")
    if failed_files:
        parts.append(f"另有 {len(failed_files)} 個檔案無法刪除：{', '.join(failed_files)}")

    return {
        "status": "success",
        "deleted_count": len(deleted_files),
        "missing_count": len(missing_files),
        "failed_count": len(failed_files),
        "message": "，".join(parts) + "！"
    }


@app.get("/api/admin/backups/download/{filename}")
def download_specific_backup(
    filename: str,
    authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None)
):
    require_admin(authorization, x_auth_token, token)
    fpath = _validate_safe_backup_path(filename)
    safe_name = os.path.basename(fpath)
    if not os.path.exists(fpath) or not os.path.isfile(fpath):
        raise HTTPException(status_code=404, detail="找不到指定的備份檔案（可能已被刪除），請重整列表！")
    return FileResponse(fpath, filename=safe_name, media_type="application/octet-stream")


@app.post("/api/admin/backups/restore/{filename}")
def restore_from_server_backup(filename: str, authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    require_admin(authorization, x_auth_token)
    fpath = _validate_safe_backup_path(filename)
    safe_name = os.path.basename(fpath)
    if not os.path.exists(fpath) or not os.path.isfile(fpath):
        raise HTTPException(status_code=404, detail="找不到指定的備份檔案（可能已被刪除），請重整列表！")
    if not verify_sqlite_backup_integrity(fpath):
        raise HTTPException(status_code=400, detail="該備份檔案已損毀或缺少必要資料表，已中止還原以保護現有資料！")

    # 還原前先自動備份目前資料庫（帶時間戳記）
    create_timestamped_backup(tag="pre_restore")
    try:
        _remove_wal_sidecars(DB_FILE)
        shutil.copy2(fpath, DB_FILE)
        _remove_wal_sidecars(DB_FILE)
        init_db()
        counts = get_db_table_counts(DB_FILE)
        return {
            "status": "success",
            "table_counts": counts,
            "message": f"已從備份檔 [ {safe_name} ] 成功完整還原資料庫（病患 {counts.get('patients', 0)} 人、病歷 {counts.get('records', 0)} 筆）！"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"還原失敗：{str(e)}")


@app.post("/api/admin/restore")
async def restore_backup(file: UploadFile = File(...), authorization: Optional[str] = Header(default=None), x_auth_token: Optional[str] = Header(default=None)):
    require_admin(authorization, x_auth_token)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    temp_upload = os.path.join(BACKUP_DIR, f"_tmp_restore_{int(time.time())}.db")
    try:
        with open(temp_upload, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        if not verify_sqlite_backup_integrity(temp_upload):
            raise HTTPException(status_code=400, detail="上傳的備份檔案格式不符或已損毀，已中止還原！")

        pre_bak = create_timestamped_backup(tag="pre_restore")
        try:
            _remove_wal_sidecars(DB_FILE)
            shutil.copy2(temp_upload, DB_FILE)
            _remove_wal_sidecars(DB_FILE)
            init_db()
            counts = get_db_table_counts(DB_FILE)
            return {
                "status": "success",
                "table_counts": counts,
                "message": f"資料庫完整還原成功！（病患 {counts.get('patients', 0)} 人、病歷 {counts.get('records', 0)} 筆）"
            }
        except Exception as e:
            if pre_bak:
                pre_path = os.path.join(BACKUP_DIR, pre_bak)
                if os.path.exists(pre_path):
                    _remove_wal_sidecars(DB_FILE)
                    shutil.copy2(pre_path, DB_FILE)
            raise HTTPException(status_code=500, detail=f"還原失敗：{str(e)}")
    finally:
        if os.path.exists(temp_upload):
            try:
                os.remove(temp_upload)
            except Exception:
                pass



# ============================================================
# v7.43：提示範本（共同規範，比照藥品清單手動新增）
# ============================================================
@app.get("/api/reminder_templates")
def get_reminder_templates():
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM reminder_templates WHERE is_active=1 ORDER BY sort_order, template_id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.post("/api/reminder_templates")
def create_reminder_template(data: ReminderTemplateSchema):
    name = (data.item_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="項目標題不可空白")
    conn = get_db()
    try:
        cur = conn.execute(
            """INSERT INTO reminder_templates (item_name, action_label, default_days, advance_days, sort_order)
               VALUES (?,?,?,?, (SELECT COALESCE(MAX(sort_order),0)+1 FROM reminder_templates))""",
            (name, (data.action_label or "").strip(), int(data.default_days), int(data.advance_days)))
        conn.commit()
        tid = cur.lastrowid
    except Exception:
        conn.close()
        raise HTTPException(status_code=409, detail="相同標題/動作/天數的範本已存在")
    conn.close()
    return {"status": "success", "template_id": tid}


@app.put("/api/reminder_templates/{template_id}")
def update_reminder_template(template_id: int, data: ReminderTemplateSchema):
    conn = get_db()
    conn.execute(
        "UPDATE reminder_templates SET item_name=?, action_label=?, default_days=?, advance_days=? WHERE template_id=?",
        ((data.item_name or "").strip(), (data.action_label or "").strip(),
         int(data.default_days), int(data.advance_days), template_id))
    conn.commit(); conn.close()
    return {"status": "success"}


@app.delete("/api/reminder_templates/{template_id}")
def delete_reminder_template(template_id: int):
    conn = get_db()
    conn.execute("UPDATE reminder_templates SET is_active=0 WHERE template_id=?", (template_id,))
    conn.commit(); conn.close()
    return {"status": "success"}


# ============================================================
# v7.43：每日待辦（可改基準日提前查詢）/ 完成 / 延後
# ============================================================
def _reminder_todo_rows(base: date, advance_days: int, status: str = "pending", keyword: str = ""):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key='reminder_advance_days'")
    row = cur.fetchone()
    global_adv = int(row[0]) if row and str(row[0]).isdigit() else 7
    horizon = (base + timedelta(days=max(0, advance_days))).isoformat()
    sql = """SELECT pr.*, p.name, p.gender, p.birth_date
             FROM patient_reminders pr JOIN patients p ON p.patient_id=pr.patient_id
             WHERE pr.is_enabled=1 AND COALESCE(pr.due_date,'')<>''"""
    params = []
    if status and status != "all":
        sql += " AND COALESCE(pr.status,'pending')=?"
        params.append(status)
    if status == "pending":
        sql += " AND pr.due_date<=?"
        params.append(horizon)
    if keyword:
        sql += " AND (pr.item_name LIKE ? OR pr.action_label LIKE ? OR p.name LIKE ? OR pr.patient_id LIKE ?)"
        params += [f"%{keyword}%"] * 4
    sql += " ORDER BY pr.due_date ASC, CAST(pr.patient_id AS INTEGER) ASC"
    cur.execute(sql, params)
    rows = []
    for r in cur.fetchall():
        d = dict(r)
        due = date.fromisoformat(d["due_date"])
        d["days_diff"] = (base - due).days  # >0 逾期, 0 今日, <0 尚餘
        d["due_roc"] = core.ad_to_roc_str(due)
        eff_adv = d["advance_days"] if d.get("advance_days") is not None else global_adv
        d["effective_advance_days"] = eff_adv
        if d["days_diff"] > 0:
            d["bucket"] = "overdue"
        elif d["days_diff"] == 0:
            d["bucket"] = "today"
        elif abs(d["days_diff"]) <= max(advance_days, eff_adv):
            d["bucket"] = "upcoming"
        else:
            d["bucket"] = "future"
        rows.append(d)
    conn.close()
    return rows



# ============================================================
# v7.43：慢箋領藥提醒（擴充註記系統）
# 開立日已領第1次；第N次可領窗口開始=開立+(N-1)*間隔-9天（v7.45 由10改9），
# 窗口結束=開立+N*間隔（最後一次=開立+總天數）。
# ============================================================
def _chronic_info(row, today=None):
    d = dict(row)
    today = today or date.today()
    try:
        start = date.fromisoformat(d["start_date"])
    except Exception:
        start = today
    interval = int(d["interval_days"]); total_days = int(d["total_days"])
    total_times = int(d["total_times"]); taken = int(d["taken_count"])
    schedule = []
    for seq in range(2, total_times + 1):
        ws = start + timedelta(days=(seq - 1) * interval - 9)
        we = start + timedelta(days=total_days if seq == total_times else seq * interval)
        schedule.append({"seq": seq, "window_start": ws.isoformat(),
                         "window_start_roc": core.ad_to_roc_str(ws),
                         "window_end": we.isoformat(),
                         "window_end_roc": core.ad_to_roc_str(we),
                         "taken": taken >= seq})
    d["start_date_roc"] = core.ad_to_roc_str(start)
    d["expiry_date"] = (start + timedelta(days=total_days)).isoformat()
    d["expiry_date_roc"] = core.ad_to_roc_str(start + timedelta(days=total_days))
    d["schedule"] = schedule
    nxt = None
    if d["status"] == "active" and taken < total_times:
        nxt = schedule[taken - 1] if 1 <= taken < total_times else None
    d["next_seq"] = nxt["seq"] if nxt else None
    d["next_window_start"] = nxt["window_start"] if nxt else ""
    d["next_window_start_roc"] = nxt["window_start_roc"] if nxt else ""
    d["next_window_end"] = nxt["window_end"] if nxt else ""
    d["next_window_end_roc"] = nxt["window_end_roc"] if nxt else ""
    d["is_due"] = bool(nxt and today.isoformat() >= nxt["window_start"])
    d["is_overdue"] = bool(nxt and today.isoformat() > nxt["window_end"])
    return d


def _chronic_due_list_for_patient(conn, pid, today=None):
    rows = conn.execute(
        "SELECT * FROM chronic_prescriptions WHERE patient_id=? AND status='active' "
        "ORDER BY start_date ASC, id ASC", (pid,)).fetchall()
    infos = [_chronic_info(r, today) for r in rows]
    return [i for i in infos if i["is_due"]]


def _chronic_due_for_patient(conn, pid, today=None):
    due = _chronic_due_list_for_patient(conn, pid, today)
    return due[0] if due else None


def _chronic_prompts(conn, pid, registration_id, patient_name=""):
    """v7.43：兩張慢箋並存時逐張回傳提示（開立日/第幾次），各自註記。"""
    prompts = []
    for due in _chronic_due_list_for_patient(conn, pid):
        prompts.append({
            "chronic_id": due["id"], "registration_id": registration_id,
            "patient_id": pid, "patient_name": patient_name or "",
            "start_date": due["start_date"], "start_date_roc": due["start_date_roc"],
            "next_seq": due["next_seq"], "expected_seq": due["next_seq"],
            "total_times": due["total_times"],
            "taken_count": due["taken_count"], "total_days": due["total_days"],
            "window_start": due["next_window_start"],
            "window_start_roc": due["next_window_start_roc"],
            "window_end": due["next_window_end"],
            "window_end_roc": due["next_window_end_roc"],
            "is_overdue": due["is_overdue"],
            "message": (f"（{due['start_date_roc']}）有開立連續處方箋，"
                        f"第 {due['next_seq']} 次領藥"
                        + ("已逾期" if due["is_overdue"] else "已可領取")
                        + "，請注意是否已經領取")})
    return prompts


def _chronic_prompt(conn, pid, registration_id, patient_name=""):
    prompts = _chronic_prompts(conn, pid, registration_id, patient_name)
    return prompts[0] if prompts else None


def _chronic_ask_marker_text(info):
    return f"💊慢箋待詢問櫃檯（開立{info['start_date_roc']}第{info['next_seq']}次）"


def _chronic_ask_marker(conn, reg, info, operator):
    marker = _chronic_ask_marker_text(info)
    note = reg["note"] or ""
    if marker not in note:
        note = (note + "｜" + marker).strip("｜") if note else marker
        conn.execute("UPDATE registrations SET note=?, updated_at=? WHERE id=?",
                     (note, _now_local_str(), reg["id"]))
    _chronic_log(conn, operator, info, "chronic_ask_counter")
    return marker


def _chronic_clear_ask_markers(conn, info):
    """v7.43：領藥註記/取消/刪除後，清除掛號備註中的待詢問標記（保留其他備註）。
    同時清 v7.43 舊格式標記；若另一張進行中慢箋同次序仍可領，舊格式可能屬該筆，保留。"""
    markers = []
    for seq in range(2, int(info["total_times"]) + 1):
        markers.append(f"💊慢箋待詢問櫃檯（開立{info['start_date_roc']}第{seq}次）")
    legacy = [f"💊慢箋待詢問櫃檯（第{seq}次）"
              for seq in range(2, int(info["total_times"]) + 1)]
    others = [_chronic_info(r) for r in conn.execute(
        "SELECT * FROM chronic_prescriptions WHERE patient_id=? AND status='active' "
        "AND id<>?", (info["patient_id"], info["id"])).fetchall()]
    other_seqs = {o["next_seq"] for o in others if o["is_due"]}
    markers += [m for seq, m in zip(range(2, int(info["total_times"]) + 1), legacy)
                if seq not in other_seqs]
    rows = conn.execute(
        "SELECT id, note FROM registrations WHERE patient_id=? AND note LIKE '%慢箋待詢問櫃檯%'",
        (info["patient_id"],)).fetchall()
    for reg in rows:
        note = reg["note"] or ""
        parts = [x for x in note.split("｜") if x and x not in markers]
        new_note = "｜".join(parts)
        if new_note != note:
            conn.execute("UPDATE registrations SET note=?, updated_at=? WHERE id=?",
                         (new_note, _now_local_str(), reg["id"]))


def _chronic_log(conn, operator, info, action):
    conn.execute(
        """INSERT INTO import_logs (operator, filename, sheet_name, import_type,
           inserted, updated, skipped, conflicts, errors, ignored_columns)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (operator, "慢箋領藥提醒", "", action, 0, 1, 0, 0, 0,
         f"{info['patient_id']} 慢箋#{info['id']} 開立{info['start_date']} "
         f"共{info['total_days']}天 已領{info['taken_count']}/{info['total_times']}次"[:500]))


def _chronic_mark_taken(conn, chronic_id, operator, expected_seq=None):
    row = conn.execute("SELECT * FROM chronic_prescriptions WHERE id=?",
                       (chronic_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="查無此慢箋紀錄")
    info = _chronic_info(row)
    if info["status"] != "active":
        raise HTTPException(status_code=409, detail="此慢箋已結束或已取消，無法再註記領取")
    # v7.43：連點/員工與病患雙邊註記防護——彈窗帶預期次序，不符表示已被註記
    if expected_seq is not None and int(expected_seq) != int(info["next_seq"] or 0):
        raise HTTPException(
            status_code=409,
            detail=(f"第 {expected_seq} 次領藥已註記完成（目前已領 "
                    f"{info['taken_count']}/{info['total_times']} 次），未重複註記"))
    today = date.today().isoformat()
    # v7.43：同一天同一慢箋只准註記一次（開立日第1次不算）
    if info.get("last_taken_date") == today and info["start_date"] != today:
        raise HTTPException(
            status_code=409,
            detail=(f"此慢箋今天已註記領取第 {info['taken_count']} 次，"
                    "同一天不可重複註記，未重複註記"))
    if not info["is_due"]:
        raise HTTPException(
            status_code=409,
            detail=f"第 {info['next_seq']} 次尚未到可領時間（{info['next_window_start_roc']} 起可領），未註記")
    taken = int(info["taken_count"]) + 1
    status = "done" if taken >= int(info["total_times"]) else "active"
    conn.execute(
        "UPDATE chronic_prescriptions SET taken_count=?, last_taken_date=?, status=?, "
        "updated_at=? WHERE id=?", (taken, today, status, _now_local_str(), chronic_id))
    new_info = _chronic_info(conn.execute(
        "SELECT * FROM chronic_prescriptions WHERE id=?", (chronic_id,)).fetchone())
    _chronic_clear_ask_markers(conn, new_info)
    _chronic_log(conn, operator, new_info, "chronic_taken")
    return new_info


@app.post("/api/chronic_prescriptions")
def create_chronic(data: ChronicCreateSchema, request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    pid = core.clean_patient_id(data.patient_id or "")
    if not pid:
        raise HTTPException(status_code=400, detail="請輸入病歷號")
    total = int(data.total_days or 0)
    if total < 28 or total > 180:
        raise HTTPException(status_code=400,
            detail=f"慢箋總天數 {total} 不合理（需 28~180 天且為 28/30 間隔整數倍，例如 56/60/84/90），請修正")
    interval = data.interval_days
    if interval is None:
        if total % 28 == 0:
            interval = 28
        elif total % 30 == 0:
            interval = 30
        else:
            raise HTTPException(status_code=400,
                detail=f"總天數 {total} 無法以 28 或 30 天整除，請選 56/60/84/90 天或自訂可整除天數")
    interval = int(interval)
    if interval not in (28, 30):
        raise HTTPException(status_code=400, detail="慢箋間隔需為 28 或 30 天")
    if total <= 0 or total % interval != 0:
        raise HTTPException(status_code=400,
            detail=f"總天數 {total} 無法被間隔 {interval} 天整除，請修正（例如 56=28x2、84=28x3、60=30x2、90=30x3）")
    total_times = total // interval
    if total_times < 2:
        raise HTTPException(status_code=400, detail="慢箋總天數至少需包含 2 次領藥（56/60 天以上）")
    raw_start = (data.start_date or "").strip()
    if not raw_start:
        start = date.today()
    else:
        norm = core.parse_any_date(raw_start)
        if not norm:
            raise HTTPException(status_code=400, detail="開立日期格式錯誤")
        start = date.fromisoformat(norm.replace(".", "-"))
    if start > date.today():
        raise HTTPException(status_code=400,
            detail=f"慢箋開立日期 {core.ad_to_roc_str(start)} 在未來（不可晚於今天），請確認年份是否打錯")
    conn = get_db()
    try:
        patient = conn.execute("SELECT patient_id, name FROM patients WHERE patient_id=?",
                               (pid,)).fetchone()
        if not patient:
            raise HTTPException(status_code=404, detail=f"查無病歷號 {pid} 的病患，請先建立病患資料")
        existing = [_chronic_info(r) for r in conn.execute(
            "SELECT * FROM chronic_prescriptions WHERE patient_id=? AND status='active' "
            "ORDER BY id DESC", (pid,)).fetchall()]
        existing = [e for e in existing if e["taken_count"] < e["total_times"]]
        if existing and not data.replace_existing and not data.coexist:
            e = existing[0]
            raise HTTPException(status_code=409, detail=(
                f"{patient['name']}（{pid}）已有 {len(existing)} 張未領完慢箋："
                + "；".join(f"開立 {x['start_date_roc']}、共 {x['total_days']} 天、"
                            f"已領 {x['taken_count']}/{x['total_times']} 次" for x in existing)
                + "。可選擇「並存新增」（不同藥）或「取消舊筆取代」。"))
        cancelled_old = []
        if existing and data.replace_existing:
            for e in existing:
                note = ((e.get("note") or "") + "｜已被新慢箋取代取消").strip("｜")
                conn.execute(
                    "UPDATE chronic_prescriptions SET status='cancelled', note=?, updated_at=? WHERE id=?",
                    (note, _now_local_str(), e["id"]))
                _chronic_clear_ask_markers(conn, e)
                cancelled_old.append(e["id"])
        cur = conn.execute(
            """INSERT INTO chronic_prescriptions
               (patient_id, start_date, total_days, interval_days, total_times,
                taken_count, last_taken_date, status, note, created_by, created_at, updated_at)
               VALUES (?,?,?,?,?,1,?,'active',?,?,?,?)""",
            (pid, start.isoformat(), total, interval, total_times, start.isoformat(),
             (data.note or "").strip(), operator, _now_local_str(), _now_local_str()))
        info = _chronic_info(conn.execute(
            "SELECT * FROM chronic_prescriptions WHERE id=?", (cur.lastrowid,)).fetchone())
        _chronic_log(conn, operator, info, "chronic_create")
        conn.commit()
        return {"status": "success", "patient_name": patient["name"] or "",
                "chronic": info, "cancelled_old_ids": cancelled_old}
    finally:
        conn.close()


@app.get("/api/chronic_prescriptions")
def list_chronic(patient_id: str = "", keyword: str = "", status: str = ""):
    conn = get_db()
    try:
        # v7.43：慢箋清單搜尋（病歷號/姓名）＋狀態篩選，顯示筆數不靜默截斷
        where, params = [], []
        if patient_id:
            where.append("c.patient_id=?"); params.append(core.clean_patient_id(patient_id))
        kw = (keyword or "").strip()
        if kw:
            where.append("(c.patient_id LIKE ? OR p.name LIKE ?)")
            params += [f"%{kw}%", f"%{kw}%"]
        st = (status or "").strip()
        if st in ("active", "done", "cancelled"):
            where.append("c.status=?"); params.append(st)
        elif st == "due":
            where.append("c.status='active'")
        wsql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(
            "SELECT c.*, p.name AS patient_name FROM chronic_prescriptions c "
            "LEFT JOIN patients p ON p.patient_id=c.patient_id "
            f"{wsql} ORDER BY CASE c.status WHEN 'active' THEN 0 ELSE 1 END, c.id DESC",
            params).fetchall()
        items = []
        for r in rows:
            info = _chronic_info(r); info["patient_name"] = r["patient_name"] or ""
            if st == "due" and not info.get("is_due"):
                continue
            items.append(info)
        total = len(items)
        return {"items": items[:500], "total": total, "truncated": total > 500}
    finally:
        conn.close()


@app.get("/api/chronic_prescriptions/due")
def chronic_due_list(base_date: str = ""):
    if base_date:
        norm = core.parse_any_date(base_date)
        if not norm:
            raise HTTPException(status_code=400, detail="基準日期格式錯誤")
        base = date.fromisoformat(norm.replace(".", "-"))
    else:
        base = date.today()
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT c.*, p.name AS patient_name FROM chronic_prescriptions c "
            "LEFT JOIN patients p ON p.patient_id=c.patient_id "
            "WHERE c.status='active' ORDER BY c.start_date ASC, c.id ASC").fetchall()
        items = []
        for r in rows:
            info = _chronic_info(r, base)
            if info["is_due"]:
                info["patient_name"] = r["patient_name"] or ""
                items.append(info)
        return {"base_date": base.isoformat(), "base_date_roc": core.ad_to_roc_str(base),
                "items": items, "count": len(items)}
    finally:
        conn.close()


@app.post("/api/chronic_prescriptions/{chronic_id}/taken")
def chronic_taken_counter(chronic_id: int, request: Request,
                          data: Optional[ChronicTakenSchema] = None):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    try:
        info = _chronic_mark_taken(conn, chronic_id, operator,
                                   data.expected_seq if data else None)
        conn.commit()
        return {"status": "success", "chronic": info,
                "message": f"已註記領取第 {info['taken_count']} 次" +
                           ("，慢箋已領完" if info["status"] == "done" else "")}
    except HTTPException:
        conn.rollback(); raise
    finally:
        conn.close()


@app.post("/api/chronic_prescriptions/{chronic_id}/cancel")
def chronic_cancel(chronic_id: int, request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM chronic_prescriptions WHERE id=?",
                           (chronic_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="查無此慢箋紀錄")
        if row["status"] != "active":
            raise HTTPException(status_code=409, detail="此慢箋已結束或已取消")
        conn.execute(
            "UPDATE chronic_prescriptions SET status='cancelled', updated_at=? WHERE id=?",
            (_now_local_str(), chronic_id))
        info = _chronic_info(conn.execute(
            "SELECT * FROM chronic_prescriptions WHERE id=?", (chronic_id,)).fetchone())
        _chronic_clear_ask_markers(conn, info)
        _chronic_log(conn, operator, info, "chronic_cancel")
        conn.commit()
        return {"status": "success", "chronic": info}
    finally:
        conn.close()


@app.post("/api/chronic_prescriptions/{chronic_id}/ask")
def chronic_ask_counter(chronic_id: int, data: SelfRegChronicSchema, request: Request):
    """v7.43：員工掛號提示選「待詢問櫃檯」→ 標記該筆掛號列。"""
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    try:
        reg = conn.execute("SELECT * FROM registrations WHERE id=?",
                           (data.registration_id,)).fetchone()
        if not reg or reg["status"] == "cancelled":
            raise HTTPException(status_code=404, detail="查無此掛號，或已取消")
        row = conn.execute("SELECT * FROM chronic_prescriptions WHERE id=?",
                           (chronic_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="查無此慢箋紀錄")
        if row["patient_id"] != reg["patient_id"]:
            raise HTTPException(status_code=403, detail="慢箋與掛號病患不符，無法註記")
        info = _chronic_info(row)
        if data.expected_seq is not None and int(data.expected_seq) != int(info["next_seq"] or 0):
            raise HTTPException(status_code=409,
                detail=f"第 {data.expected_seq} 次領藥已註記完成，未重複標記待詢問")
        if info["status"] != "active" or not info["is_due"]:
            raise HTTPException(status_code=409, detail="此慢箋目前不在可領期間，無需詢問櫃檯註記")
        _chronic_ask_marker(conn, reg, info, operator)
        conn.commit()
        items = _reg_list(conn, reg["reg_date"])
        return {"status": "success", "message": "已標記慢箋待詢問櫃檯",
                "date": reg["reg_date"], "items": items, "stats": _reg_stats(items)}
    except HTTPException:
        conn.rollback(); raise
    finally:
        conn.close()


@app.delete("/api/chronic_prescriptions/{chronic_id}")
def chronic_delete(chronic_id: int, request: Request):
    """v7.43：慢箋輸入錯誤硬刪除（寫 log；kiosk 由 middleware 擋下）。"""
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    user = getattr(request.state, "user", {}) or {}
    if user.get("role") == "kiosk":
        raise HTTPException(status_code=403, detail="自助掛號專屬帳號不可刪除慢箋")
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT c.*, p.name AS patient_name FROM chronic_prescriptions c "
            "LEFT JOIN patients p ON p.patient_id=c.patient_id WHERE c.id=?",
            (chronic_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="查無此慢箋紀錄")
        info = _chronic_info(row)
        info["patient_name"] = row["patient_name"] or ""
        _chronic_log(conn, operator, info, "chronic_delete")
        conn.execute("DELETE FROM chronic_prescriptions WHERE id=?", (chronic_id,))
        _chronic_clear_ask_markers(conn, info)
        conn.commit()
        return {"status": "success", "deleted": info,
                "message": f"已刪除慢箋：{info['patient_name']}（{info['patient_id']}）"
                           f"開立 {info['start_date_roc']}、共 {info['total_days']} 天"}
    finally:
        conn.close()


@app.get("/api/reminders_todo")
def reminders_todo(base_date_roc: str = "", advance_days: int = 7,
                   status: str = "pending", keyword: str = "",
                   include_chronic: int = 0):
    base = core.roc_to_ad_date(base_date_roc) if base_date_roc else date.today()
    if base is None:
        raise HTTPException(status_code=400, detail="基準日期格式錯誤（民國 XXX.XX.XX）")
    rows = _reminder_todo_rows(base, advance_days, status, keyword)
    summary = {"overdue": 0, "today": 0, "upcoming": 0, "future": 0}
    for r in rows:
        summary[r["bucket"]] = summary.get(r["bucket"], 0) + 1
    chronic_due = []
    # v7.43：慢箋不再進登入待辦跳窗，改在掛號輸入當下提示；
    # 僅手動查詢（include_chronic=1）才附慢箋可領名單。
    if include_chronic and status in ("pending", "all"):
        conn = get_db()
        try:
            for r in conn.execute(
                    "SELECT c.*, p.name AS patient_name FROM chronic_prescriptions c "
                    "LEFT JOIN patients p ON p.patient_id=c.patient_id "
                    "WHERE c.status='active' ORDER BY c.start_date ASC, c.id ASC").fetchall():
                info = _chronic_info(r, base)
                if not info["is_due"]:
                    continue
                info["patient_name"] = r["patient_name"] or ""
                if keyword and keyword not in (
                        f"慢箋 領藥 連續處方箋 {info['patient_name']} {info['patient_id']}"):
                    continue
                chronic_due.append(info)
        finally:
            conn.close()
    summary["chronic_due"] = len(chronic_due)
    return {"base_date_roc": core.ad_to_roc_str(base), "advance_days": advance_days,
            "summary": summary, "rows": rows, "chronic_due": chronic_due}


@app.post("/api/reminders/{reminder_id}/complete")
def complete_reminder(reminder_id: int, data: ReminderCompleteSchema, request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM patient_reminders WHERE reminder_id=?", (reminder_id,))
    rem = cur.fetchone()
    if not rem:
        conn.close()
        raise HTTPException(status_code=404, detail="找不到該提示")
    today_roc = core.ad_to_roc_str(date.today())
    cur.execute(
        """UPDATE patient_reminders SET status='done', completed_date=?, completed_by=?,
           note=CASE WHEN ?<>'' THEN ? ELSE note END, updated_by=?, updated_at=CURRENT_TIMESTAMP
           WHERE reminder_id=?""",
        (today_roc, operator, data.note or "", data.note or "", operator, reminder_id))
    next_id = None
    if data.create_next:
        days = int(rem["remind_days"] or 0)
        cur.execute(
            """INSERT INTO patient_reminders
               (patient_id, sort_order, is_enabled, item_name, action_label, exec_date_roc,
                remind_days, advance_days, due_date, status, note, template_id, created_by, updated_by)
               VALUES (?,?,1,?,?,?,?,?,?,'pending','',?,?,?)""",
            (rem["patient_id"], rem["sort_order"], rem["item_name"], rem["action_label"],
             today_roc, days, rem["advance_days"], core.compute_due(today_roc, days),
             rem["template_id"], operator, operator))
        next_id = cur.lastrowid
    conn.commit(); conn.close()
    return {"status": "success", "next_reminder_id": next_id}


@app.post("/api/reminders/{reminder_id}/snooze")
def snooze_reminder(reminder_id: int, data: ReminderSnoozeSchema, request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM patient_reminders WHERE reminder_id=?", (reminder_id,))
    rem = cur.fetchone()
    if not rem:
        conn.close()
        raise HTTPException(status_code=404, detail="找不到該提示")
    base_due = date.fromisoformat(rem["due_date"]) if rem["due_date"] else date.today()
    new_due = base_due + timedelta(days=max(1, int(data.days)))
    # 以新到期日反推 remind_days，保持 exec_date 不變
    exec_d = core.roc_to_ad_date(rem["exec_date_roc"] or "")
    new_days = (new_due - exec_d).days if exec_d else int(rem["remind_days"] or 0) + int(data.days)
    cur.execute(
        "UPDATE patient_reminders SET remind_days=?, due_date=?, updated_by=?, updated_at=CURRENT_TIMESTAMP WHERE reminder_id=?",
        (new_days, new_due.isoformat(), operator, reminder_id))
    conn.commit(); conn.close()
    return {"status": "success", "due_date": new_due.isoformat(), "due_roc": core.ad_to_roc_str(new_due)}


# ============================================================
# v7.43：內建資料轉入（原始檔自動篩選，預覽 -> 確認）
# ============================================================
_import_previews: Dict[str, Any] = {}


@app.post("/api/admin/import/preview")
async def import_preview(file: UploadFile = File(...), sheet: str = ""):
    raw = await file.read()
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="檔案過大（上限 20MB）")
    try:
        sheets = core.read_table_file(raw, file.filename or "")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    conn = get_db()
    try:
        preview = core.analyze_import(conn, sheets, sheet)
    except Exception as e:
        conn.close()
        raise HTTPException(status_code=400, detail=str(e))
    conn.close()
    import secrets as _secrets
    preview_id = _secrets.token_urlsafe(16)
    _import_previews[preview_id] = {
        "preview": preview, "filename": file.filename or "",
        "expires": datetime.now() + timedelta(minutes=30)}
    for k in [k for k, v in _import_previews.items() if v["expires"] < datetime.now()]:
        _import_previews.pop(k, None)
    return {"preview_id": preview_id, "filename": file.filename,
            "import_type": preview["import_type"], "sheet": preview["sheet"],
            "header_row": preview["header_row"], "mapping": preview["mapping"],
            "ignored_columns": preview["ignored_columns"],
            "sensitive_columns": preview["sensitive_columns"],
            "counts": preview["counts"], "conflicts": preview["conflicts"],
            "errors": preview["errors"]}


@app.post("/api/admin/import/confirm")
def import_confirm(data: ImportConfirmSchema, request: Request):
    entry = _import_previews.pop(data.preview_id, None)
    if not entry or entry["expires"] < datetime.now():
        raise HTTPException(status_code=400, detail="預覽已逾時或不存在，請重新上傳預覽")
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    preview = entry["preview"]
    backup_name = create_timestamped_backup(tag="before_import")
    conn = get_db()
    try:
        result = core.apply_import(conn, preview, operator=operator,
                                   overwrite_conflicts=data.overwrite_conflicts)
        c = preview["counts"]
        conn.execute(
            """INSERT INTO import_logs (operator, filename, sheet_name, import_type,
               inserted, updated, skipped, conflicts, errors, ignored_columns)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (operator, entry["filename"], preview["sheet"], preview["import_type"],
             result["inserted"], result["updated"], result["skipped"],
             c["conflict"], c["error"],
             "、".join(preview["ignored_columns"] + preview["sensitive_columns"])))
        conn.commit()
    except Exception as e:
        conn.rollback(); conn.close()
        raise HTTPException(status_code=500, detail=f"轉入失敗已回復：{e}（匯入前備份：{backup_name}）")
    conn.close()
    return {"status": "success", **result, "backup": backup_name}


@app.get("/api/admin/import/logs")
def import_logs():
    conn = get_db()
    rows = conn.execute("SELECT * FROM import_logs ORDER BY log_id DESC LIMIT 50").fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ============================================================
# v7.43：病歷號補碼修正（手動新增未補滿 6 碼的補救工具，僅最高權限）
# ============================================================
def _patient_id_ref_tables(conn):
    """實際存在且有 patient_id 欄位的引用表（不含 patients 本身）。"""
    tables = []
    for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        name = r[0]
        if name == "patients":
            continue
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({name})").fetchall()]
        if "patient_id" in cols:
            tables.append(name)
    return tables


def _fix_patient_ids_plan(conn):
    rows = conn.execute("SELECT patient_id, name, gender, birth_date FROM patients ORDER BY patient_id").fetchall()
    existing = {r["patient_id"]: r for r in rows}
    fixable, conflicts = [], []
    claimed = set()
    for r in rows:
        old = r["patient_id"]
        new = core.clean_patient_id(old)
        if new == old or not new:
            continue
        item = {"old_id": old, "new_id": new, "name": r["name"] or "",
                "gender": r["gender"] or "", "birth_date": r["birth_date"] or ""}
        if new in existing or new in claimed:
            other = existing.get(new)
            other_info = ({"patient_id": other["patient_id"], "name": other["name"] or "",
                           "gender": other["gender"] or "", "birth_date": other["birth_date"] or ""}
                          if other else None)
            same_name = bool(other_info and item["name"] and item["name"] == other_info["name"])
            same_birth = bool(other_info and item["birth_date"] and
                              core.parse_any_date(item["birth_date"]) == core.parse_any_date(other_info["birth_date"]))
            conflicts.append({**item, "existing": other_info,
                              "same_name": same_name, "same_birth": same_birth,
                              "likely_same_person": same_name and same_birth,
                              "reason": f"補滿號 {new} 已存在另一病患，需人工確認是否同一人"})
        else:
            claimed.add(new)
            fixable.append(item)
    return fixable, conflicts


@app.get("/api/admin/fix_patient_ids/preview")
def fix_patient_ids_preview():
    conn = get_db()
    try:
        fixable, conflicts = _fix_patient_ids_plan(conn)
        tables = _patient_id_ref_tables(conn)
    finally:
        conn.close()
    return {"fixable": fixable, "conflicts": conflicts,
            "fixable_count": len(fixable), "conflict_count": len(conflicts),
            "ref_tables": tables}


@app.post("/api/admin/fix_patient_ids/apply")
def fix_patient_ids_apply(request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    backup_name = create_timestamped_backup(tag="before_fix_patient_ids")
    if not backup_name:
        raise HTTPException(status_code=500, detail="建立備份失敗，已取消補碼修正")
    conn = get_db()
    try:
        fixable, conflicts = _fix_patient_ids_plan(conn)
        tables = _patient_id_ref_tables(conn)
        updated_refs = {}
        for item in fixable:
            old, new = item["old_id"], item["new_id"]
            for t in tables:
                cur = conn.execute(f"UPDATE {t} SET patient_id=? WHERE patient_id=?", (new, old))
                if cur.rowcount:
                    updated_refs[t] = updated_refs.get(t, 0) + cur.rowcount
            conn.execute("UPDATE patients SET patient_id=? WHERE patient_id=?", (new, old))
        conn.execute(
            """INSERT INTO import_logs (operator, filename, sheet_name, import_type,
               inserted, updated, skipped, conflicts, errors, ignored_columns)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (operator, "病歷號補碼修正", "", "fix_patient_ids",
             0, len(fixable), len(conflicts), len(conflicts), 0,
             "、".join(f"{i['old_id']}->{i['new_id']}" for i in fixable)[:500]))
        conn.commit()
    except Exception as e:
        conn.rollback(); conn.close()
        raise HTTPException(status_code=500, detail=f"補碼修正失敗已回復：{e}（備份：{backup_name}）")
    conn.close()
    return {"status": "success", "fixed": fixable, "fixed_count": len(fixable),
            "conflicts": conflicts, "conflict_count": len(conflicts),
            "updated_refs": updated_refs, "backup": backup_name}




class MergePatientIdsSchema(BaseModel):
    pairs: list = []

def _is_blank(v):
    return v is None or (isinstance(v,str) and v.strip()=='') or v==0

@app.post("/api/admin/fix_patient_ids/merge")
def fix_patient_ids_merge(data: MergePatientIdsSchema, request: Request):
    operator=(getattr(request.state,"user",{}) or {}).get("username","")
    pairs=data.pairs or []
    if not pairs:
        raise HTTPException(status_code=400, detail="請先勾選要合併的名單")
    backup_name=create_timestamped_backup(tag="before_merge_patient_ids")
    if not backup_name:
        raise HTTPException(status_code=500, detail="建立備份失敗，已取消合併")
    conn=get_db(); results=[]; merged=0
    try:
        tables=_patient_id_ref_tables(conn)
        pat_cols=[c[1] for c in conn.execute("PRAGMA table_info(patients)").fetchall()]
        for p in pairs:
            frm=str((p or {}).get("from_id") or "").strip(); to=str((p or {}).get("to_id") or "").strip()
            rep={"from_id":frm,"to_id":to,"status":"skipped","reason":"","filled_fields":[],"moved_refs":{},"conflicts":[]}
            if not frm or not to or core.clean_patient_id(frm)!=to or frm==to:
                rep["reason"]="不是未補碼→補滿號配對"; results.append(rep); continue
            src=conn.execute("SELECT * FROM patients WHERE patient_id=?",(frm,)).fetchone()
            dst=conn.execute("SELECT * FROM patients WHERE patient_id=?",(to,)).fetchone()
            if not src or not dst:
                rep["reason"]="來源或主檔不存在"; results.append(rep); continue
            # 主檔空白欄位補齊
            for col in pat_cols:
                if col in ("patient_id","created_at"): continue
                if _is_blank(dst[col]) and not _is_blank(src[col]):
                    conn.execute(f"UPDATE patients SET {col}=? WHERE patient_id=?",(src[col],to))
                    rep["filled_fields"].append(col)
            dst=conn.execute("SELECT * FROM patients WHERE patient_id=?",(to,)).fetchone()
            for t in tables:
                cols=[c[1] for c in conn.execute(f"PRAGMA table_info({t})").fetchall()]
                pk=cols[0]
                rows=conn.execute(f"SELECT * FROM {t} WHERE patient_id=?",(frm,)).fetchall()
                moved=0
                for row in rows:
                    if t in ("records","extra_tests") and "record_date" in cols:
                        ex=conn.execute(f"SELECT * FROM {t} WHERE patient_id=? AND record_date=?",(to,row["record_date"])).fetchone()
                        if ex:
                            for col in cols:
                                if col in (pk,"patient_id","record_date","created_at"): continue
                                if _is_blank(ex[col]) and not _is_blank(row[col]):
                                    conn.execute(f"UPDATE {t} SET {col}=? WHERE {pk}=?",(row[col],ex[pk]))
                                elif not _is_blank(ex[col]) and not _is_blank(row[col]) and ex[col]!=row[col]:
                                    rep["conflicts"].append(f"{t} {row['record_date']} {col}：保留主檔 {ex[col]}，捨棄未補碼 {row[col]}")
                            conn.execute(f"DELETE FROM {t} WHERE {pk}=?",(row[pk],)); moved+=1; continue
                    if t=="registrations":
                        ex=conn.execute("SELECT * FROM registrations WHERE patient_id=? AND reg_date=? AND status!='cancelled'",(to,row["reg_date"])).fetchone()
                        if ex and row["status"]!="cancelled":
                            conn.execute("UPDATE registrations SET patient_id=?, status='cancelled', note=? WHERE id=?",
                                         (to,((row["note"] or "")+"（重號合併取消）").strip(),row["id"]))
                            rep["conflicts"].append(f"registrations {row['reg_date']} 同日重複掛號：保留主檔序號 {ex['seq_no']}，未補碼序號 {row['seq_no']} 改取消")
                            moved+=1; continue
                    if t=="patient_reminders":
                        ex=conn.execute("SELECT * FROM patient_reminders WHERE patient_id=? AND item_name=? AND exec_date_roc=?",
                                        (to,row["item_name"],row["exec_date_roc"])).fetchone()
                        if ex:
                            conn.execute("DELETE FROM patient_reminders WHERE reminder_id=?",(row["reminder_id"],))
                            rep["conflicts"].append(f"patient_reminders 重複提示 {row['item_name']} {row['exec_date_roc']}：保留主檔")
                            moved+=1; continue
                    conn.execute(f"UPDATE {t} SET patient_id=? WHERE {pk}=?",(to,row[pk])); moved+=1
                if moved: rep["moved_refs"][t]=moved
            conn.execute("DELETE FROM patients WHERE patient_id=?",(frm,))
            rep["status"]="merged"; merged+=1; results.append(rep)
        conn.execute("""INSERT INTO import_logs (operator, filename, sheet_name, import_type,
               inserted, updated, skipped, conflicts, errors, ignored_columns)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (operator,"病歷號重號合併","","merge_patient_ids",0,merged,len(results)-merged,
             sum(len(r["conflicts"]) for r in results),0,
             "、".join(f"{r['from_id']}->{r['to_id']}" for r in results if r["status"]=="merged")[:500]))
        conn.commit()
    except Exception as e:
        conn.rollback(); conn.close()
        raise HTTPException(status_code=500, detail=f"合併失敗已回復：{e}（備份：{backup_name}）")
    conn.close()
    return {"status":"success","merged_count":merged,"results":results,"backup":backup_name}




class ChangePatientIdSchema(BaseModel):
    from_id: str = ""
    to_id: str = ""


def _change_patient_id_plan(conn, from_raw, to_raw):
    """改號預覽：驗證原號存在、新號未占用，回傳病患資料與引用筆數。"""
    from_id = (from_raw or "").strip()
    to_id = core.clean_patient_id(to_raw or "")
    if not from_id:
        raise HTTPException(status_code=400, detail="請輸入原病歷號")
    if not to_id:
        raise HTTPException(status_code=400, detail="請輸入新病歷號")
    src = conn.execute("SELECT patient_id, name, gender, birth_date FROM patients WHERE patient_id=?",
                       (from_id,)).fetchone()
    if not src:
        # 原號也試補滿形式，方便通用改號輸入未補碼
        alt = core.clean_patient_id(from_id)
        if alt != from_id:
            src = conn.execute("SELECT patient_id, name, gender, birth_date FROM patients WHERE patient_id=?",
                               (alt,)).fetchone()
            if src:
                from_id = alt
    if not src:
        raise HTTPException(status_code=404, detail=f"查無原病歷號 {from_id}，請確認後再改號")
    if to_id == from_id:
        raise HTTPException(status_code=400, detail="新病歷號與原病歷號相同，不需改號")
    dst = conn.execute("SELECT patient_id, name, gender, birth_date FROM patients WHERE patient_id=?",
                       (to_id,)).fetchone()
    tables = _patient_id_ref_tables(conn)
    ref_counts = {}
    for t in tables:
        n = conn.execute(f"SELECT COUNT(*) FROM {t} WHERE patient_id=?", (from_id,)).fetchone()[0]
        if n:
            ref_counts[t] = n
    return {
        "from_id": from_id, "to_id": to_id,
        "patient": {"patient_id": src["patient_id"], "name": src["name"] or "",
                    "gender": src["gender"] or "", "birth_date": src["birth_date"] or ""},
        "occupied": bool(dst),
        "existing": ({"patient_id": dst["patient_id"], "name": dst["name"] or "",
                      "gender": dst["gender"] or "", "birth_date": dst["birth_date"] or ""}
                     if dst else None),
        "ref_counts": ref_counts,
        "ref_total": sum(ref_counts.values()),
        "ref_tables": tables,
    }


@app.post("/api/admin/change_patient_id/preview")
def change_patient_id_preview(data: ChangePatientIdSchema):
    conn = get_db()
    try:
        return _change_patient_id_plan(conn, data.from_id, data.to_id)
    finally:
        conn.close()


@app.post("/api/admin/change_patient_id")
def change_patient_id(data: ChangePatientIdSchema, request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    try:
        plan = _change_patient_id_plan(conn, data.from_id, data.to_id)
    finally:
        conn.close()
    if plan["occupied"]:
        e = plan["existing"]
        raise HTTPException(status_code=409,
            detail=f"新病歷號 {plan['to_id']} 已被占用（{e['name']}／生日 {e['birth_date'] or '-'}），"
                   "若是同一人請改用合併，否則請換一個正確號碼")
    backup_name = create_timestamped_backup(tag="before_change_patient_id")
    if not backup_name:
        raise HTTPException(status_code=500, detail="建立備份失敗，已取消改號")
    conn = get_db()
    try:
        # 交易內再次確認，避免預覽後被占用
        plan = _change_patient_id_plan(conn, plan["from_id"], plan["to_id"])
        if plan["occupied"]:
            raise HTTPException(status_code=409, detail=f"新病歷號 {plan['to_id']} 已被占用，請換號或改用合併")
        updated_refs = {}
        for t in plan["ref_tables"]:
            cur = conn.execute(f"UPDATE {t} SET patient_id=? WHERE patient_id=?",
                               (plan["to_id"], plan["from_id"]))
            if cur.rowcount:
                updated_refs[t] = cur.rowcount
        conn.execute("UPDATE patients SET patient_id=? WHERE patient_id=?",
                     (plan["to_id"], plan["from_id"]))
        conn.execute(
            """INSERT INTO import_logs (operator, filename, sheet_name, import_type,
               inserted, updated, skipped, conflicts, errors, ignored_columns)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (operator, "修改錯誤病歷號", "", "change_patient_id",
             0, 1, 0, 0, 0, f"{plan['from_id']}->{plan['to_id']} {plan['patient']['name']}"[:500]))
        conn.commit()
    except HTTPException:
        conn.rollback(); conn.close(); raise
    except Exception as e:
        conn.rollback(); conn.close()
        raise HTTPException(status_code=500, detail=f"改號失敗已回復：{e}（備份：{backup_name}）")
    conn.close()
    return {"status": "success", "from_id": plan["from_id"], "to_id": plan["to_id"],
            "patient": plan["patient"], "updated_refs": updated_refs, "backup": backup_name}


# ============================================================
# v7.43：造冊轉出（CSV，Excel 可直接開啟；可再轉入）
# ============================================================
@app.get("/api/reminders_export.csv")
def reminders_export(base_date_roc: str = "", advance_days: int = 3650, status: str = "all"):
    base = core.roc_to_ad_date(base_date_roc) if base_date_roc else date.today()
    rows = _reminder_todo_rows(base or date.today(), advance_days, status)
    import csv as _csv, io as _io
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["病歷號", "姓名", "提示項目", "到期動作", "執行日期", "提示天數", "提前天數", "應提示日", "狀態", "備註"])
    status_zh = {"pending": "待處理", "done": "已完成", "cancelled": "已取消"}
    for r in rows:
        w.writerow([r["patient_id"], r["name"], r["item_name"], r.get("action_label") or "",
                    r["exec_date_roc"], r["remind_days"],
                    r["advance_days"] if r.get("advance_days") is not None else "",
                    r["due_roc"], status_zh.get(r.get("status") or "pending", r.get("status")),
                    r.get("note") or ""])
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=reminders_roster.csv"})


@app.get("/api/admin/patients_export.csv")
def patients_export():
    conn = get_db()
    rows = conn.execute(
        "SELECT patient_id, name, gender, birth_date, height_cm, target_weight_kg FROM patients ORDER BY CAST(patient_id AS INTEGER)").fetchall()
    conn.close()
    import csv as _csv, io as _io
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["病歷號", "姓名", "性別", "生日", "身高", "目標體重"])
    for r in rows:
        w.writerow([r["patient_id"], r["name"],
                    "男" if r["gender"] == "male" else ("女" if r["gender"] == "female" else ""),
                    r["birth_date"] or "", r["height_cm"] or "", r["target_weight_kg"] or ""])
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=patients_roster.csv"})


# ============================================================
# v7.16：掛號排序（護理師/醫師照序號處理病患，當天人數統計）
# ============================================================
REGISTRATION_STATUSES = ("waiting", "called", "done", "cancelled")


def _reg_stats(items):
    stats = {"total": len(items), "active": 0, "waiting": 0,
             "called": 0, "done": 0, "cancelled": 0}
    for it in items:
        st = it["status"] if it["status"] in REGISTRATION_STATUSES else "waiting"
        stats[st] += 1
        if st != "cancelled":
            stats["active"] += 1
    return stats


def _now_local_str():
    """本機系統時間字串（掛號時間用，不用 SQLite CURRENT_TIMESTAMP 的 UTC）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _reg_list(conn, reg_date):
    rows = conn.execute(
        "SELECT * FROM registrations WHERE reg_date=? ORDER BY seq_no ASC, id ASC",
        (reg_date,)).fetchall()
    items = [dict(r) for r in rows]
    # v7.43：每列附註記提示彙總供姓名旁色點燈號（一次撈取彙總，勿逐列查詢）
    pids = sorted({it["patient_id"] for it in items if it.get("patient_id")})
    rem_map = {}
    text_map = {}
    if pids:
        ph = ",".join("?" * len(pids))
        for rem in conn.execute(
                "SELECT reminder_id, patient_id, sort_order, is_enabled, item_name, "
                "action_label, exec_date_roc, remind_days, advance_days, due_date, "
                "status, note, template_id FROM patient_reminders "
                f"WHERE patient_id IN ({ph}) ORDER BY sort_order ASC, reminder_id ASC",
                pids).fetchall():
            d = dict(rem)
            rem_map.setdefault(d["patient_id"], []).append(d)
        for prow in conn.execute(
                "SELECT patient_id, medical_history_text, current_meds_text "
                f"FROM patients WHERE patient_id IN ({ph})", pids).fetchall():
            text_map[prow["patient_id"]] = dict(prow)
    chronic_map = {}
    chronics_map = {}
    if pids:
        for crow in conn.execute(
                "SELECT * FROM chronic_prescriptions "
                f"WHERE patient_id IN ({ph}) AND status='active' "
                "ORDER BY start_date ASC, id ASC", pids).fetchall():
            info = _chronic_info(crow)
            chronics_map.setdefault(info["patient_id"], []).append(info)
            cur = chronic_map.get(info["patient_id"])
            if cur is None or (info["is_due"] and not cur["is_due"]):
                chronic_map[info["patient_id"]] = info
    for it in items:
        it["reminders"] = rem_map.get(it["patient_id"], [])
        t = text_map.get(it["patient_id"], {})
        it["medical_history_text"] = t.get("medical_history_text") or ""
        it["current_meds_text"] = t.get("current_meds_text") or ""
        it["chronic"] = chronic_map.get(it["patient_id"])
        it["chronics"] = chronics_map.get(it["patient_id"], [])
        it["chronic_count"] = len(it["chronics"])
    return items


def _reg_shift(conn, reg_date, from_seq, exclude_id=None):
    """自定序號插入/改號時，將該序號起的未取消者依序 +1 挪位保持唯一。
    由大到小更新，避免中途撞號。"""
    sql = ("SELECT id, seq_no FROM registrations WHERE reg_date=? AND seq_no>=? "
           "AND status<>'cancelled'")
    params = [reg_date, from_seq]
    if exclude_id is not None:
        sql += " AND id<>?"
        params.append(exclude_id)
    sql += " ORDER BY seq_no DESC, id DESC"
    for r in conn.execute(sql, params).fetchall():
        conn.execute(
            "UPDATE registrations SET seq_no=?, updated_at=? WHERE id=?",
            (r["seq_no"] + 1, _now_local_str(), r["id"]))


def _reg_parse_date(raw):
    raw = (raw or "").strip()
    if not raw:
        return date.today().isoformat()
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式錯誤（YYYY-MM-DD）")


@app.get("/api/registrations")
def list_registrations(date_param: str = Query(default="", alias="date")):
    reg_date = _reg_parse_date(date_param)
    conn = get_db()
    items = _reg_list(conn, reg_date)
    conn.close()
    return {"date": reg_date, "items": items, "stats": _reg_stats(items)}


@app.get("/api/registrations/stats")
def registration_stats(start: str = Query(default=""), end: str = Query(default="")):
    """期間掛號統計：摘要 + 逐日表（含 0 的日期）+ 名單。"""
    from datetime import timedelta
    try:
        d_start = date.fromisoformat((start or "").strip())
        d_end = date.fromisoformat((end or "").strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式錯誤（YYYY-MM-DD），請選起日與迄日")
    if d_start > d_end:
        raise HTTPException(status_code=400, detail="起日不可大於迄日，請調整期間")
    days = (d_end - d_start).days + 1
    if days > 366:
        raise HTTPException(status_code=400, detail="期間最長 366 天，請縮小查詢範圍")
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM registrations WHERE reg_date>=? AND reg_date<=? "
        "ORDER BY reg_date ASC, seq_no ASC, id ASC",
        (d_start.isoformat(), d_end.isoformat())).fetchall()
    conn.close()
    items_all = [dict(r) for r in rows]
    summary = {"total": 0, "cancelled": 0, "done": 0, "waiting": 0, "called": 0,
               "unique_patients": 0, "days": days, "daily_avg": 0}
    daily_map = {}
    patients = set()
    for it in items_all:
        st = it["status"] if it["status"] in REGISTRATION_STATUSES else "waiting"
        d = daily_map.setdefault(it["reg_date"],
                                {"count": 0, "done": 0, "cancelled": 0})
        if st == "cancelled":
            summary["cancelled"] += 1
            d["cancelled"] += 1
        else:
            summary["total"] += 1
            summary[st] += 1
            d["count"] += 1
            if st == "done":
                d["done"] += 1
            patients.add(it["patient_id"])
    summary["unique_patients"] = len(patients)
    summary["daily_avg"] = round(summary["total"] / days, 1) if days else 0
    weekday_labels = ["一", "二", "三", "四", "五", "六", "日"]
    daily = []
    cur = d_start
    while cur <= d_end:
        key = cur.isoformat()
        d = daily_map.get(key, {"count": 0, "done": 0, "cancelled": 0})
        daily.append({"date": key, "weekday": weekday_labels[cur.weekday()],
                      "count": d["count"], "done": d["done"],
                      "cancelled": d["cancelled"]})
        cur += timedelta(days=1)
    limit = 5000
    return {"start": d_start.isoformat(), "end": d_end.isoformat(),
            "summary": summary, "daily": daily,
            "items": items_all[:limit], "items_total": len(items_all),
            "truncated": len(items_all) > limit}

@app.post("/api/registrations")
def create_registration(data: RegistrationCreateSchema, request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    reg_date = _reg_parse_date(data.reg_date)
    pid = core.clean_patient_id(data.patient_id or "")
    if not pid:
        raise HTTPException(status_code=400, detail="請輸入病歷號")
    if data.seq_no is not None and data.seq_no < 1:
        raise HTTPException(status_code=400, detail="自定序號需為 1 以上的整數")
    conn = get_db()
    try:
        patient = conn.execute(
            "SELECT patient_id, name FROM patients WHERE patient_id=?", (pid,)).fetchone()
        if not patient:
            raise HTTPException(
                status_code=404,
                detail=f"查無病歷號 {pid} 的病患，請先在登錄頁建立病患資料後再掛號")
        dup = conn.execute(
            """SELECT id, seq_no FROM registrations
               WHERE reg_date=? AND patient_id=? AND status<>'cancelled'
               ORDER BY seq_no LIMIT 1""", (reg_date, pid)).fetchone()
        if dup:
            chronic_prompts = (_chronic_prompts(conn, pid, dup["id"], patient["name"] or "")
                               if reg_date == date.today().isoformat() else [])
            chronic_prompt = chronic_prompts[0] if chronic_prompts else None
            if chronic_prompt:
                items = _reg_list(conn, reg_date)
                return {"status": "already_registered", "id": dup["id"],
                        "seq_no": dup["seq_no"], "date": reg_date,
                        "items": items, "stats": _reg_stats(items),
                        "message": f"{patient['name']}（{pid}）今天已在排序單第 {dup['seq_no']} 號",
                        "chronic_prompt": chronic_prompt,
                        "chronic_prompts": chronic_prompts}
            raise HTTPException(
                status_code=409,
                detail=f"{patient['name']}（{pid}）今天已在排序單第 {dup['seq_no']} 號，不要重複掛號")
        if data.seq_no is None:
            row = conn.execute(
                """SELECT COALESCE(MAX(seq_no),0) AS m FROM registrations
                   WHERE reg_date=? AND status<>'cancelled'""", (reg_date,)).fetchone()
            seq_no = row["m"] + 1
        else:
            seq_no = int(data.seq_no)
            _reg_shift(conn, reg_date, seq_no)
        cur = conn.execute(
            """INSERT INTO registrations
               (reg_date, seq_no, patient_id, patient_name, status, note, created_by,
                created_at, updated_at)
               VALUES (?,?,?,?, 'waiting', ?, ?, ?, ?)""",
            (reg_date, seq_no, pid, patient["name"] or "",
             (data.note or "").strip(), operator,
             _now_local_str(), _now_local_str()))
        reg_id = cur.lastrowid
        # v7.43：員工輸入病歷號/生日掛號成功當下提示慢箋（僅當天掛號）
        chronic_prompts = (_chronic_prompts(conn, pid, reg_id, patient["name"] or "")
                           if reg_date == date.today().isoformat() else [])
        chronic_prompt = chronic_prompts[0] if chronic_prompts else None
        conn.commit()
        items = _reg_list(conn, reg_date)
        return {"status": "success", "id": reg_id, "seq_no": seq_no,
                "date": reg_date, "items": items, "stats": _reg_stats(items),
                "chronic_prompt": chronic_prompt, "chronic_prompts": chronic_prompts}
    finally:
        conn.close()


@app.patch("/api/registrations/{reg_id}")
def patch_registration(reg_id: int, data: RegistrationPatchSchema):
    if data.status is not None and data.status not in REGISTRATION_STATUSES:
        raise HTTPException(status_code=400, detail="狀態需為 waiting/called/done/cancelled")
    if data.seq_no is not None and data.seq_no < 1:
        raise HTTPException(status_code=400, detail="序號需為 1 以上的整數")
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM registrations WHERE id=?", (reg_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="查無此掛號紀錄")
        if data.seq_no is not None and data.seq_no != row["seq_no"]:
            _reg_shift(conn, row["reg_date"], int(data.seq_no), exclude_id=reg_id)
            conn.execute(
                "UPDATE registrations SET seq_no=?, updated_at=? WHERE id=?",
                (int(data.seq_no), _now_local_str(), reg_id))
        if data.status is not None:
            conn.execute(
                "UPDATE registrations SET status=?, updated_at=? WHERE id=?",
                (data.status, _now_local_str(), reg_id))
        if data.note is not None:
            conn.execute(
                "UPDATE registrations SET note=?, updated_at=? WHERE id=?",
                (data.note.strip(), _now_local_str(), reg_id))
        conn.commit()
        items = _reg_list(conn, row["reg_date"])
        return {"status": "success", "date": row["reg_date"],
                "items": items, "stats": _reg_stats(items)}
    finally:
        conn.close()


@app.delete("/api/registrations/{reg_id}")
def cancel_registration(reg_id: int):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM registrations WHERE id=?", (reg_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="查無此掛號紀錄")
        conn.execute(
            "UPDATE registrations SET status='cancelled', updated_at=? WHERE id=?",
            (_now_local_str(), reg_id))
        conn.commit()
        items = _reg_list(conn, row["reg_date"])
        return {"status": "success", "date": row["reg_date"],
                "items": items, "stats": _reg_stats(items)}
    finally:
        conn.close()


# ============================================================
# v7.43：快速通關施打（拷貝上次體重/藥品/劑量/排糖藥，部位相反，自動存檔）
# ============================================================
def _quick_pass_preview(conn, pid):
    patient = conn.execute(
        "SELECT patient_id, name FROM patients WHERE patient_id=?", (pid,)).fetchone()
    if not patient:
        raise HTTPException(status_code=404, detail=f"查無病歷號 {pid} 的病患，無法快速通關")
    today = date.today().isoformat()
    last = conn.execute(
        """SELECT * FROM records WHERE patient_id=? AND record_date<?
           ORDER BY record_date DESC, record_id DESC LIMIT 1""",
        (pid, today)).fetchone()
    if not last:
        raise HTTPException(status_code=400,
                            detail="此病患沒有上次追蹤紀錄，無法快速通關，請改用一般登錄")
    if last["weight_kg"] is None:
        raise HTTPException(status_code=400,
                            detail="上次紀錄沒有體重，無法快速通關，請改用一般登錄")
    if last["injection_site"] not in ("L", "R"):
        raise HTTPException(status_code=400,
                            detail="上次紀錄沒有注射部位（L/R），無法判斷相反部位，請改用一般登錄")
    today_rec = conn.execute(
        "SELECT * FROM records WHERE patient_id=? AND record_date=?",
        (pid, today)).fetchone()
    copied = {
        "weight_kg": last["weight_kg"],
        "medication": last["medication"] or "",
        "dosage": last["dosage"],
        "unit": last["unit"] or "mg",
        "sglt2_med": last["sglt2_med"] if last["sglt2_med"] in ("福適佳", "恩排糖", "無") else "無",
        "injection_site": "R" if last["injection_site"] == "L" else "L",
        "last_injection_site": last["injection_site"],
        "last_record_date": last["record_date"],
    }
    return patient, today, last, today_rec, copied


@app.get("/api/records/quick_pass/{patient_id}")
def quick_pass_preview(patient_id: str):
    pid = core.clean_patient_id(patient_id)
    conn = get_db()
    try:
        patient, today, last, today_rec, copied = _quick_pass_preview(conn, pid)
        return {"patient_id": pid, "patient_name": patient["name"] or "",
                "record_date": today, "today_exists": today_rec is not None,
                "copied": copied}
    finally:
        conn.close()


@app.post("/api/records/quick_pass")
def quick_pass(data: QuickPassSchema):
    pid = core.clean_patient_id(data.patient_id or "")
    if not pid:
        raise HTTPException(status_code=400, detail="請輸入病歷號")
    conn = get_db()
    try:
        patient, today, last, today_rec, copied = _quick_pass_preview(conn, pid)
        is_new_record = today_rec is None
        if is_new_record:
            conn.execute(
                """INSERT INTO records (patient_id, record_date, weight_kg, medication,
                       dosage, unit, injection_site, site_confirmed, doctor_notes, sglt2_med)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                (pid, today, copied["weight_kg"], copied["medication"],
                 copied["dosage"], copied["unit"], copied["injection_site"],
                 "快速通關", copied["sglt2_med"]))
        else:
            # 今天已有紀錄：只更新快速通關拷貝欄位，保留其他已登錄數據不覆蓋掉
            conn.execute(
                """UPDATE records SET weight_kg=?, medication=?, dosage=?, unit=?,
                       injection_site=?, site_confirmed=1, sglt2_med=?
                   WHERE patient_id=? AND record_date=?""",
                (copied["weight_kg"], copied["medication"], copied["dosage"],
                 copied["unit"], copied["injection_site"], copied["sglt2_med"],
                 pid, today))
        injection_count = conn.execute(
            "SELECT COUNT(*) FROM records WHERE patient_id=? AND injection_site IN ('L','R')",
            (pid,)).fetchone()[0]
        extra_test_due = False
        if is_new_record and injection_count > 0 and injection_count % 10 == 0:
            extra_test_due = conn.execute(
                "SELECT 1 FROM extra_tests WHERE patient_id=? AND record_date=?",
                (pid, today)).fetchone() is None
        registration_marked = False
        if data.mark_registration_done:
            if data.registration_id:
                cur = conn.execute(
                    """UPDATE registrations SET status='done', updated_at=?
                       WHERE id=? AND patient_id=? AND reg_date=? AND status<>'cancelled'""",
                    (_now_local_str(), data.registration_id, pid, today))
            else:
                cur = conn.execute(
                    """UPDATE registrations SET status='done', updated_at=?
                       WHERE id=(SELECT id FROM registrations
                                 WHERE reg_date=? AND patient_id=? AND status IN ('waiting','called')
                                 ORDER BY seq_no LIMIT 1)""",
                    (_now_local_str(), today, pid))
            registration_marked = cur.rowcount > 0
        conn.commit()
        record = conn.execute(
            "SELECT * FROM records WHERE patient_id=? AND record_date=?",
            (pid, today)).fetchone()
        return {"status": "success", "patient_id": pid,
                "patient_name": patient["name"] or "", "record_date": today,
                "updated_existing": not is_new_record, "copied": copied,
                "record": dict(record), "injection_count": injection_count,
                "extra_test_due": extra_test_due,
                "registration_marked_done": registration_marked}
    finally:
        conn.close()


# ============================================================
# v7.43：自助掛號（病患自行輸入生日或病歷號；序列姓名遮罩；取消需生日驗證）
# ============================================================
def _mask_name(name):
    n = (name or "").strip()
    if len(n) <= 1:
        return n
    if len(n) == 2:
        return n[0] + "O"
    return n[0] + "O" * (len(n) - 2) + n[-1]


def _selfreg_queue(conn):
    today = date.today().isoformat()
    rows = conn.execute(
        """SELECT id, seq_no, patient_name, status, created_at FROM registrations
           WHERE reg_date=? AND status<>'cancelled' ORDER BY seq_no ASC, id ASC""",
        (today,)).fetchall()
    return {"date": today, "items": [
        {"id": r["id"], "seq_no": r["seq_no"],
         "masked_name": _mask_name(r["patient_name"]),
         "status": r["status"],
         "time": str(r["created_at"] or "")[11:16]} for r in rows]}


@app.get("/api/selfreg/queue")
def selfreg_queue():
    conn = get_db()
    try:
        return _selfreg_queue(conn)
    finally:
        conn.close()


@app.post("/api/selfreg/register")
def selfreg_register(data: SelfRegRegisterSchema, request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    try:
        pid_input = (data.patient_id or "").strip()
        birth_input = (data.birth or "").strip()
        if pid_input:
            pid = core.clean_patient_id(pid_input)
            patient = conn.execute(
                "SELECT patient_id, name FROM patients WHERE patient_id=?",
                (pid,)).fetchone()
            if not patient:
                raise HTTPException(status_code=404,
                                    detail="查無此病歷號，請確認後再試，或洽櫃台協助")
        elif birth_input:
            norm = core.parse_any_date(birth_input)
            if not norm:
                raise HTTPException(status_code=400,
                                    detail="生日格式無法判別，請輸入如 0500101 或 19610101")
            rows = conn.execute(
                """SELECT patient_id, name, birth_date FROM patients
                   WHERE birth_date IS NOT NULL AND birth_date<>''""").fetchall()
            matched = [r for r in rows if core.parse_any_date(r["birth_date"]) == norm]
            matched.sort(key=lambda r: str(r["patient_id"]))
            if not matched:
                raise HTTPException(status_code=404,
                                    detail="查無此生日的病患，請確認後再試，或洽櫃台協助")
            if len(matched) > 1 and data.selected_index is None:
                return {"status": "choices",
                        "message": "有多位同生日病患，請點選您的姓名",
                        "choices": [{"index": i, "masked_name": _mask_name(r["name"])}
                                    for i, r in enumerate(matched[:50])],
                        "queue": _selfreg_queue(conn)}
            idx = data.selected_index or 0
            if idx < 0 or idx >= len(matched):
                raise HTTPException(status_code=400, detail="選擇無效，請重新輸入生日")
            patient = matched[idx]
            pid = patient["patient_id"]
        else:
            raise HTTPException(status_code=400, detail="請輸入生日或病歷號")
        today = date.today().isoformat()
        dup = conn.execute(
            """SELECT id, seq_no FROM registrations
               WHERE reg_date=? AND patient_id=? AND status<>'cancelled'
               ORDER BY seq_no LIMIT 1""", (today, pid)).fetchone()
        if dup:
            # v7.43: same-day repeat check-in still prompts chronic refill
            chronic_prompts = _chronic_prompts(conn, pid, dup["id"], patient["name"] or "")
            for cp in chronic_prompts:
                cp["message"] = "您" + cp["message"]
            chronic_prompt = chronic_prompts[0] if chronic_prompts else None
            return {"status": "already_registered", "registration_id": dup["id"],
                    "seq_no": dup["seq_no"], "masked_name": _mask_name(patient["name"]),
                    "message": f"您今天已報到，序號第 {dup['seq_no']} 號，請勿重複報到",
                    "chronic_prompt": chronic_prompt, "chronic_prompts": chronic_prompts,
                    "queue": _selfreg_queue(conn)}
        seq_no = conn.execute(
            """SELECT COALESCE(MAX(seq_no),0) AS m FROM registrations
               WHERE reg_date=? AND status<>'cancelled'""", (today,)).fetchone()["m"] + 1
        cur = conn.execute(
            """INSERT INTO registrations
               (reg_date, seq_no, patient_id, patient_name, status, note, created_by,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, 'waiting', '自助掛號', ?, ?, ?)""",
            (today, seq_no, pid, patient["name"] or "", operator,
             _now_local_str(), _now_local_str()))
        reg_id = cur.lastrowid
        chronic_prompts = _chronic_prompts(conn, pid, reg_id, patient["name"] or "")
        for cp in chronic_prompts:
            cp["message"] = "您" + cp["message"]
        chronic_prompt = chronic_prompts[0] if chronic_prompts else None
        conn.commit()
        return {"status": "success", "registration_id": reg_id,
                "seq_no": seq_no, "masked_name": _mask_name(patient["name"]),
                "message": f"掛號成功！您的序號是第 {seq_no} 號",
                "chronic_prompt": chronic_prompt, "chronic_prompts": chronic_prompts,
                "queue": _selfreg_queue(conn)}
    finally:
        conn.close()


@app.post("/api/selfreg/cancel")
def selfreg_cancel(data: SelfRegCancelSchema):
    norm = core.parse_any_date(data.birth or "")
    if not norm:
        raise HTTPException(status_code=400,
                            detail="請輸入生日驗證（例如 0500101 或 19610101）")
    conn = get_db()
    try:
        reg = conn.execute(
            "SELECT * FROM registrations WHERE id=?", (data.registration_id,)).fetchone()
        if not reg or reg["status"] == "cancelled":
            raise HTTPException(status_code=404, detail="查無此掛號，或已取消")
        if reg["status"] == "done":
            raise HTTPException(status_code=400, detail="此掛號已完成，無法取消，請洽櫃台")
        patient = conn.execute(
            "SELECT birth_date FROM patients WHERE patient_id=?",
            (reg["patient_id"],)).fetchone()
        if not patient or core.parse_any_date(patient["birth_date"] or "") != norm:
            raise HTTPException(status_code=403, detail="生日不符，無法取消此掛號")
        conn.execute(
            "UPDATE registrations SET status='cancelled', updated_at=? WHERE id=?",
            (_now_local_str(), data.registration_id))
        conn.commit()
        return {"status": "success", "message": "已取消掛號",
                "queue": _selfreg_queue(conn)}
    finally:
        conn.close()



def _selfreg_chronic_verify(conn, data):
    reg = conn.execute("SELECT * FROM registrations WHERE id=?",
                       (data.registration_id,)).fetchone()
    if not reg or reg["status"] == "cancelled":
        raise HTTPException(status_code=404, detail="查無此報到，或已取消")
    if reg["reg_date"] != date.today().isoformat():
        raise HTTPException(status_code=403, detail="此報到不是今天的紀錄，無法操作慢箋註記")
    row = conn.execute("SELECT * FROM chronic_prescriptions WHERE id=?",
                       (data.chronic_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="查無此慢箋紀錄")
    if row["patient_id"] != reg["patient_id"]:
        raise HTTPException(status_code=403, detail="慢箋與報到病患不符，無法註記")
    return reg, row


@app.post("/api/selfreg/chronic_taken")
def selfreg_chronic_taken(data: SelfRegChronicSchema, request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    try:
        reg, row = _selfreg_chronic_verify(conn, data)
        info = _chronic_mark_taken(conn, data.chronic_id, operator or "selfreg",
                                   data.expected_seq)
        conn.commit()
        return {"status": "success", "seq_no": reg["seq_no"],
                "message": f"已註記領取第 {info['taken_count']} 次慢箋藥品，報到完成，您的序號是第 {reg['seq_no']} 號",
                "chronic": {"id": info["id"], "taken_count": info["taken_count"],
                            "total_times": info["total_times"], "status": info["status"]},
                "queue": _selfreg_queue(conn)}
    except HTTPException:
        conn.rollback(); raise
    finally:
        conn.close()


@app.post("/api/selfreg/chronic_ask")
def selfreg_chronic_ask(data: SelfRegChronicSchema, request: Request):
    operator = (getattr(request.state, "user", {}) or {}).get("username", "")
    conn = get_db()
    try:
        reg, row = _selfreg_chronic_verify(conn, data)
        info = _chronic_info(row)
        if data.expected_seq is not None and int(data.expected_seq) != int(info["next_seq"] or 0):
            raise HTTPException(status_code=409,
                detail=f"第 {data.expected_seq} 次領藥已註記完成，未重複標記待詢問")
        if info["status"] != "active" or not info["is_due"]:
            raise HTTPException(status_code=409, detail="此慢箋目前不在可領期間，無需詢問櫃檯註記")
        _chronic_ask_marker(conn, reg, info, operator or "selfreg")
        conn.commit()
        return {"status": "success", "seq_no": reg["seq_no"],
                "message": f"報到完成，您的序號是第 {reg['seq_no']} 號，請向櫃檯詢問慢箋領藥",
                "queue": _selfreg_queue(conn)}
    except HTTPException:
        conn.rollback(); raise
    finally:
        conn.close()


def open_browser_delayed():
    time.sleep(1.2)
    try:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    except Exception:
        pass


if __name__ == "__main__":
    try:
        acquired, existing_port = acquire_instance_lock()
        if not acquired:
            port = existing_port or 8000
            print("=" * 60)
            print(f"  安馨診所 體重管理系統 {APP_VERSION} 已在執行中")
            print(f"  本資料夾的系統已開啟於 http://127.0.0.1:{port}")
            print("  不重複啟動，避免兩套共用同一資料庫。")
            print("  若要更新或重開，請先關閉原來的系統視窗再啟動。")
            print("=" * 60)
            try:
                webbrowser.open(f"http://127.0.0.1:{port}")
            except Exception:
                pass
            sys.exit(0)
        PORT = find_available_port(8000, 8010)
        record_instance_port(PORT)
        init_db()
        start_hourly_backup_thread()
        atexit.register(perform_exit_backup)

        lan_ip = get_local_ip()
        print("=" * 60)
        print(f"  安馨診所 體重管理系統 {APP_VERSION}")
        print(f"  本機網址: http://127.0.0.1:{PORT}")
        print(f"  區網連線: http://{lan_ip}:{PORT}  (平板/手機掃描網頁右上角 QR 即可連線)")
        print("  [提示] 使用期間請保持此視窗開啟，關閉視窗時將自動完整備份資料庫")
        print("=" * 60)

        threading.Thread(target=open_browser_delayed, daemon=True).start()
        uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
    except KeyboardInterrupt:
        perform_exit_backup()
    except Exception:
        show_fatal_error("系統啟動發生錯誤", traceback.format_exc())

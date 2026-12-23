"""獨立備援轉入前端（v7.17）。

管理程式無法啟動時使用。與管理程式共用 clinic_core 轉入核心：
原始 Excel/CSV 不需預先刪欄位或改欄名，程式自動找表頭、對應欄位、
略過無關/敏感欄位，先顯示差異預覽，確認後才備份並寫入。
"""
import os
import sqlite3
import sys
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import clinic_core as core

APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(APP_DIR, "clinic_weight.db")


class RescueImporter(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("安馨診所 - 備援資料轉入工具 v7.17（與管理程式共用核心）")
        self.geometry("920x680")
        self.minsize(820, 560)
        self.preview = None
        self.src_path = tk.StringVar()
        self.db_path = tk.StringVar(value=DEFAULT_DB)
        self.overwrite_conflicts = tk.BooleanVar(value=False)
        self._build()

    def _build(self):
        pad = {"padx": 12, "pady": 6}
        tk.Label(self, text="備援資料轉入（原始檔直接轉入，不需預先刪欄位/改欄名）",
                 font=("Microsoft JhengHei", 14, "bold")).pack(anchor="w", **pad)
        tk.Label(self, text="正常情況下請用管理程式內的「資料轉入」；本工具僅供管理程式無法啟動時備援。",
                 font=("Microsoft JhengHei", 10), fg="#64748b").pack(anchor="w", padx=12)

        frm = tk.Frame(self); frm.pack(fill=tk.X, **pad)
        tk.Label(frm, text="來源檔案：", font=("Microsoft JhengHei", 10, "bold"), width=14, anchor="w").grid(row=0, column=0, sticky="w", pady=4)
        tk.Entry(frm, textvariable=self.src_path, state="readonly").grid(row=0, column=1, sticky="ew", pady=4)
        tk.Button(frm, text="選擇 Excel/CSV...", command=self.pick_src).grid(row=0, column=2, padx=6)
        tk.Label(frm, text="目標資料庫：", font=("Microsoft JhengHei", 10, "bold"), width=14, anchor="w").grid(row=1, column=0, sticky="w", pady=4)
        tk.Entry(frm, textvariable=self.db_path).grid(row=1, column=1, sticky="ew", pady=4)
        tk.Button(frm, text="瀏覽...", command=self.pick_db).grid(row=1, column=2, padx=6)
        frm.columnconfigure(1, weight=1)

        bar = tk.Frame(self); bar.pack(fill=tk.X, **pad)
        tk.Button(bar, text="1. 自動篩選並預覽差異", font=("Microsoft JhengHei", 11, "bold"),
                  bg="#2563eb", fg="white", padx=14, pady=6, command=self.do_preview).pack(side=tk.LEFT)
        tk.Checkbutton(bar, text="衝突筆（同病歷號姓名/生日不同）也覆寫",
                       variable=self.overwrite_conflicts, font=("Microsoft JhengHei", 10)).pack(side=tk.LEFT, padx=12)
        self.btn_apply = tk.Button(bar, text="2. 備份並確認轉入", font=("Microsoft JhengHei", 11, "bold"),
                                   bg="#059669", fg="white", padx=14, pady=6,
                                   state=tk.DISABLED, command=self.do_apply)
        self.btn_apply.pack(side=tk.RIGHT)

        self.report = tk.Text(self, font=("Microsoft JhengHei", 10), wrap="word")
        self.report.pack(fill=tk.BOTH, expand=True, padx=12, pady=8)
        self.report.insert("1.0", "選擇來源檔案後，按「1. 自動篩選並預覽差異」。\n"
                                  "程式會自動找表頭列、對應病歷號/姓名/性別/生日等欄位，"
                                  "無關欄位與敏感欄位（身分證、地址、電話等）自動略過不轉入。")

    def pick_src(self):
        path = filedialog.askopenfilename(
            title="選擇原始 Excel/CSV（不需預處理）",
            filetypes=[("表格檔案", "*.xlsx *.xlsm *.csv"), ("所有檔案", "*.*")])
        if path:
            self.src_path.set(path)
            self.preview = None
            self.btn_apply.config(state=tk.DISABLED)

    def pick_db(self):
        path = filedialog.askopenfilename(title="選擇 clinic_weight.db",
                                          filetypes=[("SQLite 資料庫", "*.db"), ("所有檔案", "*.*")])
        if path:
            self.db_path.set(path)

    def _conn(self):
        conn = sqlite3.connect(self.db_path.get().strip(), timeout=15)
        conn.execute("PRAGMA journal_mode=WAL;")
        core.ensure_schema(conn)
        return conn

    def do_preview(self):
        if not self.src_path.get():
            messagebox.showwarning("未選檔案", "請先選擇來源 Excel/CSV 檔案")
            return
        try:
            sheets = core.read_table_file(self.src_path.get())
            conn = self._conn()
            try:
                self.preview = core.analyze_import(conn, sheets)
            finally:
                conn.close()
        except Exception as e:
            messagebox.showerror("預覽失敗", str(e))
            return
        p, c = self.preview, self.preview["counts"]
        lines = [
            f"轉入類型：{'提示名單' if p['import_type']=='reminders' else '病患名單'}"
            f"｜工作表：{p['sheet']}｜表頭在第 {p['header_row']} 列（自動偵測）",
            "欄位對應：" + "、".join(f"{k}←「{v}」" for k, v in p["mapping"].items()),
            f"自動略過無關欄位：{'、'.join(p['ignored_columns']) or '無'}",
            f"自動略過敏感欄位（不轉入）：{'、'.join(p['sensitive_columns']) or '無'}",
            "",
            f"總筆數 {c['total']}｜新增 {c['insert']}｜更新 {c['update']}｜無變更 {c['unchanged']}"
            f"｜衝突 {c['conflict']}｜錯誤 {c['error']}｜檔案內重複已合併 {c['duplicate_in_file']}",
            "（空白欄位不覆寫既有資料；衝突筆預設不寫入）",
        ]
        if p["conflicts"]:
            lines += ["", "衝突清單（前 200 筆）："] + \
                     [f"  第{x['row']}列 病歷號 {x['patient_id']}：{x['reason']}" for x in p["conflicts"]]
        if p["errors"]:
            lines += ["", "錯誤清單（前 200 筆）："] + \
                     [f"  第{x['row']}列 病歷號 {x['patient_id'] or '-'}：{x['reason']}" for x in p["errors"]]
        self.report.delete("1.0", tk.END)
        self.report.insert("1.0", "\n".join(lines))
        self.btn_apply.config(state=tk.NORMAL)

    def do_apply(self):
        if not self.preview:
            return
        if not messagebox.askyesno("確認轉入", "將先自動備份資料庫，再依預覽結果寫入。確定執行？"):
            return
        db = self.db_path.get().strip()
        try:
            backup = core.backup_db_file(db, os.path.join(os.path.dirname(os.path.abspath(db)), "backups"))
            conn = self._conn()
            try:
                result = core.apply_import(conn, self.preview, operator="standalone",
                                           overwrite_conflicts=self.overwrite_conflicts.get())
                c = self.preview["counts"]
                conn.execute(
                    """INSERT INTO import_logs (operator, filename, sheet_name, import_type,
                       inserted, updated, skipped, conflicts, errors, ignored_columns)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    ("standalone", os.path.basename(self.src_path.get()), self.preview["sheet"],
                     self.preview["import_type"], result["inserted"], result["updated"],
                     result["skipped"], c["conflict"], c["error"],
                     "、".join(self.preview["ignored_columns"] + self.preview["sensitive_columns"])))
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            messagebox.showerror("轉入失敗", f"{e}\n（已備份，可由管理程式還原）")
            return
        messagebox.showinfo("轉入完成",
                            f"新增 {result['inserted']} 筆、更新 {result['updated']} 筆、略過 {result['skipped']} 筆\n"
                            f"匯入前備份：{backup}")
        self.btn_apply.config(state=tk.DISABLED)
        self.preview = None


if __name__ == "__main__":
    RescueImporter().mainloop()

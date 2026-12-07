"""系统备份/恢复
- 全量备份: 数据库一致性快照 + 部署文件(compose/nginx) + 环境模板 + 恢复说明, 打成 zip 下载;
  新部署导入该 zip 即可恢复全部数据(表级拷贝, 在线执行, 无需停机)。
- 服务器端备份: 存 data/backups/, 定时任务每日生成, 按 日/周/月/季 分层保留(GFS):
  近7天每天一份、近5周每周最新一份、近6个月每月最新一份、近4个季度每季最新一份。
"""
import io, os, re, json, sqlite3, zipfile, tempfile
from datetime import datetime, date
from db import engine

APP_TAG = "fund-quant"
TABLE_ORDER = ["users", "watch_records", "agency_pool", "screening_runs", "kv_cache",
               "api_keys", "alerts", "nav_history", "screening_results", "job_logs", "api_call_logs"]
ASSETS = "/app/assets/deploy"
NAME_RE = re.compile(r"^fund-backup-\d{8}-\d{4}(\d{2})?\.zip$")

ENV_TEMPLATE = """# 部署环境变量模板(导入新部署时按实际填写, 与 docker-compose.yml 同目录命名为 .env)
# 数据库内已包含账号与全部业务数据; ADMIN_PASSWORD 仅在账号不存在时用于创建初始 admin,
# 恢复备份后请使用备份时的账号密码登录。
ADMIN_USER=admin
ADMIN_PASSWORD=请设置
JWT_SECRET=请随机生成一串长字符
SEED_DEMO=false
"""

RESTORE_README = """# 基金量化系统备份恢复说明

本 zip 为全量备份, 包含:
- fundquant.db —— 全部业务数据(账号/销售跟踪/代销池/筛选结果/净值历史/API Key/日志)
- meta.json —— 备份时间与各表记录数
- deploy/ —— 部署文件(docker-compose.yml、nginx.conf、env.template)

恢复方法(任选其一):
1. 系统内恢复(推荐): 新系统部署后用 admin 登录 → 系统管理 → 备份与恢复 →
   「导入恢复」上传本 zip, 确认后立即生效(恢复前系统会自动存一份当前状态快照)。
2. 文件恢复: 停掉 compose 项目, 把 fundquant.db 覆盖到部署目录 data/fundquant.db
   (同时删除同目录 fundquant.db-wal / fundquant.db-shm), 再启动项目。

注意: 恢复会整体替换当前数据(含账号与 API Key), 请确认备份包来源无误。
"""


def _db_file():
    url = os.getenv("DATABASE_URL", "sqlite:////data/fundquant.db")
    return url.replace("sqlite:///", "/") if url.startswith("sqlite:") else "/data/fundquant.db"


def data_dir():
    return os.path.dirname(_db_file())


def backup_dir():
    d = os.path.join(data_dir(), "backups")
    os.makedirs(d, exist_ok=True)
    return d


def _snapshot_bytes():
    """SQLite 在线备份 API 取一致性快照(不阻塞写入, 不含游离 WAL)。"""
    src = sqlite3.connect(_db_file())
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        dst = sqlite3.connect(tmp)
        src.backup(dst)
        dst.close()
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        src.close()
        os.unlink(tmp)


def make_backup_zip(kind="full"):
    con = sqlite3.connect(_db_file())
    counts = {}
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        try:
            counts[t] = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except Exception:
            pass
    con.close()
    meta = {"app": APP_TAG, "kind": kind,
            "created_at": datetime.now().isoformat(timespec="seconds"), "tables": counts}
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("fundquant.db", _snapshot_bytes())
        z.writestr("meta.json", json.dumps(meta, ensure_ascii=False, indent=1))
        for fn in ("docker-compose.yml", "nginx.conf"):
            p = os.path.join(ASSETS, fn)
            if os.path.exists(p):
                z.write(p, f"deploy/{fn}")
        z.writestr("deploy/env.template", ENV_TEMPLATE)
        z.writestr("README-RESTORE.md", RESTORE_README)
    return bio.getvalue()


def save_server_backup(kind="auto"):
    name = "fund-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".zip"
    with open(os.path.join(backup_dir(), name), "wb") as f:
        f.write(make_backup_zip(kind))
    prune_backups()
    return name


def list_backups():
    out = []
    for fn in sorted(os.listdir(backup_dir()), reverse=True):
        if NAME_RE.match(fn):
            st = os.stat(os.path.join(backup_dir(), fn))
            out.append({"name": fn, "size": st.st_size,
                        "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")})
    return out


def backup_path(name):
    if not NAME_RE.match(name or ""):
        return None
    p = os.path.join(backup_dir(), name)
    return p if os.path.exists(p) else None


def _bdate(fn):
    return datetime.strptime(fn[12:20], "%Y%m%d").date()


def prune_backups(now=None):
    """GFS 分层保留: 日7 / 周5周内 / 月6月内 / 季4季内, 各层取该周期最新一份。"""
    now = now or date.today()
    files = sorted([fn for fn in os.listdir(backup_dir()) if NAME_RE.match(fn)], key=_bdate)
    if not files:
        return []

    def newest_by(keyfn):
        groups = {}
        for fn in files:
            groups.setdefault(keyfn(_bdate(fn)), []).append(fn)
        return {g[-1] for g in groups.values()}

    week_new = newest_by(lambda d: (d.isocalendar()[0], d.isocalendar()[1]))
    month_new = newest_by(lambda d: (d.year, d.month))
    quarter_new = newest_by(lambda d: (d.year, (d.month - 1) // 3))
    deleted = []
    for fn in files:
        age = (now - _bdate(fn)).days
        keep = (age <= 7
                or (fn in week_new and age <= 35)
                or (fn in month_new and age <= 186)
                or (fn in quarter_new and age <= 372))
        if not keep:
            os.unlink(os.path.join(backup_dir(), fn))
            deleted.append(fn)
    return deleted


def restore_from_zip(data: bytes):
    """把备份 zip 的数据库按表拷回当前库(在线恢复)。恢复前先给当前状态存一份快照。"""
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    if "fundquant.db" not in names:
        raise ValueError("备份包缺少 fundquant.db")
    if "meta.json" in names:
        meta = json.loads(z.read("meta.json"))
        if meta.get("app") not in (None, APP_TAG):
            raise ValueError("不是本系统的备份包")
    save_server_backup("pre-restore")
    fd, tmp = tempfile.mkstemp(dir=data_dir(), suffix=".db")
    os.close(fd)
    counts = {}
    try:
        with open(tmp, "wb") as f:
            f.write(z.read("fundquant.db"))
        # 用原生 sqlite3 连接做表级拷贝(避开 ORM 连接池的语句游标占用导致 DETACH 锁冲突)
        con = sqlite3.connect(_db_file(), timeout=30)
        try:
            con.execute("PRAGMA busy_timeout=30000")
            con.execute(f"ATTACH DATABASE '{tmp}' AS srcdb")
            src_tables = {r[0] for r in con.execute(
                "SELECT name FROM srcdb.sqlite_master WHERE type='table'").fetchall()}
            for t in TABLE_ORDER:
                if t not in src_tables:
                    continue
                src_cols = [r[1] for r in con.execute(f"PRAGMA srcdb.table_info({t})").fetchall()]
                dst_cols = [r[1] for r in con.execute(f"PRAGMA table_info({t})").fetchall()]
                cols = [c for c in dst_cols if c in src_cols]
                if not cols:
                    continue
                collist = ",".join(f'"{c}"' for c in cols)
                con.execute(f'DELETE FROM "{t}"')
                con.execute(f'INSERT INTO "{t}" ({collist}) SELECT {collist} FROM srcdb."{t}"')
                counts[t] = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            con.commit()
            con.execute("DETACH DATABASE srcdb")
        finally:
            con.close()
    finally:
        for suf in ("", "-wal", "-shm"):
            try: os.unlink(tmp + suf)
            except OSError: pass
    return counts

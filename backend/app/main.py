import io, json, os, threading
from datetime import datetime, date
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Header
from fastapi.responses import FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional
import jwt as jwtlib

from db import Base, engine, SessionLocal, get_db
from models import User, WatchRecord, Alert, AgencyPool, ScreeningRun, ScreeningResult, JobLog, NavHistory, ApiKey, ApiCallLog
from security import hash_password, verify_password, make_token, parse_token, gen_api_key, hash_api_key
import jobs as jobmod
import sources

Base.metadata.create_all(bind=engine)

def _migrate():
    """轻量迁移: 给已存在的 watch_records 补 sort_order 列并按 id 初始化。"""
    if not str(engine.url).startswith("sqlite"):
        return
    with engine.begin() as con:
        cols = [r[1] for r in con.exec_driver_sql("PRAGMA table_info(watch_records)")]
        if cols and "sort_order" not in cols:
            con.exec_driver_sql("ALTER TABLE watch_records ADD COLUMN sort_order INTEGER DEFAULT 0")
            con.exec_driver_sql("UPDATE watch_records SET sort_order = id * 10")
        if cols and "category" not in cols:
            con.exec_driver_sql("ALTER TABLE watch_records ADD COLUMN category VARCHAR(16) DEFAULT ''")

_migrate()
app = FastAPI(title="基金量化分析系统", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# ---------- 初始化: 管理员 + 示例数据 ----------
DEFAULT_PASSWORD = "admin"

def seed():
    db = SessionLocal()
    admin_user = os.getenv("ADMIN_USER", "admin")
    admin_pw = os.getenv("ADMIN_PASSWORD", DEFAULT_PASSWORD)
    u = db.query(User).filter_by(username=admin_user).first()
    if not u:
        db.add(User(username=admin_user, password_hash=hash_password(admin_pw), role="admin"))
        db.commit()
    elif not verify_password(admin_pw, u.password_hash):
        # 管理员密码以部署环境为准: 改 .env 后重启即生效
        u.password_hash = hash_password(admin_pw)
        db.commit()
    if os.getenv("SEED_DEMO", "true").lower() == "true" and db.query(WatchRecord).count() == 0:
        demo = [
            ("000001", "华夏成长混合", date(2026, 11, 2), 0.9390, "示例-可删"),
            ("161725", "招商中证白酒指数(LOF)A", date(2026, 11, 2), 0.5877, "示例-可删"),
            ("110011", "易方达优质精选混合(QDII)", date(2026, 11, 2), 4.0490, "示例-可删"),
        ]
        for code, name, sd, nav, note in demo:
            db.add(WatchRecord(owner=admin_user, fund_code=code, fund_name=name, sale_date=sd, sale_nav=nav, note=note))
        for code, name in [("000001", "华夏成长混合"), ("161725", "招商中证白酒指数(LOF)A"), ("110011", "易方达优质精选混合(QDII)"),
                           ("005825", "申万菱信智能驱动股票A"), ("002289", "华商改革创新股票A")]:
            db.add(AgencyPool(batch="default", fund_code=code, fund_name=name))
        db.commit()
    db.close()

seed()

# ---------- 鉴权 ----------
def _agent_principal(raw_key: str, db):
    k = db.query(ApiKey).filter_by(key_hash=hash_api_key(raw_key), revoked=False).first()
    if not k:
        raise HTTPException(401, "API Key 无效或已吊销")
    k.last_used_at = datetime.now()
    db.commit()
    return {"username": f"agent:{k.name}", "role": "agent", "key_id": k.id, "key_name": k.name,
            "scopes": {s.strip() for s in (k.scopes or "read").split(",") if s.strip()}}

def current_user(authorization: str = Header(default=""), x_api_key: str = Header(default=""), db=Depends(get_db)):
    if x_api_key:
        return _agent_principal(x_api_key.strip(), db)
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "未登录")
    token = authorization[7:].strip()
    if token.startswith("fqk_"):
        return _agent_principal(token, db)
    try:
        p = parse_token(token)
        return {"username": p["sub"], "role": p.get("role", "manager"), "scopes": {"read", "write"}}
    except jwtlib.PyJWTError:
        raise HTTPException(401, "登录已过期")

def need(user, scope: str):
    """scope 门禁: read=只读查询, write=写操作。网页登录用户(JWT)恒有 read+write; Agent 按密钥 scopes。"""
    if scope not in user.get("scopes", {"read", "write"}):
        raise HTTPException(403, f"该 API Key 无 {scope} 权限")

class LoginIn(BaseModel):
    username: str
    password: str

@app.post("/api/auth/login")
def login(body: LoginIn, db=Depends(get_db)):
    u = db.query(User).filter_by(username=body.username).first()
    if not u or not verify_password(body.password, u.password_hash):
        raise HTTPException(401, "用户名或密码错误")
    return {"token": make_token(u.username, u.role), "username": u.username, "role": u.role}

@app.get("/api/me")
def me(user=Depends(current_user), db=Depends(get_db)):
    if user.get("role") == "agent":
        return {"username": user["username"], "role": "agent", "key_name": user.get("key_name"),
                "scopes": sorted(user.get("scopes", [])), "using_default_password": False}
    u = db.query(User).filter_by(username=user["username"]).first()
    using_default = bool(u and verify_password(DEFAULT_PASSWORD, u.password_hash))
    return {"username": user["username"], "role": user["role"], "using_default_password": using_default}

@app.get("/api/health")
def health():
    return {"ok": True, "time": datetime.now().isoformat()}

# ---------- 账号管理(仅 admin) ----------
def require_web_user(user):
    if user.get("role") not in ("admin", "manager", "viewer"):
        raise HTTPException(403, "仅网页登录用户可查看")

def require_admin(user):
    if user.get("role") != "admin":
        raise HTTPException(403, "仅管理员(admin 网页登录)可执行此操作")

class UserIn(BaseModel):
    username: str
    password: str
    role: Optional[str] = "manager"

class PwIn(BaseModel):
    password: str

class MyPwIn(BaseModel):
    old_password: str
    new_password: str

@app.get("/api/users")
def list_users(user=Depends(current_user), db=Depends(get_db)):
    require_admin(user)
    return [{"id": u.id, "username": u.username, "role": u.role, "created_at": str(u.created_at)}
            for u in db.query(User).order_by(User.id).all()]

@app.post("/api/users")
def create_user(body: UserIn, user=Depends(current_user), db=Depends(get_db)):
    require_admin(user)
    if body.role not in ("admin", "manager", "viewer"):
        raise HTTPException(400, "角色只能是 admin/manager/viewer")
    if db.query(User).filter_by(username=body.username).first():
        raise HTTPException(400, "用户名已存在")
    u = User(username=body.username.strip(), password_hash=hash_password(body.password), role=body.role)
    db.add(u); db.commit(); db.refresh(u)
    return {"id": u.id, "username": u.username, "role": u.role}

@app.post("/api/users/{uid}/password")
def reset_user_password(uid: int, body: PwIn, user=Depends(current_user), db=Depends(get_db)):
    require_admin(user)
    u = db.get(User, uid)
    if not u: raise HTTPException(404, "用户不存在")
    u.password_hash = hash_password(body.password); db.commit()
    return {"ok": True}

@app.delete("/api/users/{uid}")
def delete_user(uid: int, user=Depends(current_user), db=Depends(get_db)):
    require_admin(user)
    u = db.get(User, uid)
    if not u: raise HTTPException(404, "用户不存在")
    if u.username == user["username"]:
        raise HTTPException(400, "不能删除自己")
    db.delete(u); db.commit()
    return {"ok": True}

@app.post("/api/me/password")
def change_my_password(body: MyPwIn, user=Depends(current_user), db=Depends(get_db)):
    u = db.query(User).filter_by(username=user["username"]).first()
    if not u or not verify_password(body.old_password, u.password_hash):
        raise HTTPException(400, "原密码不正确")
    if len(body.new_password) < 6:
        raise HTTPException(400, "新密码至少 6 位")
    u.password_hash = hash_password(body.new_password); db.commit()
    return {"ok": True}

# ---------- 仪表盘 ----------
@app.get("/api/dashboard")
def dashboard(user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    watches = db.query(WatchRecord).all()
    alerts = db.query(Alert).order_by(Alert.id.desc()).limit(10).all()
    regime = jobmod.get_kv(db, "market_regime", {})
    industry = jobmod.get_kv(db, "industry_sw", {})
    last_jobs = {}
    for job in ["watch_update", "market_regime", "industry_sw", "screening"]:
        jl = db.query(JobLog).filter_by(job=job).order_by(JobLog.id.desc()).first()
        if jl:
            last_jobs[job] = {"status": jl.status, "at": str(jl.finished_at or jl.started_at), "detail": jl.detail}
    return {
        "watch_count": len(watches),
        "hit_count": sum(1 for w in watches if w.status == "hit"),
        "warn_down_count": sum(1 for w in watches if w.status == "warn_down"),
        "pool_count": db.query(AgencyPool).count(),
        "alerts": [{"id": a.id, "fund_code": a.fund_code, "fund_name": a.fund_name, "date": str(a.triggered_date),
                    "ret_pct": a.ret_pct, "contacted": a.contacted} for a in alerts],
        "regime": regime,
        "industry_top": (industry.get("rows") or [])[:5],
        "industry_bottom": (industry.get("rows") or [])[-5:],
        "industry_updated": industry.get("updated"),
        "last_jobs": last_jobs,
        "algo_version": jobmod.ALGO_VERSION,
    }

# ---------- 需求一: 跟踪 ----------
class WatchIn(BaseModel):
    fund_code: str
    fund_name: Optional[str] = ""
    sale_date: Optional[str] = None   # 缺省=今天
    sale_nav: Optional[float] = None  # 缺省=None: 待对齐, 更新净值时按销售日自动匹配
    target_pct: Optional[float] = 5.0
    manager: Optional[str] = ""
    note: Optional[str] = ""
    category: Optional[str] = ""  # 偏债 / 股债 / 偏股 / 定投

def watch_out(w: WatchRecord, ret7=None, ret30=None, ret90=None, ret180=None, ret360=None):
    return {"id": w.id, "fund_code": w.fund_code, "fund_name": w.fund_name, "sale_date": str(w.sale_date),
            "sale_nav": w.sale_nav if w.sale_nav else None, "pending_align": not bool(w.sale_nav),
            "target_pct": w.target_pct, "manager": w.manager, "note": w.note,
            "category": w.category or "",
            "latest_date": str(w.latest_date) if w.latest_date else None, "latest_nav": w.latest_nav,
            "latest_cum_nav": w.latest_cum_nav, "daily_pct": w.daily_pct, "ret_pct": w.ret_pct, "status": w.status,
            "week_ret_pct": ret7, "ret_7d": ret7, "ret_30d": ret30, "ret_90d": ret90,
            "ret_180d": ret180, "ret_360d": ret360}

def _period_ret(db, w: WatchRecord, days: int):
    """区间收益率(滚动 days 日): 最新净值 vs days 天前最近一个净值日的单位净值; 历史不足返回 None"""
    if not w.latest_date or not w.latest_nav:
        return None
    from datetime import timedelta
    anchor = w.latest_date - timedelta(days=days)
    row = (db.query(NavHistory).filter(NavHistory.fund_code == w.fund_code, NavHistory.date <= anchor)
           .order_by(NavHistory.date.desc()).first())
    if not row or not row.unit_nav:
        return None
    return (w.latest_nav / row.unit_nav - 1) * 100

def _watch_full(db, w: WatchRecord):
    return watch_out(w, _period_ret(db, w, 7), _period_ret(db, w, 30), _period_ret(db, w, 90),
                     _period_ret(db, w, 180), _period_ret(db, w, 360))

@app.get("/api/watch")
def list_watch(user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    return [_watch_full(db, w) for w in db.query(WatchRecord).order_by(WatchRecord.sort_order, WatchRecord.id).all()]

@app.post("/api/watch/reorder")
def reorder_watch(body: dict, user=Depends(current_user), db=Depends(get_db)):
    need(user, "write")
    rows = {w.id: w for w in db.query(WatchRecord).all()}
    n = 0
    for i, wid in enumerate(body.get("ids") or []):
        w = rows.get(int(wid))
        if w:
            w.sort_order = (i + 1) * 10
            n += 1
    db.commit()
    return {"ok": True, "updated": n}

# ---------- 销售跟踪导出(列可配置, xlsx / html) ----------
WATCH_EXPORT_FIELDS = [
    ("fund_code", "基金代码"), ("fund_name", "基金名称"), ("category", "分类"), ("sale_date", "销售日期"),
    ("sale_nav", "销售日净值"), ("latest_date", "最新净值日期"), ("latest_nav", "最新净值"),
    ("latest_cum_nav", "累计净值"), ("daily_pct", "日涨幅%"), ("week_ret_pct", "7天收益率%"),
    ("ret_30d", "30天收益率%"), ("ret_90d", "90天收益率%"),
    ("ret_180d", "180天收益率%"), ("ret_360d", "360天收益率%"),
    ("ret_pct", "收益率%"), ("target_pct", "目标%"), ("status", "状态"),
    ("manager", "理财经理"), ("note", "备注"),
]
STATUS_CN = {"tracking": "跟踪中", "hit": "已达目标", "warn_down": "回撤预警", "pending": "待对齐"}
NAV_KEYS = {"sale_nav", "latest_nav", "latest_cum_nav"}
PCT_KEYS = {"daily_pct", "week_ret_pct", "ret_7d", "ret_30d", "ret_90d", "ret_180d", "ret_360d", "ret_pct", "target_pct"}
CATEGORIES = {"偏债", "股债", "偏股", "定投"}

@app.get("/api/watch/export")
def export_watch(format: str = "xlsx", cols: str = "", user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    rows = [_watch_full(db, w) for w in db.query(WatchRecord).order_by(WatchRecord.sort_order, WatchRecord.id).all()]
    want = [c.strip() for c in cols.split(",") if c.strip()]
    fields = [(k, lbl) for k, lbl in WATCH_EXPORT_FIELDS if not want or k in want]
    if not fields:
        raise HTTPException(400, "至少选择一列")
    def val(r, k):
        v = r.get(k)
        if v is None:
            return ""
        if k == "status":
            return STATUS_CN.get(v, v)
        if k in NAV_KEYS:
            return round(float(v), 4)
        if k in PCT_KEYS:
            return round(float(v), 2)
        return v
    ts = datetime.now().strftime("%Y%m%d%H%M")
    if format == "html":
        import html as htmlmod
        head = "".join(f"<th>{lbl}</th>" for _, lbl in fields)
        trs = ""
        for r in rows:
            tds = ""
            for k, _ in fields:
                v = val(r, k)
                if k in PCT_KEYS and isinstance(v, (int, float)):
                    cls = "up" if v > 0 else ("down" if v < 0 else "")
                    tds += f'<td class="{cls}">{"+" if v > 0 else ""}{v:.2f}%</td>'
                else:
                    tds += f"<td>{htmlmod.escape(str(v))}</td>"
            trs += f"<tr>{tds}</tr>"
        page = f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><title>销售跟踪导出</title>
<style>body{{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;margin:32px;color:#1c1c1e}}
h1{{font-size:20px}}p{{color:#666;font-size:13px}}table{{border-collapse:collapse;width:100%;font-size:13px}}
th,td{{border:1px solid #d9d9de;padding:7px 10px;text-align:left;white-space:nowrap}}
th{{background:#f2f2f7}}.up{{color:#d70015}}.down{{color:#0a8a3a}}</style></head><body>
<h1>基金销售跟踪</h1><p>导出时间 {datetime.now().strftime("%Y-%m-%d %H:%M")} · 共 {len(rows)} 条 · 区间收益率=最新净值较7/30/90/180/360天前净值(滚动) · 内部研究与销售辅助, 不承诺收益</p>
<table><tr>{head}</tr>{trs}</table></body></html>"""
        return Response(page, media_type="text/html; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="watch-export-{ts}.html"'})
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "销售跟踪"
    ws.append([lbl for _, lbl in fields])
    for cell in ws[1]:
        cell.font = Font(bold=True); cell.fill = PatternFill("solid", fgColor="F2F2F7")
    for r in rows:
        ws.append([val(r, k) for k, _ in fields])
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = max(11, min(26, max(len(str(c.value or "")) for c in col) * 1.9 + 4))
    bio = io.BytesIO(); wb.save(bio)
    return Response(bio.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="watch-export-{ts}.xlsx"'})

@app.post("/api/watch")
def add_watch(body: WatchIn, user=Depends(current_user), db=Depends(get_db)):
    need(user, "write")
    code = body.fund_code.strip().zfill(6)
    name = body.fund_name or ""
    if not name:
        try: name = sources.em_fund_name(code)
        except Exception: name = ""
    sale_date = (datetime.strptime(body.sale_date, "%Y-%m-%d").date() if body.sale_date
                 else datetime.now().date())
    top = db.query(WatchRecord).order_by(WatchRecord.sort_order.desc()).first()
    w = WatchRecord(owner=user["username"], fund_code=code, fund_name=name,
                    sale_date=sale_date, sort_order=((top.sort_order or 0) + 10) if top else 10,
                    sale_nav=body.sale_nav or 0.0,  # 0=待对齐(更新时按销售日净值自动匹配)
                    status="pending" if not body.sale_nav else "tracking",
                    target_pct=body.target_pct or 5.0,
                    category=body.category if body.category in CATEGORIES else "",
                    manager=body.manager or "", note=body.note or "")
    db.add(w); db.commit(); db.refresh(w)
    return watch_out(w)

@app.put("/api/watch/{wid}")
def edit_watch(wid: int, body: WatchIn, user=Depends(current_user), db=Depends(get_db)):
    need(user, "write")
    w = db.get(WatchRecord, wid)
    if not w: raise HTTPException(404, "记录不存在")
    if body.sale_date:
        w.sale_date = datetime.strptime(body.sale_date, "%Y-%m-%d").date()
    if body.sale_nav is not None:
        w.sale_nav = body.sale_nav
    w.target_pct = body.target_pct or 5.0
    if body.category is not None:
        w.category = body.category if body.category in CATEGORIES else ""
    w.manager = body.manager or ""; w.note = body.note or ""
    if not w.sale_nav:
        w.ret_pct = None; w.status = "pending"
    elif w.latest_nav:
        w.ret_pct = (w.latest_nav - w.sale_nav) / w.sale_nav * 100
        w.status = "hit" if w.ret_pct >= w.target_pct else ("warn_down" if w.ret_pct <= -5 else "tracking")
    db.commit()
    return watch_out(w)

@app.delete("/api/watch/{wid}")
def del_watch(wid: int, user=Depends(current_user), db=Depends(get_db)):
    need(user, "write")
    w = db.get(WatchRecord, wid)
    if w: db.delete(w); db.commit()
    return {"ok": True}

@app.post("/api/watch/update")
def update_watch(user=Depends(current_user)):
    need(user, "write")
    return jobmod.update_watchlist()

@app.get("/api/alerts")
def list_alerts(user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    return [{"id": a.id, "fund_code": a.fund_code, "fund_name": a.fund_name, "date": str(a.triggered_date),
             "ret_pct": a.ret_pct, "nav": a.nav, "contacted": a.contacted}
            for a in db.query(Alert).order_by(Alert.id.desc()).limit(100).all()]

@app.post("/api/alerts/{aid}/contacted")
def mark_contacted(aid: int, user=Depends(current_user), db=Depends(get_db)):
    need(user, "write")
    a = db.get(Alert, aid)
    if a: a.contacted = True; db.commit()
    return {"ok": True}

# ---------- 代销池 ----------
@app.get("/api/pool")
def list_pool(user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    return [{"id": p.id, "fund_code": p.fund_code, "fund_name": p.fund_name, "fund_type": p.fund_type, "risk_level": p.risk_level}
            for p in db.query(AgencyPool).filter_by(batch="default").order_by(AgencyPool.id).all()]

class PoolIn(BaseModel):
    codes: list[str]

@app.post("/api/pool/add")
def pool_add(body: PoolIn, user=Depends(current_user), db=Depends(get_db)):
    need(user, "write")
    added = 0
    for raw in body.codes:
        code = str(raw).strip().zfill(6)
        if not code.isdigit(): continue
        if db.query(AgencyPool).filter_by(batch="default", fund_code=code).first(): continue
        name = ""
        try: name = sources.em_fund_name(code)
        except Exception: pass
        db.add(AgencyPool(batch="default", fund_code=code, fund_name=name)); added += 1
    db.commit()
    return {"added": added, "total": db.query(AgencyPool).filter_by(batch="default").count()}

@app.delete("/api/pool/{pid}")
def pool_del(pid: int, user=Depends(current_user), db=Depends(get_db)):
    need(user, "write")
    p = db.get(AgencyPool, pid)
    if p: db.delete(p); db.commit()
    return {"ok": True}

@app.post("/api/pool/import")
async def pool_import(file: UploadFile = File(...), user=Depends(current_user), db=Depends(get_db)):
    need(user, "write")
    content = await file.read()
    codes = []
    fname = (file.filename or "").lower()
    if fname.endswith(".csv"):
        import csv
        rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig", "ignore"))))
        for r in rows:
            for cell in r:
                c = str(cell).strip()
                if c.isdigit() and len(c) == 6: codes.append(c)
    elif fname.endswith((".xlsx", ".xls")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True)
        ws = wb.active
        for row in ws.iter_rows(values_only=True):
            for cell in row or []:
                c = str(cell).strip() if cell is not None else ""
                if c.isdigit() and len(c) == 6: codes.append(c)
    else:
        raise HTTPException(400, "只支持 csv / xlsx")
    added = 0
    for code in dict.fromkeys(codes):
        if db.query(AgencyPool).filter_by(batch="default", fund_code=code).first(): continue
        db.add(AgencyPool(batch="default", fund_code=code)); added += 1
    db.commit()
    return {"found_codes": len(set(codes)), "added": added, "total": db.query(AgencyPool).filter_by(batch="default").count()}

# ---------- 需求二: 筛选 ----------
class ScreenIn(BaseModel):
    regime: Optional[str] = None
    weights: Optional[dict] = None

@app.post("/api/screening/run")
def screening_run(body: ScreenIn, user=Depends(current_user)):
    need(user, "write")
    # 同步执行可能数分钟: 放后台线程, 前端轮询 runs 状态
    def _run():
        try: jobmod.run_screening(regime=body.regime, weights=body.weights)
        except Exception: pass
    t = threading.Thread(target=_run, daemon=True); t.start()
    return {"started": True}

@app.get("/api/screening/runs")
def screening_runs(user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    return [{"id": r.id, "created_at": str(r.created_at), "regime": r.regime, "status": r.status,
             "universe": r.universe_count, "pool": r.pool_count, "note": r.note}
            for r in db.query(ScreeningRun).order_by(ScreeningRun.id.desc()).limit(20).all()]

@app.get("/api/screening/runs/{rid}/results")
def screening_results(rid: int, user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    return [{"fund_code": r.fund_code, "fund_name": r.fund_name, "fund_type": r.fund_type, "score": r.score,
             "persist": r.persist, "risk_adj": r.risk_adj, "dd_score": r.dd_score, "momentum": r.momentum,
             "long_score": r.long_score, "max_dd": r.max_dd, "sharpe": r.sharpe, "calmar": r.calmar,
             "r1m": r.r1m, "r3m": r.r3m, "r1y": r.r1y, "r3y": r.r3y, "risk_tag": r.risk_tag, "reason": r.reason}
            for r in db.query(ScreeningResult).filter_by(run_id=rid).order_by(ScreeningResult.score.desc()).all()]

@app.post("/api/screening/publish/{rid}")
def screening_publish(rid: int, user=Depends(current_user), db=Depends(get_db)):
    if user["role"] != "admin": raise HTTPException(403, "仅主管(admin)可发布")
    for r in db.query(ScreeningResult).filter_by(run_id=rid).all(): r.published = True
    db.commit()
    return {"ok": True}

# ---------- 基金详情 ----------
@app.get("/api/funds/{code}")
def fund_detail(code: str, user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    code = code.strip().zfill(6)
    name, hist = sources.em_fund_history(code)
    for d, nav in hist:
        if not db.query(NavHistory).filter_by(fund_code=code, date=d).first():
            db.add(NavHistory(fund_code=code, date=d, unit_nav=nav))
    db.commit()
    series = [{"date": str(d), "nav": n} for d, n in hist]
    met = {}
    try:
        m = jobmod._fund_metrics(code)
        if m: met = m
    except Exception: pass
    def period(days):
        if len(hist) > days: return round((hist[-1][1] / hist[-1 - days][1] - 1) * 100, 2)
        return None
    return {"code": code, "name": name, "latest_date": str(hist[-1][0]) if hist else None,
            "latest_nav": hist[-1][1] if hist else None,
            "returns": {"r1m": period(21), "r3m": period(63), "r6m": period(126), "r1y": period(252), "r3y": period(756)},
            "metrics": met, "series": series[-756:]}

# ---------- 行业与系统 ----------
@app.get("/api/industry")
def industry(user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    return jobmod.get_kv(db, "industry_sw", {"rows": [], "updated": None})

@app.post("/api/system/run-job")
def run_job(body: dict, user=Depends(current_user)):
    need(user, "write")
    job = body.get("job")
    def _run():
        try:
            if job == "watch_update": jobmod.update_watchlist()
            elif job == "market_regime": jobmod.update_market_regime()
            elif job == "industry_sw": jobmod.update_industry()
        except Exception: pass
    threading.Thread(target=_run, daemon=True).start()
    return {"started": True, "job": job}

@app.get("/api/system/status")
def system_status(user=Depends(current_user), db=Depends(get_db)):
    need(user, "read")
    logs = db.query(JobLog).order_by(JobLog.id.desc()).limit(30).all()
    return {"jobs": [{"id": l.id, "job": l.job, "status": l.status, "started": str(l.started_at),
                      "finished": str(l.finished_at) if l.finished_at else None, "detail": l.detail} for l in logs],
            "sources": [
                {"name": "AkShare(主源)", "role": "基金排行/历史净值校验/申万行业", "note": "免费, 无SLA"},
                {"name": "东方财富直连", "role": "最新净值/历史净值/指数日线", "note": "免费, 无SLA"},
                {"name": "BaoStock", "role": "股票/指数校验(预留)", "note": "免费免注册"},
                {"name": "官方源", "role": "指数成分/行业分类季度校准(人工)", "note": "中证/申万/巨潮"},
            ], "algo_version": jobmod.ALGO_VERSION}


# ---------- 备份与恢复(仅 admin) ----------
def _admin_only(user):
    if user["role"] != "admin":
        raise HTTPException(403, "仅主管(admin)可操作备份")

@app.get("/api/system/full-backup")
def full_backup(user=Depends(current_user)):
    _admin_only(user)
    import backup as bk
    data = bk.make_backup_zip("full")
    fn = "fund-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".zip"
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})

@app.post("/api/system/restore")
async def restore_upload(file: UploadFile = File(...), user=Depends(current_user)):
    _admin_only(user)
    import backup as bk
    try:
        counts = bk.restore_from_zip(await file.read())
    except Exception as e:
        raise HTTPException(400, f"恢复失败: {str(e)[:200]}")
    return {"ok": True, "tables": counts}

@app.get("/api/system/backups")
def backups_list(user=Depends(current_user), db=Depends(get_db)):
    _admin_only(user)
    import backup as bk
    return {"enabled": jobmod.get_kv(db, "backup_enabled", True) is not False,
            "backups": bk.list_backups(),
            "policy": "每天02:30自动备份; 保留: 近7天每天一份 / 近5周每周一份 / 近6个月每月一份 / 近4个季度每季一份"}

@app.post("/api/system/backups")
def backups_create(user=Depends(current_user)):
    _admin_only(user)
    import backup as bk
    return {"ok": True, "name": bk.save_server_backup("manual")}

@app.put("/api/system/backups/config")
def backups_config(body: dict, user=Depends(current_user), db=Depends(get_db)):
    _admin_only(user)
    jobmod.set_kv(db, "backup_enabled", bool(body.get("enabled", True)))
    return {"ok": True, "enabled": bool(body.get("enabled", True))}

@app.get("/api/system/backups/{name}/download")
def backups_download(name: str, user=Depends(current_user)):
    _admin_only(user)
    import backup as bk
    p = bk.backup_path(name)
    if not p: raise HTTPException(404, "备份不存在")
    return FileResponse(p, media_type="application/zip", filename=name)

@app.post("/api/system/backups/{name}/restore")
def backups_restore(name: str, user=Depends(current_user)):
    _admin_only(user)
    import backup as bk
    p = bk.backup_path(name)
    if not p: raise HTTPException(404, "备份不存在")
    try:
        with open(p, "rb") as f:
            counts = bk.restore_from_zip(f.read())
    except Exception as e:
        raise HTTPException(400, f"恢复失败: {str(e)[:200]}")
    return {"ok": True, "tables": counts}

@app.delete("/api/system/backups/{name}")
def backups_delete(name: str, user=Depends(current_user)):
    _admin_only(user)
    import backup as bk
    p = bk.backup_path(name)
    if not p: raise HTTPException(404, "备份不存在")
    os.unlink(p)
    return {"ok": True}


# ---------- Agent 接入管理(仅 admin 网页登录) ----------
class ApiKeyIn(BaseModel):
    name: str
    scopes: Optional[list] = ["read"]

def key_out(k: ApiKey):
    return {"id": k.id, "name": k.name, "prefix": k.key_prefix, "scopes": (k.scopes or "read").split(","),
            "created_by": k.created_by, "created_at": str(k.created_at),
            "last_used_at": str(k.last_used_at) if k.last_used_at else None, "revoked": bool(k.revoked)}

@app.get("/api/agent-keys")
def list_agent_keys(user=Depends(current_user), db=Depends(get_db)):
    require_web_user(user)
    return [key_out(k) for k in db.query(ApiKey).order_by(ApiKey.id.desc()).all()]

@app.post("/api/agent-keys")
def create_agent_key(body: ApiKeyIn, user=Depends(current_user), db=Depends(get_db)):
    require_admin(user)
    name = (body.name or "").strip()
    if not name or len(name) > 64:
        raise HTTPException(400, "名称必填且不超过 64 字")
    scopes = [s for s in (body.scopes or ["read"]) if s in ("read", "write")]
    if not scopes:
        raise HTTPException(400, "至少选择一个权限")
    raw, prefix, kh = gen_api_key()
    k = ApiKey(name=name, key_prefix=prefix, key_hash=kh, scopes=",".join(scopes), created_by=user["username"])
    db.add(k); db.commit(); db.refresh(k)
    out = key_out(k)
    out["api_key"] = raw  # 明文仅此一次返回, 之后不可再查
    return out

@app.post("/api/agent-keys/{kid}/revoke")
def revoke_agent_key(kid: int, user=Depends(current_user), db=Depends(get_db)):
    require_admin(user)
    k = db.get(ApiKey, kid)
    if not k: raise HTTPException(404, "密钥不存在")
    k.revoked = True; db.commit()
    return {"ok": True}

@app.delete("/api/agent-keys/{kid}")
def delete_agent_key(kid: int, user=Depends(current_user), db=Depends(get_db)):
    require_admin(user)
    k = db.get(ApiKey, kid)
    if k: db.delete(k); db.commit()
    return {"ok": True}

@app.get("/api/agent-keys/logs")
def agent_key_logs(user=Depends(current_user), db=Depends(get_db)):
    require_web_user(user)
    return [{"id": l.id, "key_name": l.key_name, "method": l.method, "path": l.path,
             "status": l.status, "at": str(l.created_at)}
            for l in db.query(ApiCallLog).order_by(ApiCallLog.id.desc()).limit(100).all()]

# ---------- Agent 接入资料下载(Skill 说明 / CLI 工具) ----------
ASSET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
ASSET_FILES = {"SKILL.md": "text/markdown", "fundq.py": "text/x-python"}

@app.get("/api/agent-assets/{name}")
def agent_asset(name: str, user=Depends(current_user)):
    if name not in ASSET_FILES:
        raise HTTPException(404, "文件不存在")
    path = os.path.join(ASSET_DIR, name)
    if not os.path.exists(path):
        raise HTTPException(404, "文件未打包进镜像")
    return FileResponse(path, media_type=ASSET_FILES[name], filename=name)

# ---------- Agent 调用审计中间件 ----------
@app.middleware("http")
async def audit_agent_calls(request, call_next):
    response = await call_next(request)
    try:
        raw = request.headers.get("x-api-key") or ""
        auth = request.headers.get("authorization", "")
        if not raw and auth.startswith("Bearer fqk_"):
            raw = auth[7:].strip()
        if raw and request.url.path.startswith("/api/"):
            db = SessionLocal()
            k = db.query(ApiKey).filter_by(key_hash=hash_api_key(raw)).first()
            db.add(ApiCallLog(key_id=k.id if k else None, key_name=k.name if k else "(无效密钥)",
                              method=request.method, path=request.url.path, status=response.status_code))
            db.commit(); db.close()
    except Exception:
        pass
    return response

# ---------- 静态前端(镜像内文件, 避免宿主机文件权限问题) ----------
from fastapi.staticfiles import StaticFiles
_FRONTEND_DIR = os.getenv("FRONTEND_DIR", "/app/frontend")
if os.path.isdir(_FRONTEND_DIR):
    app.mount("/", StaticFiles(directory=_FRONTEND_DIR, html=True), name="static")

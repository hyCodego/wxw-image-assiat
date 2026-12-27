import os
import json
import uuid
import sqlite3
from collections import Counter
from datetime import datetime
from urllib.parse import quote
from typing import Optional, List

import oss2
from openai import OpenAI
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

load_dotenv()

# ==================== 环境变量配置 ====================
OSS_ACCESS_KEY_ID = os.getenv("OSS_ACCESS_KEY_ID", "").strip()
OSS_ACCESS_KEY_SECRET = os.getenv("OSS_ACCESS_KEY_SECRET", "").strip()
OSS_ENDPOINT = os.getenv("OSS_ENDPOINT", "https://oss-cn-guangzhou.aliyuncs.com").strip()
OSS_BUCKET_NAME = os.getenv("OSS_BUCKET_NAME", "").strip()
DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY", "").strip()
DASHSCOPE_MODEL = os.getenv("DASHSCOPE_MODEL", "qwen-vl-flash").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "123456").strip()
DB_PATH = os.getenv("DB_PATH", "/app/data/photos.db").strip()

CATEGORIES_ENUM = ["人像", "风景", "美食", "建筑", "宠物", "日常", "文档截图", "其他"]

# ==================== 初始化客户端 ====================
bucket = None
if OSS_ACCESS_KEY_ID and OSS_ACCESS_KEY_SECRET and OSS_BUCKET_NAME:
    auth = oss2.Auth(OSS_ACCESS_KEY_ID, OSS_ACCESS_KEY_SECRET)
    bucket = oss2.Bucket(auth, OSS_ENDPOINT, OSS_BUCKET_NAME)

ai_client = None
if DASHSCOPE_API_KEY:
    ai_client = OpenAI(
        api_key=DASHSCOPE_API_KEY,
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )

app = FastAPI(title="PhotoHub 智能云相册")


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS photos (
                id TEXT PRIMARY KEY,
                oss_key TEXT NOT NULL,
                filename TEXT NOT NULL,
                file_hash TEXT DEFAULT '',
                file_size INTEGER DEFAULT 0,
                category TEXT NOT NULL,
                tags TEXT NOT NULL,
                description TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_hash ON photos(file_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_category ON photos(category)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_created ON photos(created_at DESC)")
        conn.commit()


init_db()


def require_oss():
    if bucket is None:
        raise HTTPException(status_code=500, detail="阿里云 OSS 未配置，请检查 .env 文件")
    return bucket


def verify_auth(x_admin_password: Optional[str] = Header(None)):
    if not x_admin_password or x_admin_password != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="访问密码错误")


# ==================== 请求模型 ====================
class CheckHashReq(BaseModel):
    file_hash: str


class UploadUrlReq(BaseModel):
    filename: str
    content_type: str = "image/jpeg"


class AnalyzeReq(BaseModel):
    oss_key: str
    filename: str
    file_hash: str = ""
    file_size: int = 0


class UpdatePhotoReq(BaseModel):
    category: Optional[str] = None
    tags: Optional[List[str]] = None
    description: Optional[str] = None


class BatchDeleteReq(BaseModel):
    ids: List[str]


# ==================== AI 识别函数 ====================
def run_ai_analysis(oss_key: str) -> dict:
    b = require_oss()
    if ai_client is None:
        return {
            "category": "其他",
            "tags": ["待配置AI"],
            "description": "未配置 DASHSCOPE_API_KEY，跳过自动分类",
        }

    # 生成 512px 压缩图临时签名链接喂给 AI，极省 Token 且识别快
    ai_img_url = b.sign_url(
        "GET",
        oss_key,
        300,
        params={"x-oss-process": "image/resize,w_512/format,jpg"},
        slash_safe=True,
    )

    prompt = (
        "请分析这张图片，严格只返回一个合法的 JSON 对象，不要输出 Markdown 代码块或任何多余文字。"
        f'格式：{{"category": "从{CATEGORIES_ENUM}中严格选最贴切的一项", '
        '"tags": ["给出8到12个精准中文关键词，覆盖主体物体、场景地点特征、主色调、时间氛围或情绪"], '
        '"description": "35字以内自然流畅的一句话中文画面描述"}}'
    )

    try:
        resp = ai_client.chat.completions.create(
            model=DASHSCOPE_MODEL,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": ai_img_url}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            temperature=0.2,
        )
        raw_text = (resp.choices[0].message.content or "").strip()
        if raw_text.startswith("```"):
            parts = raw_text.split("\n", 1)
            raw_text = parts[1] if len(parts) > 1 else raw_text
            raw_text = raw_text.rsplit("```", 1)[0].strip()
        result = json.loads(raw_text)

        cat = result.get("category", "其他")
        if cat not in CATEGORIES_ENUM:
            cat = "其他"
        tags = result.get("tags", [])
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.replace("，", ",").split(",") if t.strip()]
        elif not isinstance(tags, list):
            tags = []
        tags = [str(t).strip().lstrip("#") for t in tags if str(t).strip()][:15]
        desc = str(result.get("description", "")).strip() or "已上传图片"
        return {"category": cat, "tags": tags, "description": desc}
    except Exception as e:
        return {
            "category": "其他",
            "tags": ["待重新识别"],
            "description": f"AI识别异常: {str(e)[:50]}",
        }


def build_photo_item(r: sqlite3.Row) -> dict:
    b = require_oss()
    # 1. 瀑布流缩略图（WebP 480px，直连阿里云 OSS，极省流量）
    thumb_url = b.sign_url(
        "GET",
        r["oss_key"],
        3600,
        params={"x-oss-process": "image/resize,w_480/quality,q_82/format,webp"},
        slash_safe=True,
    )
    # 2. 灯箱高清预览图（WebP 1920px，直连阿里云 OSS，秒开清晰）
    preview_url = b.sign_url(
        "GET",
        r["oss_key"],
        3600,
        params={"x-oss-process": "image/resize,w_1920,limit_1/quality,q_90/format,webp"},
        slash_safe=True,
    )
    # 3. 原图下载链接（直连阿里云 OSS，不经韩国服务器带宽）
    safe_name = quote(r["filename"])
    download_url = b.sign_url(
        "GET",
        r["oss_key"],
        3600,
        params={"response-content-disposition": f"attachment; filename*=UTF-8''{safe_name}"},
        slash_safe=True,
    )
    return {
        "id": r["id"],
        "oss_key": r["oss_key"],
        "filename": r["filename"],
        "file_size": r["file_size"],
        "category": r["category"],
        "tags": [t for t in r["tags"].split(",") if t],
        "description": r["description"],
        "created_at": r["created_at"],
        "thumb_url": thumb_url,
        "preview_url": preview_url,
        "download_url": download_url,
    }


# ==================== API 路由 ====================
@app.get("/api/health")
def health():
    return {"status": "ok", "oss_configured": bucket is not None, "ai_configured": ai_client is not None}


@app.post("/api/auth/verify", dependencies=[Depends(verify_auth)])
def verify_password():
    return {"ok": True}


@app.post("/api/check-hash", dependencies=[Depends(verify_auth)])
def check_hash(req: CheckHashReq):
    if not req.file_hash:
        return {"exists": False}
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, filename FROM photos WHERE file_hash = ? LIMIT 1",
            (req.file_hash,),
        ).fetchone()
    if row:
        return {"exists": True, "id": row["id"], "filename": row["filename"]}
    return {"exists": False}


@app.post("/api/upload-url", dependencies=[Depends(verify_auth)])
def get_upload_url(req: UploadUrlReq):
    b = require_oss()
    ext = os.path.splitext(req.filename)[1].lower() or ".jpg"
    if len(ext) > 10:
        ext = ".jpg"
    date_prefix = datetime.now().strftime("%Y/%m")
    oss_key = f"photos/{date_prefix}/{uuid.uuid4().hex}{ext}"

    put_url = b.sign_url(
        "PUT",
        oss_key,
        600,
        headers={"Content-Type": req.content_type},
        slash_safe=True,
    )
    return {"oss_key": oss_key, "put_url": put_url}


@app.post("/api/analyze", dependencies=[Depends(verify_auth)])
def analyze_photo(req: AnalyzeReq):
    result = run_ai_analysis(req.oss_key)

    photo_id = uuid.uuid4().hex[:12]
    tags_str = ",".join(result["tags"])
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO photos (id, oss_key, filename, file_hash, file_size, category, tags, description, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                photo_id,
                req.oss_key,
                req.filename,
                req.file_hash,
                req.file_size,
                result["category"],
                tags_str,
                result["description"],
                created_at,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()

    return build_photo_item(row)


@app.get("/api/photos", dependencies=[Depends(verify_auth)])
def list_photos(q: str = "", category: str = "", sort: str = "newest"):
    sql = "SELECT * FROM photos WHERE 1=1"
    params = []

    if category and category != "全部":
        sql += " AND category = ?"
        params.append(category)

    if q.strip():
        for kw in q.strip().split():
            like_kw = f"%{kw}%"
            sql += " AND (tags LIKE ? OR description LIKE ? OR category LIKE ? OR filename LIKE ?)"
            params.extend([like_kw, like_kw, like_kw, like_kw])

    order_clause = "ORDER BY created_at ASC" if sort == "oldest" else "ORDER BY created_at DESC"
    sql += f" {order_clause}"

    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
        cat_rows = conn.execute(
            "SELECT category, COUNT(*) as cnt FROM photos GROUP BY category ORDER BY cnt DESC"
        ).fetchall()
        all_tag_rows = conn.execute("SELECT tags FROM photos").fetchall()
        total_all = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]

    tag_counter = Counter()
    for tr in all_tag_rows:
        for t in tr["tags"].split(","):
            t = t.strip()
            if t and t not in ("未分类", "待重新识别", "待配置AI"):
                tag_counter[t] += 1

    hot_tags = [{"tag": t, "count": c} for t, c in tag_counter.most_common(18)]
    categories = {r["category"]: r["cnt"] for r in cat_rows}
    items = [build_photo_item(r) for r in rows]

    return {
        "total_all": total_all,
        "matched": len(items),
        "categories": categories,
        "categories_enum": CATEGORIES_ENUM,
        "hot_tags": hot_tags,
        "items": items,
    }


@app.patch("/api/photos/{photo_id}", dependencies=[Depends(verify_auth)])
def update_photo(photo_id: str, req: UpdatePhotoReq):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="照片不存在")

        new_cat = req.category if req.category is not None else row["category"]
        new_tags = (
            ",".join([t.strip().lstrip("#") for t in req.tags if t.strip()])
            if req.tags is not None
            else row["tags"]
        )
        new_desc = req.description.strip() if req.description is not None else row["description"]

        conn.execute(
            "UPDATE photos SET category = ?, tags = ?, description = ? WHERE id = ?",
            (new_cat, new_tags, new_desc, photo_id),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()

    return build_photo_item(updated)


@app.post("/api/photos/{photo_id}/reanalyze", dependencies=[Depends(verify_auth)])
def reanalyze_photo(photo_id: str):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="照片不存在")
        oss_key = row["oss_key"]

    result = run_ai_analysis(oss_key)
    with get_conn() as conn:
        conn.execute(
            "UPDATE photos SET category = ?, tags = ?, description = ? WHERE id = ?",
            (result["category"], ",".join(result["tags"]), result["description"], photo_id),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()

    return build_photo_item(updated)


@app.delete("/api/photos/{photo_id}", dependencies=[Depends(verify_auth)])
def delete_photo(photo_id: str):
    b = require_oss()
    with get_conn() as conn:
        row = conn.execute("SELECT oss_key FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="照片不存在")
        oss_key = row["oss_key"]
        conn.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
        conn.commit()

    try:
        b.delete_object(oss_key)
    except Exception:
        pass
    return {"status": "deleted", "id": photo_id}


@app.post("/api/photos/batch-delete", dependencies=[Depends(verify_auth)])
def batch_delete_photos(req: BatchDeleteReq):
    if not req.ids:
        return {"deleted": 0}
    b = require_oss()
    placeholders = ",".join(["?"] * len(req.ids))
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, oss_key FROM photos WHERE id IN ({placeholders})", req.ids
        ).fetchall()
        oss_keys = [r["oss_key"] for r in rows]
        conn.execute(f"DELETE FROM photos WHERE id IN ({placeholders})", req.ids)
        conn.commit()

    if oss_keys:
        try:
            b.batch_delete_objects(oss_keys)
        except Exception:
            for k in oss_keys:
                try:
                    b.delete_object(k)
                except Exception:
                    pass
    return {"deleted": len(oss_keys)}


# ==================== 前端静态托管 ====================
app.mount("/static", StaticFiles(directory="app/static"), name="static")


@app.get("/")
def index():
    return FileResponse("app/static/index.html")

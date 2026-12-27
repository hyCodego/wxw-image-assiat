"""
存量照片本地批量导入脚本（支持断点续传与 SHA-256 自动去重）
用法示例：
  pip install requests
  python scripts/batch_import.py --dir "D:/我的照片" --server "http://你的韩国服务器IP:8000" --password "你的密码" --workers 3
"""
import os
import sys
import hashlib
import mimetypes
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

ALLOWED_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def upload_one(path: str, server: str, password: str) -> str:
    filename = os.path.basename(path)
    headers = {"X-Admin-Password": password}
    file_size = os.path.getsize(path)
    file_hash = sha256_file(path)

    # 1. 去重校验
    chk = requests.post(
        f"{server}/api/check-hash",
        json={"file_hash": file_hash},
        headers=headers,
        timeout=15,
    )
    chk.raise_for_status()
    if chk.json().get("exists"):
        return f"[跳过-已存在] {filename}"

    # 2. 获取 OSS 直传签名
    content_type = mimetypes.guess_type(path)[0] or "image/jpeg"
    sign_res = requests.post(
        f"{server}/api/upload-url",
        json={"filename": filename, "content_type": content_type},
        headers=headers,
        timeout=15,
    )
    sign_res.raise_for_status()
    sign_data = sign_res.json()

    # 3. 本地直传阿里云 OSS
    with open(path, "rb") as f:
        oss_res = requests.put(
            sign_data["put_url"],
            data=f,
            headers={"Content-Type": content_type},
            timeout=120,
        )
    oss_res.raise_for_status()

    # 4. 触发 AI 自动分类打标
    ai_res = requests.post(
        f"{server}/api/analyze",
        json={
            "oss_key": sign_data["oss_key"],
            "filename": filename,
            "file_hash": file_hash,
            "file_size": file_size,
        },
        headers=headers,
        timeout=60,
    )
    ai_res.raise_for_status()
    item = ai_res.json()
    return f"[完成 · {item.get('category')}] {filename} -> {', '.join(item.get('tags', [])[:5])}"


def main():
    parser = argparse.ArgumentParser(description="PhotoHub 存量照片批量导入工具")
    parser.add_argument("--dir", required=True, help="本地照片文件夹路径")
    parser.add_argument("--server", required=True, help="PhotoHub 服务地址，如 http://1.2.3.4:8000")
    parser.add_argument("--password", required=True, help="ADMIN_PASSWORD 访问密码")
    parser.add_argument("--workers", type=int, default=3, help="并发数（建议 2~4）")
    args = parser.parse_args()

    server = args.server.rstrip("/")
    all_files = []
    for root, _, filenames in os.walk(args.dir):
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in ALLOWED_EXTS:
                all_files.append(os.path.join(root, fn))

    if not all_files:
        print("未找到支持的图片文件。")
        sys.exit(0)

    print(f"共扫描到 {len(all_files)} 张图片，开始导入（并发数：{args.workers}）...")
    done = 0
    failed = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(upload_one, p, server, args.password): p for p in all_files}
        for fut in as_completed(futures):
            done += 1
            path = futures[fut]
            try:
                msg = fut.result()
                print(f"({done}/{len(all_files)}) {msg}")
            except Exception as e:
                failed += 1
                print(f"({done}/{len(all_files)}) [失败] {os.path.basename(path)} -> {e}")

    print(f"导入结束！总计 {len(all_files)} 张，失败 {failed} 张。")


if __name__ == "__main__":
    main()

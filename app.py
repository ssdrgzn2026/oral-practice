# -*- coding: utf-8 -*-
"""
MiscHub｜杂具小栈 —— 一站式零散工具工作台
模块：
- /         工具导航首页
- /oral     口语AI伴侣（独立 Flask 容器，由 nginx 反代；本地开发时跳转 8504 端口）
- /convert/ 格式转换系统（独立 Streamlit 服务，由 nginx 反代；本地开发时跳转 8501 端口）
- /dcf/     DCF 估值工具（独立 Streamlit 服务，由 nginx 反代；本地开发时跳转 8502 端口）
- /video/   AI 视频制作（独立 Streamlit 服务，由 nginx 反代；本地开发时跳转 8503 端口）
"""

import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, jsonify, redirect, render_template, request, send_from_directory, session
from flask_cors import CORS

import stats_logger

BASE_DIR = Path(__file__).parent

app = Flask(__name__, static_folder="static", template_folder="templates")
CORS(app)

# ========== 登录（手机号白名单 + 图形验证码） ==========
# .env 配置：ALLOWED_PHONES=138xxxx,139xxxx；SECRET_KEY=随机长串（不配置则自动生成并落地保存）
ALLOWED_PHONES = {p.strip() for p in os.environ.get("ALLOWED_PHONES", "").split(",") if p.strip()}
_SECRET_FILE = BASE_DIR / "stats" / ".secret_key"


def _load_secret() -> str:
    env_key = os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return env_key
    try:
        return _SECRET_FILE.read_text().strip()
    except OSError:
        _SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        _SECRET_FILE.write_text(uuid.uuid4().hex + uuid.uuid4().hex)
        return _SECRET_FILE.read_text().strip()


app.secret_key = _load_secret()


@app.route("/captcha.png")
def captcha_png():
    """图形验证码：4 位字符 + 干扰线，答案存 session"""
    import io
    import random
    from PIL import Image, ImageDraw, ImageFont

    code = "".join(random.choices("ABCDEFGHJKLMNPQRSTUVWXYZ23456789", k=4))
    session["captcha"] = code
    w, h = 140, 44
    img = Image.new("RGB", (w, h), (245, 246, 250))
    d = ImageDraw.Draw(img)
    for _ in range(6):  # 干扰线
        d.line([(random.randint(0, w), random.randint(0, h)),
                (random.randint(0, w), random.randint(0, h))],
               fill=(random.randint(150, 220),) * 3, width=1)
    try:
        font = ImageFont.truetype(str(BASE_DIR / "static" / "fonts" / "DejaVuSans-Bold.ttf"), 28)
    except OSError:
        font = ImageFont.load_default()
    for i, ch in enumerate(code):
        d.text((12 + i * 32 + random.randint(-3, 3), 6 + random.randint(-3, 5)), ch,
               font=font, fill=(random.randint(20, 90), random.randint(20, 90), random.randint(90, 160)))
    for _ in range(40):  # 噪点
        d.point([(random.randint(0, w), random.randint(0, h))], fill=(120, 120, 120))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    from flask import send_file
    return send_file(buf, mimetype="image/png")


@app.route("/login", methods=["GET", "POST"])
def login():
    """手机号 + 图形验证码登录（白名单制）"""
    error = ""
    if request.method == "POST":
        phone = request.form.get("phone", "").strip()
        code = request.form.get("code", "").strip().upper()
        if not ALLOWED_PHONES:
            error = "系统未配置登录白名单（ALLOWED_PHONES）"
        elif code != (session.get("captcha") or "").upper():
            error = "验证码错误，请刷新后重试"
        elif phone not in ALLOWED_PHONES:
            error = "该手机号未获授权，请联系管理员"
        else:
            session["user"] = phone
            session.pop("captcha", None)
            nxt = request.args.get("next") or "/video/"
            if not nxt.startswith("/"):
                nxt = "/video/"
            return redirect(nxt)
    return render_template("login.html", error=error,
                           next=request.args.get("next", "/video/"))


@app.route("/logout")
def logout():
    session.pop("user", None)
    return redirect("/")


@app.route("/api/auth/check")
def auth_check():
    """nginx auth_request 用：已登录返回 200 + X-User-Phone，否则 401"""
    u = session.get("user")
    if u:
        return ("", 200, {"X-User-Phone": u})
    return ("", 401)


# 口语AI伴侣已拆分为独立容器（口语AI伴侣/app.py，127.0.0.1:8504），见下方 /oral 路由


@app.before_request
def track_pageview():
    if stats_logger.should_track(request.path, request.method):
        stats_logger.log_pageview()


@app.route("/api/pv")
def pv_pixel():
    """Streamlit 模块（格式转换/DCF）的访问统计像素：页面加载时以 <img> 形式上报"""
    p = request.args.get("p", "")
    allowed = {"convert": "/convert/", "dcf": "/dcf/", "video": "/video", "oral": "/oral"}
    if p in allowed:
        ua = request.headers.get("User-Agent", "")
        if ua and not stats_logger._BOT_UA.search(ua):
            stats_logger.log_pageview(path=allowed[p])
    return ("", 204, {"Cache-Control": "no-store"})


@app.route("/api/visit-beat", methods=["POST"])
def visit_beat():
    stats_logger.log_beat(request.get_json(silent=True) or {})
    return jsonify({"ok": True})


@app.route("/manifest.json")
def manifest():
    return send_from_directory("static", "manifest.json")


@app.route("/sw.js")
def service_worker():
    # Service Worker 必须在根路径下提供，才能接管全站作用域
    return send_from_directory("static", "sw.js", mimetype="text/javascript")


@app.route("/files/<token>/<path:filename>")
def download_file(token, filename):
    """格式转换结果的暂存文件下载（强制附件下载，文件名保留中文）"""
    from flask import send_file

    download_dir = Path(os.environ.get("MISC_DOWNLOAD_DIR", str(BASE_DIR / "downloads")))
    # token 只允许十六进制，防目录穿越
    if not token.isalnum():
        return "invalid", 400
    matches = list(download_dir.glob(f"{token}.*"))
    if not matches:
        return "文件已过期或不存在，请重新转换", 404
    # ?raw=1 直接给文件；否则给中转下载页（iOS PWA 里直接下载会把页面顶掉）
    if request.args.get("raw") == "1":
        return send_file(matches[0], as_attachment=True, download_name=filename)
    from urllib.parse import quote
    return render_template("download.html", filename=filename,
                           raw_url=f"/files/{token}/{quote(filename)}?raw=1")


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/convert")
@app.route("/convert/")
def convert():
    # 生产环境由 nginx 将 /convert/ 反代到 Streamlit（8501），不会走到这里
    return redirect("http://127.0.0.1:8501/")


@app.route("/dcf")
@app.route("/dcf/")
def dcf():
    # 生产环境由 nginx 将 /dcf/ 反代到 Streamlit（8502），不会走到这里
    return redirect("http://127.0.0.1:8502/")


@app.route("/oral")
@app.route("/oral/")
def oral():
    # 生产环境由 nginx 将 /oral 反代到独立容器（8504），不会走到这里
    return redirect("http://127.0.0.1:8504/oral")


@app.route("/video")
@app.route("/video/")
def video():
    # 生产环境由 nginx 将 /video/ 反代到 Streamlit（8503），不会走到这里
    return redirect("http://127.0.0.1:8503/")


# ========== 票务提醒 ==========
REMINDER_DIR = Path(os.environ.get("MISC_REMINDER_DIR", str(BASE_DIR / "reminder-data")))
REMINDER_DIR.mkdir(exist_ok=True)
SUBS_FILE = REMINDER_DIR / "subscriptions.json"
_subs_lock = threading.Lock()


def _load_subs():
    with _subs_lock:
        if not SUBS_FILE.exists():
            return []
        try:
            return json.loads(SUBS_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []


def _save_subs(subs):
    with _subs_lock:
        SUBS_FILE.write_text(json.dumps(subs, ensure_ascii=False, indent=1), encoding="utf-8")


@app.route("/demo")
def demo():
    return render_template("demo.html")


@app.route("/demo/graph")
def demo_graph():
    return render_template("graph.html")


@app.route("/demo/cnn")
def demo_cnn():
    return render_template("cnn.html")


@app.route("/demo/fitness")
def demo_fitness():
    return render_template("fitness.html")


@app.route("/demo/graph/code")
def demo_graph_code():
    return render_template("graphcode.html")


@app.route("/demo/bilstm")
def demo_bilstm():
    return render_template("bilstm.html")


@app.route("/photo")
def photo():
    return render_template("photo.html")


@app.route("/api/fitness-tts", methods=["POST"])
def fitness_tts():
    """健身跟练语音播报：转发到口语容器(8504)的 TTS 接口，返回 mp3（iOS PWA 无浏览器语音时用）"""
    text = ((request.get_json(silent=True) or {}).get("text") or "").strip()[:200]
    if not text:
        return jsonify({"error": "text is required"}), 400
    import requests as _r
    try:
        resp = _r.post("http://mischub-oral:8504/api/tts", json={"text": text}, timeout=60)
        if resp.status_code != 200:
            return jsonify({"error": "tts upstream error"}), 502
        return Response(resp.content, mimetype="audio/mpeg")
    except _r.RequestException:
        return jsonify({"error": "tts unavailable"}), 502


@app.route("/api/photo-review", methods=["POST"])
def photo_review():
    """照片审核器：转发到 OpenAI 兼容的视觉模型，返回审美点评 + 结构化调校参数"""
    body = request.get_json(silent=True) or {}
    img = body.get("image", "")
    if not isinstance(img, str) or not img.startswith("data:image/"):
        return jsonify({"error": "缺少图片数据"}), 400
    if len(img) > 8_000_000:
        return jsonify({"error": "图片过大，请压缩后重试"}), 400
    api_key = os.environ.get("OPENAI_API_KEY", "")
    base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    if not api_key:
        return jsonify({"error": "未配置 OPENAI_API_KEY，AI 点评不可用"}), 500
    model = os.environ.get("OPENAI_VL_MODEL", "Qwen/Qwen3-VL-32B-Instruct")
    prompt = (
        "你是资深摄影评委兼修图师。观察这张照片，只输出严格 JSON（不要任何其他文字、不要代码块标记）：\n"
        '{"comment":"200字以内的中文审美点评，覆盖构图、光线、色彩、氛围，并给出最主要的改进建议",'
        '"params":{"ev":曝光补偿(-1.5~1.5的数字),"contrast":对比度(-30~30),"sat":饱和度(-30~30),'
        '"wb":色温(-20~20，正数=需要偏暖/照片偏蓝，负数=需要偏冷/照片偏黄),"sharp":锐化(0~30)},'
        '"crop":"一句话构图或裁剪建议"}'
    )
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": img}},
        ]}],
        "max_tokens": 800,
        "temperature": 0.3,
    }
    import re as _re
    import requests as _r
    try:
        resp = _r.post(f"{base_url}/chat/completions",
                       headers={"Authorization": f"Bearer {api_key}"},
                       json=payload, timeout=120)
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        m = _re.search(r"\{.*\}", content, _re.S)
        if not m:
            return jsonify({"error": "AI 返回格式异常", "raw": content[:300]}), 502
        data = json.loads(m.group(0))
        p = data.get("params") or {}
        def clamp(v, lo, hi, default=0.0):
            try:
                return max(lo, min(hi, float(v)))
            except (TypeError, ValueError):
                return default
        return jsonify({
            "comment": str(data.get("comment", ""))[:600],
            "crop": str(data.get("crop", ""))[:200],
            "params": {
                "ev": clamp(p.get("ev"), -1.5, 1.5),
                "contrast": clamp(p.get("contrast"), -30, 30),
                "sat": clamp(p.get("sat"), -30, 30),
                "wb": clamp(p.get("wb"), -20, 20),
                "sharp": clamp(p.get("sharp"), 0, 30),
            },
        })
    except _r.RequestException as e:
        return jsonify({"error": f"AI 接口请求失败：{str(e)[:120]}"}), 502


@app.route("/api/photo-regenerate", methods=["POST"])
def photo_regenerate():
    """AI 重绘：视觉模型先看照片写编辑指令，再用图像编辑模型在保留内容的前提下重新构图/布光/调色"""
    body = request.get_json(silent=True) or {}
    img = body.get("image", "")
    if not isinstance(img, str) or not img.startswith("data:image/"):
        return jsonify({"error": "缺少图片数据"}), 400
    if len(img) > 8_000_000:
        return jsonify({"error": "图片过大"}), 400
    api_key = os.environ.get("OPENAI_API_KEY", "")
    base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    if not api_key:
        return jsonify({"error": "未配置 OPENAI_API_KEY"}), 500
    import requests as _r
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        # 第一步：视觉模型写编辑指令
        vl_model = os.environ.get("OPENAI_VL_MODEL", "Qwen/Qwen3-VL-32B-Instruct")
        vl_prompt = (
            "你是资深摄影师。观察这张照片，写一段给图像编辑模型的中文修图指令（100 字以内，只输出指令本身），"
            "要求保守克制：严格保持画面主体、人物、物体和取景范围不变，保持原图的宽高比与明暗基调；"
            "曝光只允许微调（不要大幅提亮或压暗），构图只做小幅优化（如轻微三分法调整），"
            "重点放在色彩质感、白平衡和氛围的改善上。"
        )
        vl_resp = _r.post(f"{base_url}/chat/completions", headers=headers, json={
            "model": vl_model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": vl_prompt},
                {"type": "image_url", "image_url": {"url": img}},
            ]}],
            "max_tokens": 300, "temperature": 0.5,
        }, timeout=120)
        vl_resp.raise_for_status()
        edit_prompt = vl_resp.json()["choices"][0]["message"]["content"].strip()
        edit_prompt += (" 重要约束：保持照片真实感，不要变成绘画风格；保持原图的宽高比、取景范围和明暗基调，"
                        "不要大幅裁剪，不要过度提亮，不要过曝。")

        # 第二步：图像编辑模型重绘（按原图宽高比，32 对齐）
        edit_model = os.environ.get("OPENAI_IMGEDIT_MODEL", "Qwen/Qwen-Image-Edit-2509")
        payload = {"model": edit_model, "image": img, "prompt": edit_prompt}
        try:
            bw, bh = int(body.get("w", 0)), int(body.get("h", 0))
            if bw > 0 and bh > 0:
                qw = max(256, min(1328, round(bw / 32) * 32))
                qh = max(256, min(1328, round(bh / 32) * 32))
                payload["size"] = f"{qw}x{qh}"
        except (TypeError, ValueError):
            pass
        gen = _r.post(f"{base_url}/images/generations", headers=headers,
                      json=payload, timeout=240)
        if gen.status_code != 200:  # 某些部署需要显式尺寸
            payload["size"] = "1024x1024"
            gen = _r.post(f"{base_url}/images/generations", headers=headers,
                          json=payload, timeout=240)
        gen.raise_for_status()
        url = gen.json().get("data", [{}])[0].get("url") or gen.json().get("images", [{}])[0].get("url")
        if not url:
            return jsonify({"error": "生成接口未返回图片"}), 502

        # 第三步：下载结果转 base64（临时 URL 会过期，且避免前端跨域问题）
        dl = _r.get(url, timeout=60)
        dl.raise_for_status()
        import base64 as _b64
        mime = dl.headers.get("Content-Type", "")
        if not mime.startswith("image/"):
            head = dl.content[:4]
            if head[:3] == b"\xff\xd8\xff":
                mime = "image/jpeg"
            elif head == b"\x89PNG":
                mime = "image/png"
            else:
                mime = "image/jpeg"
        data_url = f"data:{mime};base64," + _b64.b64encode(dl.content).decode()
        return jsonify({"prompt": edit_prompt, "image": data_url})
    except _r.RequestException as e:
        return jsonify({"error": f"AI 重绘失败：{str(e)[:150]}"}), 502


_REMBG_SESSION = None


def _rembg_session():
    global _REMBG_SESSION
    if _REMBG_SESSION is None:
        from rembg import new_session
        _REMBG_SESSION = new_session("u2net")
    return _REMBG_SESSION


@app.route("/api/matting", methods=["POST"])
def matting():
    """智能抠图：rembg u2net 去背景，返回透明 PNG（模型已随镜像预下载，推理在本机 CPU 完成）"""
    import base64 as _b64
    import io as _io
    body = request.get_json(silent=True) or {}
    img = body.get("image", "")
    if not isinstance(img, str) or not img.startswith("data:image/"):
        return jsonify({"error": "缺少图片数据"}), 400
    if len(img) > 8_000_000:
        return jsonify({"error": "图片过大"}), 400
    try:
        from PIL import Image
        from rembg import remove
        raw = _b64.b64decode(img.split(",", 1)[1])
        im = Image.open(_io.BytesIO(raw)).convert("RGBA")
        im.thumbnail((1200, 1200))  # 保护 2G 小机内存
        out = remove(im, session=_rembg_session())
        buf = _io.BytesIO()
        out.save(buf, "PNG")
        return jsonify({"image": "data:image/png;base64," + _b64.b64encode(buf.getvalue()).decode(),
                        "w": out.width, "h": out.height})
    except Exception as e:
        return jsonify({"error": f"抠图失败：{str(e)[:120]}"}), 502


@app.route("/idphoto")
def idphoto():
    return render_template("idphoto.html")


@app.route("/tickets")
def tickets():
    return render_template("tickets.html")


@app.route("/portal")
def portal():
    return render_template("portal.html")


@app.route("/api/links")
def api_links():
    uid = request.args.get("uid", "")[:64]
    if uid:
        custom = _load_portal_custom().get(uid)
        if custom:
            return jsonify(custom)
    try:
        return jsonify(json.loads((BASE_DIR / "data" / "links.json").read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return jsonify({"categories": []})


PORTAL_FILE = REMINDER_DIR / "portal_custom.json"


def _load_portal_custom():
    try:
        return json.loads(PORTAL_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


@app.route("/api/portal/save", methods=["POST"])
def portal_save():
    """保存用户的自定义导航（整体覆盖该用户的配置）"""
    body = request.get_json(silent=True) or {}
    uid = str(body.get("uid", ""))[:64]
    cats = body.get("categories")
    if not uid or not isinstance(cats, list):
        return jsonify({"error": "参数不完整"}), 400
    # 基本校验
    clean = []
    for c in cats[:20]:
        sites = []
        for s in (c.get("sites") or [])[:100]:
            name = str(s.get("name", "")).strip()[:64]
            url = str(s.get("url", "")).strip()[:256]
            if not name or not url.startswith(("http://", "https://")):
                continue
            sites.append({
                "name": name, "url": url,
                "desc": str(s.get("desc", ""))[:128],
                "icon": str(s.get("icon", "🔗"))[:8],
            })
        name = str(c.get("name", "")).strip()[:32]
        if name:
            clean.append({"name": name, "icon": str(c.get("icon", "📂"))[:8], "sites": sites})
    data = _load_portal_custom()
    data[uid] = {"categories": clean}
    PORTAL_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return jsonify({"ok": True})


@app.route("/api/portal/reset", methods=["POST"])
def portal_reset():
    """恢复默认导航"""
    body = request.get_json(silent=True) or {}
    uid = str(body.get("uid", ""))[:64]
    data = _load_portal_custom()
    data.pop(uid, None)
    PORTAL_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return jsonify({"ok": True})


@app.route("/api/hospital-rules")
def hospital_rules():
    q = request.args.get("q", "").strip()
    try:
        data = json.loads((BASE_DIR / "data" / "hospital_rules.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return jsonify([])
    hospitals = data.get("hospitals", [])
    if q:
        hospitals = [h for h in hospitals
                     if q in h["name"] or any(q in k for k in h.get("keywords", []))]
    return jsonify(hospitals[:10])


@app.route("/api/tickets/subscribe", methods=["POST"])
def tickets_subscribe():
    body = request.get_json(silent=True) or {}
    uid = str(body.get("uid", ""))[:64]
    kind = body.get("kind")
    sendkey = str(body.get("sendkey", "")).strip()[:64]
    if not uid or not sendkey:
        return jsonify({"error": "缺少用户标识或 SendKey"}), 400

    sub = {"id": uuid.uuid4().hex[:12], "uid": uid, "kind": kind, "sendkey": sendkey}
    if kind == "hospital":
        hospital = str(body.get("hospital", "")).strip()[:64]
        release_time = str(body.get("release_time", "")).strip()[:5]
        if not hospital or not release_time:
            return jsonify({"error": "缺少医院名称或放号时间"}), 400
        sub.update({
            "hospital": hospital,
            "doctor": str(body.get("doctor", "")).strip()[:32],
            "release_time": release_time,
            "last_fired": "",
        })
    elif kind == "event":
        title = str(body.get("title", "")).strip()[:128]
        event_time = str(body.get("event_time", "")).strip()[:16]
        if not title or not event_time:
            return jsonify({"error": "缺少活动名称或开票时间"}), 400
        sub.update({
            "title": title,
            "event_time": event_time,
            "link": str(body.get("link", "")).strip()[:256],
            "fired": False,
        })
    else:
        return jsonify({"error": "未知类型"}), 400

    subs = _load_subs()
    subs.append(sub)
    _save_subs(subs)
    return jsonify({"ok": True, "id": sub["id"]})


@app.route("/api/tickets/list")
def tickets_list():
    uid = request.args.get("uid", "")
    subs = [s for s in _load_subs() if s.get("uid") == uid]
    # 不回传 sendkey
    for s in subs:
        s.pop("sendkey", None)
    return jsonify(subs)


@app.route("/api/tickets/delete", methods=["POST"])
def tickets_delete():
    body = request.get_json(silent=True) or {}
    uid, sub_id = body.get("uid", ""), body.get("id", "")
    subs = _load_subs()
    _save_subs([s for s in subs if not (s.get("uid") == uid and s.get("id") == sub_id)])
    return jsonify({"ok": True})


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "127.0.0.1")
    port = int(os.environ.get("FLASK_PORT", "5000"))
    app.run(host=host, port=port, debug=False)

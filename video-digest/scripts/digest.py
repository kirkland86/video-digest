#!/usr/bin/env python3
"""video-digest：视频链接 -> 元数据 + 带时间戳的转写（+ 可选关键帧）。不调用任何 LLM，总结由调用它的 Claude 来做。

  digest.py fetch <链接或整段分享文字> [--asr auto|off|force] [--model small] [--frames N] [--format md|json]
  digest.py verify <video_id|缓存json路径> "原话1" "原话2" ...     # 检查原话是否真的出现在转写里

支持 YouTube / X(Twitter) 的公开视频链接、本地视频/音频文件，以及小红书笔记链接（只做公开读取：标题/正文/标签/互动数 + 图文笔记的图片下载，不带账号）。
B站只取字幕（经 opencli 驱动用户已登录的 Chrome，不下载音视频），讲稿写到 ~/Desktop/视频讲稿/。转写优先级：人工字幕 > 自动字幕 > 本地语音识别（faster-whisper）。
结果缓存在 ~/.cache/video-digest/。不使用任何登录态，除非显式传 --cookies-file。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlparse

import requests

CACHE_DIR = os.path.expanduser("~/.cache/video-digest")
CACHE_VERSION = 2
_URL_RE = re.compile(r"https?://[^\s<>\"'）)】]+")
_YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}
_OTHER_OK = ("x.com", "twitter.com")
_BILI = ("bilibili.com", "b23.tv")
_XHS = ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "rednote.com")
_REFUSED = ("douyin.com", "iesdouyin.com", "tiktok.com")
_MOBILE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
_XHS_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", re.S)


def _host_in(host: str, names) -> bool:
    return any(host == n or host.endswith("." + n) for n in names)


class DigestError(RuntimeError):
    pass


def first_url(text: str) -> str:
    m = _URL_RE.search(text or "")
    if not m:
        raise DigestError("没找到链接")
    return m.group(0).rstrip(".,;")


def youtube_id(url: str) -> str | None:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if host not in _YT_HOSTS:
        return None
    if host.endswith("youtu.be"):
        vid = u.path.strip("/").split("/")[0]
    elif u.path == "/watch":
        vid = (parse_qs(u.query).get("v") or [""])[0]
    else:
        m = re.match(r"^/(shorts|embed|live|v)/([\w-]{11})", u.path)
        vid = m.group(2) if m else ""
    return vid if re.fullmatch(r"[\w-]{11}", vid or "") else None


def _cache(vid: str) -> str:
    return os.path.join(CACHE_DIR, f"youtube_{vid}_v{CACHE_VERSION}.json")


def ytdlp(args: list[str], cookies: str | None, timeout: int = 180) -> str:
    proc = subprocess.run(["yt-dlp", *(["--cookies", cookies] if cookies else []), *args], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        err = proc.stderr or ""
        if "not a bot" in err or "Sign in to confirm" in err:
            raise DigestError("YouTube 触发了人机验证，稍后再试（别连续重试）")
        raise DigestError(f"yt-dlp 失败: {err[-400:].strip()}")
    return proc.stdout


def pick_track(info: dict):
    lang = (info.get("language") or "").split("-")[0]
    prefs = [p for p in [lang, "zh-Hans", "zh", "zh-Hant", "en"] if p]
    for source, tracks in (("native_captions", info.get("subtitles") or {}), ("auto_captions", info.get("automatic_captions") or {})):
        for p in prefs:
            for k in ((f"{p}-orig", p) if source == "auto_captions" else (p,)):
                hit = k if k in tracks else next((x for x in tracks if x.startswith(k + "-") and not x.endswith("-en")), None)
                if hit:
                    return source, hit, tracks[hit]
    return None


def captions(info: dict):
    t = pick_track(info)
    if not t:
        return None
    source, lang, fmts = t
    f = next((x for x in fmts if x.get("ext") == "json3"), None)
    if not f:
        return None
    r = requests.get(f["url"], timeout=30)
    if r.status_code != 200 or not r.text.strip():
        raise DigestError(f"字幕下载失败 HTTP {r.status_code}")
    segs = []
    for ev in json.loads(r.text).get("events", []):
        parts = ev.get("segs")
        if parts:
            text = "".join(s.get("utf8", "") for s in parts).replace("\n", " ").strip()
            if text:
                segs.append({"t": round(ev.get("tStartMs", 0) / 1000, 1), "text": text})
    return (segs, source, lang) if segs else None


def ffmpeg_exe() -> str | None:
    if shutil.which("ffmpeg"):
        return shutil.which("ffmpeg")
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def asr(url: str, info: dict, model: str, cookies: str | None, max_minutes: int) -> tuple[list[dict], str]:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise DigestError("没装 faster-whisper（用 ~/.cache/video-digest-venv/bin/python 运行本脚本）")
    dur = info.get("duration") or 0
    if dur > max_minutes * 60:
        raise DigestError(f"视频 {dur // 60} 分钟，超过 ASR 上限 {max_minutes} 分钟（可加 --max-asr-minutes 放宽，CPU 上会很慢）")
    with tempfile.TemporaryDirectory() as tmp:
        ytdlp(["-f", "bestaudio[ext=m4a]/bestaudio", "--no-playlist", "-o", os.path.join(tmp, "a.%(ext)s"), url], cookies, timeout=600)
        path = next(os.path.join(tmp, f) for f in os.listdir(tmp))
        m = WhisperModel(model, device="cpu", compute_type="int8")
        lang = (info.get("language") or "").split("-")[0] or None
        it, meta = m.transcribe(path, language=lang, vad_filter=True)
        segs = [{"t": round(s.start, 1), "text": s.text.strip()} for s in it if s.text.strip()]
    return segs, meta.language


def frames(url: str, info: dict, n: int, cookies: str | None, vid: str) -> list[dict]:
    ff = ffmpeg_exe()
    if not ff:
        raise DigestError("没有 ffmpeg，无法抽关键帧")
    dur = info.get("duration") or 0
    chapters = [c["start_time"] for c in info.get("chapters") or [] if c.get("start_time") is not None]
    times = chapters[:n] if len(chapters) >= min(n, 3) else [dur * (i + 0.5) / n for i in range(n)]
    out_dir = os.path.join(CACHE_DIR, "frames", vid)
    os.makedirs(out_dir, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        if os.path.isfile(url):
            video = url
        else:
            ytdlp(["-f", "bv*[height<=480]/b[height<=480]/w", "--no-playlist", "-o", os.path.join(tmp, "v.%(ext)s"), url], cookies, timeout=900)
            video = next(os.path.join(tmp, f) for f in os.listdir(tmp))
        res = []
        for t in times:
            out = os.path.join(out_dir, f"{int(t):05d}s.jpg")
            subprocess.run([ff, "-y", "-loglevel", "error", "-ss", str(t), "-i", video, "-frames:v", "1", "-vf", "scale=768:-2", out], check=False)
            if os.path.isfile(out):
                res.append({"t": round(t, 1), "path": out})
    return res


def _probe_duration(ff: str, path: str) -> float:
    err = subprocess.run([ff, "-i", path], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):(\d+\.?\d*)", err)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0


def asr_file(path: str, model: str, lang: str | None):
    from faster_whisper import WhisperModel
    try:
        it, meta = WhisperModel(model, device="cpu", compute_type="int8").transcribe(path, language=lang, vad_filter=True)
        return [{"t": round(x.start, 1), "text": x.text.strip()} for x in it if x.text.strip()], meta.language
    except (IndexError, OSError, ValueError) as e:
        raise DigestError(f"无法解码音频（文件可能没有音轨）：{type(e).__name__}")


def xhs_resolve(url: str) -> str:
    """xhslink 短链 -> 带 xsec_token 的笔记链接（只取一次 302 的 Location，不跟随）。"""
    if not _host_in((urlparse(url).hostname or "").lower(), ("xhslink.com", "xhslink.cn")):
        return url
    r = requests.get(url, headers={"User-Agent": _MOBILE_UA}, allow_redirects=False, timeout=20)
    loc = r.headers.get("Location")
    if r.status_code not in (301, 302, 303, 307, 308) or not loc:
        raise DigestError(f"小红书短链解析失败（HTTP {r.status_code}）。没有重试。")
    time.sleep(3)
    return loc


def xhs_note(html: str) -> dict | None:
    """从页面的 window.__INITIAL_STATE__ 取笔记（手机版页面结构：noteData.data.noteData，已实测）。"""
    m = _XHS_STATE_RE.search(html)
    if not m:
        return None
    try:
        state = json.loads(m.group(1).replace("undefined", "null"))
    except ValueError:
        return None
    note = ((state.get("noteData") or {}).get("data") or {}).get("noteData") or {}
    return note if note.get("noteId") else None


def _cnt(v):
    """互动数：页面里 0 显示为空字符串；'1.2万' 这类保持原样。"""
    if isinstance(v, str):
        return int(v) if v.isdigit() else (0 if v == "" else v)
    return v


def xhs_images(note: dict, nid: str, limit: int) -> tuple[list[dict], list[str]]:
    """下载笔记图片到缓存目录。每张间隔 3 秒；任何一张失败就停，不重试。"""
    imgs, errs, res = note.get("imageList") or [], [], []
    if len(imgs) > limit:
        errs.append(f"共 {len(imgs)} 张图，只取前 {limit} 张（--max-images）")
    out_dir = os.path.join(CACHE_DIR, "xhs", nid)
    os.makedirs(out_dir, exist_ok=True)
    for i, img in enumerate(imgs[:limit]):
        u = next((x.get("url") for x in img.get("infoList") or [] if x.get("imageScene") == "H5_DTL"), None) or img.get("url")
        have = sorted(glob.glob(os.path.join(out_dir, f"{i:02d}.*")))
        if have:
            res.append({"i": i, "path": have[0]})
            continue
        try:
            r = requests.get(u, headers={"User-Agent": _MOBILE_UA, "Referer": "https://www.xiaohongshu.com/"}, timeout=30)
        except requests.RequestException as e:
            errs.append(f"第 {i + 1} 张图下载失败，已停止：{type(e).__name__}")
            break
        ctype = r.headers.get("Content-Type", "")
        if r.status_code != 200 or not ctype.startswith("image/"):
            errs.append(f"第 {i + 1} 张图下载失败（HTTP {r.status_code}），已停止，没有重试")
            break
        ext = {"image/webp": ".webp", "image/png": ".png"}.get(ctype.split(";")[0], ".jpg")
        path = os.path.join(out_dir, f"{i:02d}{ext}")
        with open(path, "wb") as f:
            f.write(r.content)
        res.append({"i": i, "path": path})
        time.sleep(3)
    return res, errs


def xhs_video(note: dict, nid: str, max_mb: int) -> tuple[str | None, list[str]]:
    """下载视频笔记的单个视频文件（公开 CDN 直链）。超过 max_mb 不下；失败即停，不重试。"""
    stream = ((note.get("video") or {}).get("media") or {}).get("stream") or {}
    cand = next((s for k in ("h264", "h265") for s in stream.get(k) or [] if s.get("masterUrl")), None)
    if not cand:
        return None, ["视频笔记里没找到视频直链，没有下载"]
    size = cand.get("size") or 0
    if size > max_mb * 1024 * 1024:
        return None, [f"视频 {size / 1048576:.0f}MB，超过上限 {max_mb}MB，没有下载（可加 --max-video-mb；或让用户在 App 里保存到本地）"]
    out_dir = os.path.join(CACHE_DIR, "xhs", nid)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "video.mp4")
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        return path, []
    try:
        with requests.get(cand["masterUrl"], headers={"User-Agent": _MOBILE_UA, "Referer": "https://www.xiaohongshu.com/"}, stream=True, timeout=60) as r:
            if r.status_code != 200:
                return None, [f"视频下载失败（HTTP {r.status_code}），已停止，没有重试"]
            got = 0
            with open(path + ".part", "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    got += len(chunk)
                    if got > max_mb * 1024 * 1024:
                        raise DigestError(f"视频超过上限 {max_mb}MB，已中止下载")
                    f.write(chunk)
        os.replace(path + ".part", path)
    except (requests.RequestException, DigestError) as e:
        if os.path.isfile(path + ".part"):
            os.remove(path + ".part")
        return None, [f"视频下载失败，已停止：{e if isinstance(e, DigestError) else type(e).__name__}"]
    return path, []


def fetch_xhs(url: str, mode: str, model: str, n_frames: int, max_images: int, max_mb: int, max_asr_min: int, use_cache: bool) -> dict:
    """小红书：只做公开读取（不带账号）。读不到就如实失败，不自动升级到登录读取。"""
    final = xhs_resolve(url)
    m = re.search(r"/(?:explore|discovery/item|item)/([0-9a-f]{24})", urlparse(final).path)
    if not m:
        raise DigestError("没解析出小红书笔记 ID（链接不是笔记链接？）")
    nid = m.group(1)
    path = os.path.join(CACHE_DIR, f"xiaohongshu_{nid}_v{CACHE_VERSION}.json")
    if use_cache and os.path.isfile(path) and mode != "force":
        d = json.load(open(path, encoding="utf-8"))
        d["cached"], d["json_path"] = True, path
        return _xhs_frames(d, n_frames)
    r = requests.get(final, headers={"User-Agent": _MOBILE_UA}, timeout=30)
    note = xhs_note(r.text) if r.status_code == 200 else None
    if not note:
        raise DigestError(
            f"公开读取失败（HTTP {r.status_code}），页面里没有笔记数据。没有重试。"
            "如需登录读取，先问用户（用 opencli browser 驱动用户已登录的 Chrome，一次只读这一条），不要自动升级。"
        )
    ii, degraded, images, segs, lang, vpath = note.get("interactInfo") or {}, [], [], [], None, None
    dur = (((note.get("video") or {}).get("capa")) or {}).get("duration")
    if note.get("type") == "video":
        vpath, errs = xhs_video(note, nid, max_mb)
        degraded += errs
        if vpath and mode == "off":
            degraded.append("视频已下载，但 --asr off，没有转写")
        elif vpath and dur and dur > max_asr_min * 60:
            degraded.append(f"视频 {dur // 60} 分钟，超过 ASR 上限 {max_asr_min} 分钟（可加 --max-asr-minutes）")
        elif vpath:
            try:
                segs, lang = asr_file(vpath, model, None)
                if not segs:
                    degraded.append("语音识别没有识别出任何内容（视频可能没有人声，只有背景音乐或字幕画面）；可用 --frames 抽帧看画面")
            except ImportError:
                degraded.append("没装 faster-whisper（用 ~/.cache/video-digest-venv/bin/python 运行本脚本）")
            except DigestError as e:
                degraded.append(str(e))
    elif max_images > 0:
        images, errs = xhs_images(note, nid, max_images)
        degraded += errs
    if images:
        degraded.append("图片里的文字没有做 OCR，需要你用 Read 逐张看图；原话校验（verify）只覆盖正文")
    ts = note.get("time")
    d = {
        "platform": "xiaohongshu", "video_id": nid, "url": f"https://www.xiaohongshu.com/explore/{nid}",
        "title": note.get("title"), "author": (note.get("user") or {}).get("nickName"),
        "posted_at": time.strftime("%Y-%m-%d", time.localtime(ts / 1000)) if ts else None, "duration_seconds": dur,
        "stats": {"views": None, "likes": _cnt(ii.get("likedCount")), "collects": _cnt(ii.get("collectedCount")),
                  "comments": _cnt(ii.get("commentCount")), "shares": _cnt(ii.get("shareCount")), "as_of": time.strftime("%Y-%m-%d")},
        "tags": [t.get("name") for t in note.get("tagList") or []], "description": note.get("desc") or "", "chapters": [],
        "transcript": segs, "transcript_source": "asr" if segs else "none", "transcript_language": lang,
        "note_type": note.get("type"), "images": images, "video_path": vpath, "read_method": "公开读取（未使用账号）",
        "degraded": degraded, "cached": False, "json_path": path,
    }
    if segs or note.get("type") != "video":  # 视频笔记没转写出来就不缓存，下次可以重试
        os.makedirs(CACHE_DIR, exist_ok=True)
        json.dump(d, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    return _xhs_frames(d, n_frames)


def _xhs_frames(d: dict, n_frames: int) -> dict:
    if not n_frames:
        return d
    vp = d.get("video_path")
    if not (vp and os.path.isfile(vp)):
        d["degraded"] = d["degraded"] + ["没有视频文件，无法抽关键帧（--frames 已忽略）"]
        return d
    try:
        d["frames"] = frames(vp, {"duration": d["duration_seconds"], "chapters": []}, n_frames, None, f"xiaohongshu_{d['video_id']}")
    except DigestError as e:
        d["degraded"] = d["degraded"] + [f"关键帧失败：{e}"]
    return d


_BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
_BILI_DOC_DIR = os.path.expanduser("~/Desktop/视频讲稿")
_WBI_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
            37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52]
_BILI_PAGE_JS = (
    "(()=>{const v=(window.__INITIAL_STATE__||{}).videoData;return JSON.stringify({"
    "blocked:/安全风控|验证码|错误号: 412/.test(document.body.innerText.slice(0,500)),"
    "v:v&&{aid:v.aid,title:v.title,owner:v.owner&&v.owner.name,pubdate:v.pubdate,desc:v.desc,stat:v.stat,"
    "pages:v.pages.map(p=>({page:p.page,cid:p.cid,part:p.part,duration:p.duration}))}})})()"
)
_BILI_KEYS_JS = (
    "(async()=>{const j=await (await fetch('https://api.bilibili.com/x/web-interface/nav',{credentials:'include'})).json();"
    "const k=u=>u.split('/').pop().split('.')[0];const w=j.data.wbi_img;"
    "return JSON.stringify({login:j.data.isLogin,img:k(w.img_url),sub:k(w.sub_url)})})()"
)
_BILI_SUB_JS = (
    "(async()=>{try{const r=await fetch('https://api.bilibili.com/x/player/wbi/v2?__Q__',{credentials:'include'});"
    "if(!r.ok)return JSON.stringify({error:'HTTP '+r.status});const j=await r.json();"
    "if(j.code!==0)return JSON.stringify({error:'code '+j.code+' '+j.message});"
    "const s=((j.data.subtitle||{}).subtitles||[]);const pick=s.find(x=>/^zh/.test(x.lan))||s.find(x=>x.lan==='ai-zh')||s[0];"
    "if(!pick||!pick.subtitle_url)return JSON.stringify({none:true,need_login:j.data.need_login_subtitle});"
    "const f=await fetch(new URL(pick.subtitle_url,location.href).href);if(!f.ok)return JSON.stringify({error:'字幕文件 HTTP '+f.status});"
    "return JSON.stringify({lan:pick.lan,body:((await f.json()).body||[]).map(x=>[x.from,x.to,x.content])})}"
    "catch(e){return JSON.stringify({error:String(e)})}})()"
)


def _opencli(*args: str) -> str:
    exe = shutil.which("opencli")
    if not exe:
        raise DigestError("B站读取需要 opencli（并且 Chrome 扩展已连接、用户已在 Chrome 里登录 B站）")
    try:
        p = subprocess.run([exe, "browser", "bili", *args], capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise DigestError("opencli 超时")
    if p.returncode != 0:
        raise DigestError(f"opencli 失败: {(p.stderr or p.stdout)[-300:].strip()}")
    return p.stdout


def _bili_eval(js: str) -> dict:
    out = _opencli("eval", js)
    try:
        return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]
    except ValueError:
        raise DigestError(f"页面返回内容解析失败: {out[:200]!r}")


def _wbi_query(params: dict, img: str, sub_key: str) -> str:
    key = img + sub_key
    salt = "".join(key[i] for i in _WBI_TAB)[:32]
    q = urlencode(sorted({**params, "wts": int(time.time())}.items()))
    return q + "&w_rid=" + hashlib.md5((q + salt).encode()).hexdigest()


def _parse_parts(spec: str, total: int) -> list[int]:
    if spec == "all":
        return list(range(1, total + 1))
    out = []
    for piece in spec.split(","):
        m = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", piece)
        if not m:
            raise DigestError(f"--parts 写法不对：{spec}（例：3 / 1-5 / 1,3,5 / all）")
        out += range(int(m[1]), int(m[2] or m[1]) + 1)
    bad = [n for n in out if not 1 <= n <= total]
    if bad:
        raise DigestError(f"分P {bad[:5]} 不存在，这个视频共 {total} 个分P")
    return sorted(set(out))


def _safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", s or "").strip("_.")[:50] or "untitled"


def _mmss(t: float) -> str:
    return f"{int(t) // 60:02d}:{int(t) % 60:02d}"


def _bili_doc(meta: dict, page: dict, d: dict) -> str:
    """写一个分P的讲稿 Markdown（原始字幕按约 1 分钟分段，不改字）。"""
    folder = os.path.join(_BILI_DOC_DIR, f"{_safe_name(meta['title'])}_{meta['bvid']}", "讲稿")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"P{page['page']:02d}-{_safe_name(page['part'])}.md")
    paras, start, buf = [], 0.0, []
    for x in d["transcript"]:
        if buf and x["t"] - start >= 60:
            paras.append(f"**[{_mmss(start)}]** " + " ".join(buf))
            buf = []
        if not buf:
            start = x["t"]
        buf.append(x["text"])
    if buf:
        paras.append(f"**[{_mmss(start)}]** " + " ".join(buf))
    head = [f"# P{page['page']:02d} {page['part']}", f"- 链接：{d['url']}", f"- UP 主：{meta['owner']} · 时长 {_mmss(page['duration'])}",
            f"- 来源：B站字幕（{d['transcript_language']}），原样保存，未校对；AI 字幕的术语和人名常有错"]
    if d["degraded"]:
        head.append("- ⚠ " + "；".join(d["degraded"]))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(head) + "\n\n" + "\n\n".join(paras) + "\n")
    return path


def fetch_bili(url: str, parts: str | None, max_parts: int, use_cache: bool) -> dict:
    """B站：只取字幕。通过 opencli 驱动用户已登录的 Chrome（只读）；不下载音视频。任何接口报错就停，不重试。"""
    if _host_in((urlparse(url).hostname or "").lower(), ("b23.tv",)):
        r = requests.get(url, headers={"User-Agent": _MOBILE_UA}, allow_redirects=False, timeout=20)
        url = r.headers.get("Location") or url
    m = _BV_RE.search(url)
    if not m:
        raise DigestError("没解析出 BV 号（番剧、专栏、直播链接不支持）")
    bvid = m.group(0)
    spec = parts or (parse_qs(urlparse(url).query).get("p") or ["1"])[0]
    meta_path = os.path.join(CACHE_DIR, f"bilibili_{bvid}_meta.json")
    meta = json.load(open(meta_path, encoding="utf-8")) if use_cache and os.path.isfile(meta_path) else None

    def part_cache(n: int) -> str:
        return os.path.join(CACHE_DIR, f"bilibili_{bvid}-p{n}_v{CACHE_VERSION}.json")

    wanted = _parse_parts(spec, len(meta["pages"])) if meta else None
    need_browser = not meta or any(not (use_cache and os.path.isfile(part_cache(n))) for n in wanted[:max_parts])
    done, degraded, keys = [], [], None
    try:
        if need_browser:
            _opencli("open", f"https://www.bilibili.com/video/{bvid}/", "--window", "background")
            time.sleep(6)
            page = _bili_eval(_BILI_PAGE_JS)
            if page.get("blocked"):
                raise DigestError("B站页面出现风控/验证码，已停手，没有重试")
            if not page.get("v"):
                raise DigestError("页面里没有视频数据（视频不存在，或页面结构变了）")
            meta = {**page["v"], "bvid": bvid}
            os.makedirs(CACHE_DIR, exist_ok=True)
            json.dump(meta, open(meta_path, "w", encoding="utf-8"), ensure_ascii=False)
            wanted = _parse_parts(spec, len(meta["pages"]))
        if len(wanted) > max_parts:
            degraded.append(f"要了 {len(wanted)} 个分P，本次只取前 {max_parts} 个（--max-parts）；已取过的下次走缓存，可用 --parts 接着取")
            wanted = wanted[:max_parts]
        for n in wanted:
            pg = meta["pages"][n - 1]
            if use_cache and os.path.isfile(part_cache(n)):
                d = json.load(open(part_cache(n), encoding="utf-8"))
                d["cached"] = True
            else:
                if keys is None:
                    keys = _bili_eval(_BILI_KEYS_JS)
                    if not keys.get("login"):
                        degraded.append("Chrome 里没有登录 B站，字幕可能拿不到（请用户本人在 Chrome 里登录）")
                else:
                    time.sleep(4)
                q = _wbi_query({"aid": meta["aid"], "cid": pg["cid"]}, keys["img"], keys["sub"])
                res = _bili_eval(_BILI_SUB_JS.replace("__Q__", q))
                if res.get("error"):
                    degraded.append(f"P{n} 取字幕失败（{res['error']}），已停止，后面的分P没有再请求")
                    break
                if not res.get("body"):
                    degraded.append(f"P{n} 没有字幕" + ("（需要登录）" if res.get("need_login") else "") + "：本工具不下载 B站音视频，无法做语音识别")
                    continue
                segs = [{"t": round(a, 1), "text": c} for a, _, c in res["body"]]
                warn, last = [], res["body"][-1][1]
                if last > pg["duration"] + 5 or last < pg["duration"] * 0.6:
                    warn.append(f"字幕结束于 {_mmss(last)}，视频时长 {_mmss(pg['duration'])}，可能不完整或串了别的视频，请核对内容")
                d = {
                    "platform": "bilibili", "video_id": f"{bvid}-p{n}", "url": f"https://www.bilibili.com/video/{bvid}/?p={n}",
                    "title": meta["title"] if len(meta["pages"]) == 1 else f"{meta['title']} · P{n} {pg['part']}", "author": meta["owner"],
                    "posted_at": time.strftime("%Y-%m-%d", time.localtime(meta["pubdate"])), "duration_seconds": pg["duration"],
                    "stats": {"views": meta["stat"].get("view"), "likes": meta["stat"].get("like"), "comments": meta["stat"].get("reply"), "as_of": time.strftime("%Y-%m-%d")},
                    "tags": [], "description": meta.get("desc") or "", "chapters": [], "transcript": segs,
                    "transcript_source": "ai_captions" if res["lan"].startswith("ai-") else "native_captions", "transcript_language": res["lan"],
                    "read_method": f"B站字幕（{res['lan']}）：用用户已登录的 Chrome 只读，未下载音视频", "degraded": warn, "cached": False,
                }
                json.dump(d, open(part_cache(n), "w", encoding="utf-8"), ensure_ascii=False)
            d["json_path"] = part_cache(n)
            d["doc_path"] = _bili_doc(meta, pg, d)
            done.append(d)
    finally:
        if need_browser:
            try:
                _opencli("close")
            except DigestError:
                pass
    if not done:
        raise DigestError("一个分P的字幕都没拿到：" + "；".join(degraded))
    out = dict(done[0])
    out["degraded"] = degraded + [f"{x['video_id']}：{w}" for x in done for w in x["degraded"]]
    out["cached"] = all(x["cached"] for x in done)
    out["total_parts"] = len(meta["pages"])
    out["parts"] = [{"video_id": x["video_id"], "doc_path": x["doc_path"], "json_path": x["json_path"], "lines": len(x["transcript"])} for x in done]
    if len(done) > 1:  # 多个分P时不把全部字幕打到屏幕上，看讲稿文件
        out.update(title=meta["title"], transcript=[], duration_seconds=sum(x["duration_seconds"] for x in done), video_id=bvid)
    return out


def fetch(text: str, mode: str, model: str, n_frames: int, cookies: str | None, max_asr_min: int, use_cache: bool, max_images: int = 12, max_video_mb: int = 200,
          parts: str | None = None, max_parts: int = 20) -> dict:
    local = os.path.expanduser(text.strip().strip("\"'"))
    if os.path.isfile(local):
        return fetch_local(local, mode, model, n_frames, max_asr_min, use_cache)
    if _BV_RE.fullmatch(text.strip()):
        text = f"https://www.bilibili.com/video/{text.strip()}/"
    url = first_url(text)
    host = (urlparse(url).hostname or "").lower()
    if _host_in(host, _BILI):
        d = fetch_bili(url, parts, max_parts, use_cache)
        if n_frames:
            d["degraded"] = d["degraded"] + ["B站暂不支持抽关键帧（不下载视频），--frames 已忽略"]
        return d
    if _host_in(host, _XHS):
        return fetch_xhs(url, mode, model, n_frames, max_images, max_video_mb, max_asr_min, use_cache)
    if _host_in(host, _REFUSED):
        raise DigestError(
            f"暂未实现 {host} 的链接读取。可行做法：在 App 里把视频保存到本地，然后把文件路径交给本工具（支持 mp4/mov/m4a 等）。"
        )
    if not (host in _YT_HOSTS or _host_in(host, _OTHER_OK)):
        raise DigestError(f"暂不支持 {host}：目前支持 YouTube / B站 / 小红书 / X(Twitter) 与本地文件")
    yt = youtube_id(url)
    canon = f"https://www.youtube.com/watch?v={yt}" if yt else url
    info = None
    if yt:
        path = _cache(yt)
        if use_cache and os.path.isfile(path) and mode != "force":
            d = json.load(open(path, encoding="utf-8"))
            d["cached"] = True
            return _finish(d, None, n_frames, cookies, path)
    info = json.loads(ytdlp(["-J", "--skip-download", "--no-playlist", canon], cookies, 90))
    platform, vid = (info.get("extractor_key") or "web").lower(), str(info.get("id"))
    path = os.path.join(CACHE_DIR, f"{platform}_{vid}_v{CACHE_VERSION}.json")
    if use_cache and os.path.isfile(path) and mode != "force":
        d = json.load(open(path, encoding="utf-8"))
        d["cached"] = True
        return _finish(d, info, n_frames, cookies, path)
    degraded, segs, source, lang = [], [], "none", None
    got = None if mode == "force" else captions(info)
    if got:
        segs, source, lang = got
    elif mode != "off":
        try:
            segs, lang = asr(canon, info, model, cookies, max_asr_min)
            source = "asr"
        except DigestError as e:
            degraded.append(f"没有可用字幕，语音识别未完成：{e}")
    else:
        degraded.append("没有字幕，且 --asr off")
    ud = info.get("upload_date") or ""
    d = {
        "platform": platform, "video_id": vid, "url": canon, "title": info.get("title") or info.get("description", "")[:60],
        "author": info.get("uploader") or info.get("channel"),
        "posted_at": f"{ud[:4]}-{ud[4:6]}-{ud[6:]}" if len(ud) == 8 else None,
        "duration_seconds": info.get("duration"),
        "stats": {"views": info.get("view_count"), "likes": info.get("like_count"), "comments": info.get("comment_count"), "as_of": time.strftime("%Y-%m-%d")},
        "tags": info.get("tags") or [], "description": info.get("description") or "",
        "chapters": [{"t": c.get("start_time"), "title": c.get("title")} for c in info.get("chapters") or []],
        "transcript": segs, "transcript_source": source, "transcript_language": lang,
        "degraded": degraded, "cached": False,
    }
    if segs:
        os.makedirs(CACHE_DIR, exist_ok=True)
        json.dump(d, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    return _finish(d, info, n_frames, cookies, path)


def fetch_local(path: str, mode: str, model: str, n_frames: int, max_asr_min: int, use_cache: bool) -> dict:
    st = os.stat(path)
    vid = hashlib.sha1(f"{os.path.abspath(path)}{st.st_mtime_ns}{st.st_size}".encode()).hexdigest()[:12]
    cpath = os.path.join(CACHE_DIR, f"file_{vid}_v{CACHE_VERSION}.json")
    if use_cache and os.path.isfile(cpath) and mode != "force":
        d = json.load(open(cpath, encoding="utf-8"))
        d["cached"] = True
        return _finish(d, None, n_frames, None, cpath)
    ff = ffmpeg_exe()
    dur = _probe_duration(ff, path) if ff else 0.0
    degraded, segs, lang = [], [], None
    if mode == "off":
        degraded.append("本地文件没有字幕，且 --asr off")
    elif dur > max_asr_min * 60:
        degraded.append(f"文件 {int(dur // 60)} 分钟，超过 ASR 上限 {max_asr_min} 分钟（可加 --max-asr-minutes）")
    else:
        try:
            segs, lang = asr_file(path, model, None)
            if not segs:
                degraded.append("语音识别没有识别出任何内容（可能没有人声，只有背景音乐）")
        except ImportError:
            degraded.append("没装 faster-whisper（用 ~/.cache/video-digest-venv/bin/python 运行本脚本）")
        except DigestError as e:
            degraded.append(str(e))
    d = {
        "platform": "file", "video_id": vid, "url": os.path.abspath(path), "title": os.path.basename(path), "author": None,
        "posted_at": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)), "duration_seconds": round(dur) or None,
        "stats": {"views": None, "likes": None, "comments": None, "as_of": time.strftime("%Y-%m-%d")},
        "tags": [], "description": "", "chapters": [], "transcript": segs,
        "transcript_source": "asr" if segs else "none", "transcript_language": lang, "degraded": degraded, "cached": False,
    }
    if segs:
        os.makedirs(CACHE_DIR, exist_ok=True)
        json.dump(d, open(cpath, "w", encoding="utf-8"), ensure_ascii=False)
    return _finish(d, None, n_frames, None, cpath)


def _finish(d: dict, info: dict | None, n_frames: int, cookies: str | None, path: str) -> dict:
    d["json_path"] = path
    if n_frames:
        try:
            meta = info or {"duration": d["duration_seconds"], "chapters": [{"start_time": c["t"]} for c in d["chapters"]]}
            d["frames"] = frames(d["url"], meta, n_frames, cookies, f"{d['platform']}_{d['video_id']}")
        except DigestError as e:
            d["degraded"] = d["degraded"] + [f"关键帧失败：{e}"]
    return d


def norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", s, flags=re.UNICODE).lower()


def verify(target: str, quotes: list[str]) -> list[dict]:
    path = target if target.endswith(".json") and os.path.isfile(target) else None
    if not path:
        hits = sorted(glob.glob(os.path.join(CACHE_DIR, f"*_{target}_v*.json")))
        if not hits:
            raise DigestError(f"没有 {target} 的缓存，先运行 fetch（或直接传缓存 json 路径）")
        path = hits[-1]
    d = json.load(open(path, encoding="utf-8"))
    segs = d["transcript"]
    if d.get("platform") == "xiaohongshu" and d.get("description"):
        segs = segs + [{"t": 0, "text": d["description"]}]  # 正文也是原文；图里的字没有文本，校验不到
    full, starts = "", []
    for s in segs:
        starts.append((len(full), s["t"]))
        full += norm(s["text"])
    res = []
    for q in quotes:
        nq = norm(q)
        i = full.find(nq) if nq else -1
        t = None
        if i >= 0:
            t = next(tt for off, tt in reversed(starts) if off <= i)
        res.append({"quote": q, "found": i >= 0, "approx_t": t})
    return res


def to_md(d: dict, max_chars: int) -> str:
    s = d["stats"]
    names = {"views": "播放", "likes": "点赞", "collects": "收藏", "comments": "评论", "shares": "分享"}
    stat = " · ".join(f"{n} {s[k]}" for k, n in names.items() if s.get(k) is not None)
    dur = f" · 时长 {d['duration_seconds']}s" if d["duration_seconds"] else ""
    src = f"- 读取方式：{d['read_method']}" if d.get("read_method") else f"- 转写来源：{d['transcript_source']}（{d['transcript_language']}）"
    L = [f"# {d['title']}", f"- 链接：{d['url']}", f"- 作者：{d['author']} · 发布 {d['posted_at']}{dur}",
         f"- {stat}（{s['as_of']} 快照）", src + ("　[来自缓存]" if d["cached"] else ""),
         f"- 完整 JSON：{d['json_path']}"]
    if d.get("parts"):
        L += [f"- 分P：本次 {len(d['parts'])} 个 / 共 {d['total_parts']} 个", "", "## 讲稿文件"]
        L += [f"- {x['video_id']}（{x['lines']} 条字幕）：{x['doc_path']}" for x in d["parts"]]
    if d.get("tags"):
        L.append("- 标签：" + " ".join(d["tags"]))
    if d["degraded"]:
        L.append("- ⚠ " + "；".join(d["degraded"]))
    if d["platform"] == "xiaohongshu":
        L += ["", "## 正文", d["description"] or "（无正文）"]
        if d.get("images"):
            L += ["", "## 图片（用 Read 工具逐张查看）"] + [f"- [第 {x['i'] + 1} 张] {x['path']}" for x in d["images"]]
    if d["chapters"]:
        L += ["", "## 章节"] + [f"- [{int(c['t'])}s] {c['title']}" for c in d["chapters"]]
    if d.get("frames"):
        L += ["", "## 关键帧（用 Read 工具查看图片）"] + [f"- [{int(f['t'])}s] {f['path']}" for f in d["frames"]]
    if d["transcript"]:
        text = "\n".join(f"[{int(x['t'])}s] {x['text']}" for x in d["transcript"])
        L += ["", "## 转写" + (f"（已截断到 {max_chars} 字，全文见上面的 JSON）" if len(text) > max_chars else ""), text[:max_chars]]
    return "\n".join(L)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("input")
    f.add_argument("--asr", choices=["auto", "off", "force"], default="auto")
    f.add_argument("--model", default="small")
    f.add_argument("--frames", type=int, default=0)
    f.add_argument("--format", choices=["md", "json"], default="md")
    f.add_argument("--max-chars", type=int, default=30000)
    f.add_argument("--max-asr-minutes", type=int, default=30)
    f.add_argument("--max-images", type=int, default=12, help="小红书图文笔记最多下载几张图，0 表示不下载")
    f.add_argument("--max-video-mb", type=int, default=200, help="小红书视频笔记最多下载多大的视频文件（MB）")
    f.add_argument("--parts", help="B站分P：3 / 1-5 / 1,3,5 / all；默认取链接里的 ?p=，没有则第 1 个")
    f.add_argument("--max-parts", type=int, default=20, help="B站一次最多取几个分P")
    f.add_argument("--cookies-file")
    f.add_argument("--no-cache", action="store_true")
    v = sub.add_parser("verify")
    v.add_argument("target")
    v.add_argument("quotes", nargs="+")
    a = p.parse_args()
    try:
        if a.cmd == "fetch":
            d = fetch(a.input, a.asr, a.model, a.frames, a.cookies_file, a.max_asr_minutes, not a.no_cache, a.max_images, a.max_video_mb, a.parts, a.max_parts)
            print(json.dumps(d, ensure_ascii=False, indent=2) if a.format == "json" else to_md(d, a.max_chars))
        else:
            print(json.dumps(verify(a.target, a.quotes), ensure_ascii=False, indent=2))
    except DigestError as e:
        print(f"失败：{e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()

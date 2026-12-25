# -*- coding: utf-8 -*-
"""生成 StemLab 推广短片（抖音竖屏 1080×1920，女声旁白 + 字幕）。

用法（在 D:\\StemLab 下）：
    python tools\\build_promo.py

输入：docs\\*.png（真实界面截图）、docs\\promo\\vo\\vo01..08.wav（旁白）
输出：docs\\promo\\stemlab-promo-vertical.mp4

全部帧在内存里画好直接喂给 ffmpeg，不落 PNG 中间文件。
"""
from __future__ import annotations

import os
import subprocess
import sys

import numpy as np
import soundfile as sf
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs")
PROMO = os.path.join(DOCS, "promo")
VO_DIR = os.path.join(PROMO, "vo")
OUT_MP4 = os.path.join(PROMO, "stemlab-promo-vertical.mp4")
AUDIO_WAV = os.path.join(PROMO, "narration-48k.wav")

W, H, FPS = 1080, 1920, 30
FONT_BD = r"C:\Windows\Fonts\msyhbd.ttc"
FONT_RG = r"C:\Windows\Fonts\msyh.ttc"

ACC1 = (167, 139, 250)     # 薰衣草紫
ACC2 = (244, 114, 182)     # 粉
WHITE = (255, 255, 255)
GREY = (168, 172, 190)

# ---------------------------------------------------------------- 分镜表
# kicker=序号标签, h1/h2=两行大标题(h2 走渐变), img=截图, sub=字幕(和旁白一致)
SHOTS = [
    dict(kicker="01 · 全流程", h1="一首 AI 歌", h2="变成能上架的专业工程",
         img="screenshot-mixer.png",
         sub="写完的歌，怎么变成能上架的专业工程？全在浏览器里，三步搞定。"),
    dict(kicker="02 · 导入", h1="拖进来就行", h2="资料自己带出来",
         img="screenshot-tags-read.png",
         sub="直接把音频拖进来，标题、艺术家、专辑、封面，文件资料自动带出来。"),
    dict(kicker="03 · 分轨", h1="一键分轨", h2="直接吃你的显卡",
         img="screenshot-main.png",
         sub="一键分轨，人声、鼓、贝斯、其他，四轨立刻分开，而且直接调用你的显卡算。"),
    dict(kicker="04 · 编曲", h1="缺乐器", h2="AI 补鼓、贝斯、铺底",
         img="screenshot-arrange.png",
         sub="缺乐器？AI 编曲补上鼓组、贝斯、和弦铺底，用的都是真乐器采样。"),
    dict(kicker="05 · 混音", h1="每一轨", h2="都能单独捏",
         img="screenshot-fx.png",
         sub="每一轨都能单独调音量、声像，还有 EQ、压缩、混响，六件套全给。"),
    dict(kicker="06 · 成品处理", h1="先试听", h2="再决定怎么导出",
         img="screenshot-mastering.png",
         sub="怕平台说结尾截断？先试听对比，满意了再定淡出和响度，一步到位。"),
    dict(kicker="07 · 导出", h1="WAV / MP3", h2="标签一起写进文件",
         img="screenshot-export.png",
         sub="导出 WAV 或者 MP3，标签一起写进文件，分轨也一起打包给你。"),
    dict(kicker="08 · 本地运行", h1="音频不上传", h2="全在你自己的电脑里",
         img="screenshot-main.png",
         sub="全程本地处理，音频不上传云端。StemLab，小烧出品。"),
]

LEAD_FIRST, LEAD, TAIL = 0.35, 0.5, 0.30


# ---------------------------------------------------------------- 小工具
def font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def text_size(draw: ImageDraw.ImageDraw, s: str, f: ImageFont.FreeTypeFont):
    b = draw.textbbox((0, 0), s, font=f)
    return b[2] - b[0], b[3] - b[1]


def wrap(draw, s: str, f, max_w: int) -> list[str]:
    lines, cur = [], ""
    for ch in s:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if text_size(draw, cur + ch, f)[0] <= max_w:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines


def vgrad(size, top, bot) -> Image.Image:
    w, h = size
    a = np.zeros((h, w, 3), np.float32)
    for i, (c1, c2) in enumerate(zip(top, bot)):
        a[:, :, i] = np.linspace(c1, c2, h)[:, None]
    return Image.fromarray(a.astype(np.uint8), "RGB")


def grad_text(base: Image.Image, xy, s: str, f, c1=ACC1, c2=ACC2):
    """把文字按水平渐变画到 base 上（返回文字宽高）。"""
    d = ImageDraw.Draw(base)
    x, y = xy
    tw, th = text_size(d, s, f)
    pad = 8
    mask = Image.new("L", (tw + pad * 2, th + pad * 2), 0)
    ImageDraw.Draw(mask).text((pad - d.textbbox((0, 0), s, font=f)[0],
                               pad - d.textbbox((0, 0), s, font=f)[1]), s, 255, font=f)
    g = vgrad((mask.width, mask.height), c1, c2).convert("RGB")
    base.paste(g, (x - pad, y - pad), mask)
    return tw, th


def cover(im: Image.Image, w: int, h: int) -> Image.Image:
    r = max(w / im.width, h / im.height)
    n = im.convert("RGB").resize((max(1, int(im.width * r)), max(1, int(im.height * r))), Image.LANCZOS)
    left = (n.width - w) // 2
    top = (n.height - h) // 2
    return n.crop((left, top, left + w, top + h))


def rounded(im: Image.Image, radius: int) -> Image.Image:
    mask = Image.new("L", im.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, im.width - 1, im.height - 1], radius, fill=255)
    out = im.convert("RGBA")
    out.putalpha(mask)
    return out


# ---------------------------------------------------------------- 每个分镜的静态素材
class Shot:
    def __init__(self, spec, dur: float):
        self.spec = spec
        self.dur = dur
        im = Image.open(os.path.join(DOCS, spec["img"])).convert("RGB")
        self.src = im
        portrait = im.width / im.height < 0.95
        max_h = 960 if portrait else 830
        max_w = 950
        r = min(max_w / im.width, max_h / im.height)
        self.cw, self.ch = int(im.width * r), int(im.height * r)
        self.card = rounded(im.resize((self.cw, self.ch), Image.LANCZOS), 26)
        self.card_top = 520 if portrait else 582
        # 背景：模糊压暗 + 品牌紫色
        bg = cover(im, W, H).resize((W // 4, H // 4), Image.LANCZOS).filter(ImageFilter.GaussianBlur(5))
        bg = bg.resize((W, H), Image.BILINEAR)
        dark = Image.new("RGB", (W, H), (10, 8, 18))
        bg = Image.blend(bg, dark, 0.62)
        glow = vgrad((W, H), (46, 28, 92), (8, 6, 14))
        self.bg = Image.blend(bg, glow, 0.45)
        # 文案
        self.f_kick = font(FONT_BD, 34)
        self.f_h1 = font(FONT_BD, 84)
        self.f_h2 = font(FONT_BD, 62)
        self.f_sub = font(FONT_RG, 44)
        d = ImageDraw.Draw(self.bg)
        self.h1 = spec["h1"]
        self.h2 = spec["h2"]
        # 第二行太长就换行
        self.h2_lines = wrap(d, self.h2, self.f_h2, 940)
        self.sub_lines = wrap(d, spec["sub"], self.f_sub, 880)


def ease_out(p: float) -> float:
    p = max(0.0, min(1.0, p))
    return 1 - (1 - p) ** 3


def draw_shot(sh: Shot, t: float) -> Image.Image:
    """t: 该分镜内部时间（秒）"""
    frame = sh.bg.copy()
    d = ImageDraw.Draw(frame, "RGBA")
    dur = sh.dur
    p = t / dur if dur else 1.0

    # --- 顶栏品牌
    d.ellipse([64, 76, 64 + 56, 76 + 56], fill=(139, 124, 255, 235))
    d.rounded_rectangle([80, 92, 86, 116], 3, fill=(255, 255, 255, 235))
    d.rounded_rectangle([92, 84, 98, 124], 3, fill=(255, 255, 255, 235))
    d.rounded_rectangle([104, 96, 110, 112], 3, fill=(255, 255, 255, 235))
    d.text((136, 84), "StemLab", font=font(FONT_BD, 40), fill=WHITE)
    d.text((138, 122), "LOCAL STUDIO · 小烧", font=font(FONT_RG, 22), fill=GREY)

    # --- 标签胶囊
    enter = ease_out(t / 0.45)
    dy = int((1 - enter) * 26)
    kw = text_size(d, sh.spec["kicker"], sh.f_kick)[0]
    d.rounded_rectangle([64, 200 + dy, 64 + kw + 44, 200 + dy + 52], 26,
                        fill=(139, 124, 255, 46), outline=(167, 139, 250, 120), width=2)
    d.text((86, 210 + dy), sh.spec["kicker"], font=sh.f_kick, fill=(214, 205, 255))

    # --- 大标题（h1 白 / h2 渐变）
    y = 290 + dy
    d.text((62, y), sh.h1, font=sh.f_h1, fill=WHITE)
    y += 108
    for line in sh.h2_lines:
        grad_text(frame, (62, y), line, sh.f_h2)
        y += 78

    # --- 截图卡片（入场滑入 + 缓慢推近）
    zin = 1.0 + 0.045 * p
    cw, chh = int(sh.cw * zin), int(sh.ch * zin)
    card = sh.card.resize((cw, chh), Image.BILINEAR)
    cx = (W - cw) // 2
    cy = int(sh.card_top - (chh - sh.ch) * 0.35) + int((1 - enter) * 40)
    # 卡片光晕
    glow = Image.new("RGBA", (cw + 60, chh + 60), (0, 0, 0, 0))
    ImageDraw.Draw(glow).rounded_rectangle([0, 0, cw + 59, chh + 59], 40, fill=(139, 124, 255, 26))
    glow = glow.filter(ImageFilter.GaussianBlur(18))
    frame.paste(Image.new("RGB", glow.size, (0, 0, 0)), (cx - 30, cy - 30), glow)
    frame.paste(card, (cx, cy), card)
    d = ImageDraw.Draw(frame, "RGBA")
    d.rounded_rectangle([cx, cy, cx + cw - 1, cy + chh - 1], 26, outline=(255, 255, 255, 34), width=2)

    # --- 字幕条
    if sh.sub_lines:
        fz = font(FONT_RG, 44)
        lh = 62
        bh = lh * len(sh.sub_lines) + 40
        by = 1548
        d.rounded_rectangle([58, by, W - 58, by + bh], 24, fill=(8, 7, 14, 190))
        ty = by + 20
        for line in sh.sub_lines:
            tw = text_size(d, line, fz)[0]
            d.text(((W - tw) // 2, ty), line, font=fz, fill=(255, 255, 255))
            ty += lh

    # --- 底部进度（分镜小段）
    n = len(SHOTS)
    seg_w = (W - 128 - (n - 1) * 10) // n
    cur = SHOTS.index(sh.spec)
    for i in range(n):
        x0 = 64 + i * (seg_w + 10)
        d.rounded_rectangle([x0, 1846, x0 + seg_w, 1852], 3, fill=(255, 255, 255, 40))
        if i < cur:
            d.rounded_rectangle([x0, 1846, x0 + seg_w, 1852], 3, fill=(167, 139, 250, 190))
        elif i == cur:
            d.rounded_rectangle([x0, 1846, x0 + int(seg_w * min(1.0, t / max(0.01, dur))), 1852], 3,
                                fill=(244, 114, 182, 235))
    return frame


def draw_endcard(t: float, dur: float) -> Image.Image:
    p = min(1.0, t / dur)
    bg = vgrad((W, H), (38, 24, 74), (9, 7, 16)).convert("RGBA")
    # 光圈
    halo = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dh = ImageDraw.Draw(halo)
    dh.ellipse([W // 2 - 330, 240, W // 2 + 330, 900], fill=(167, 139, 250, 40))
    halo = halo.filter(ImageFilter.GaussianBlur(90))
    bg.alpha_composite(halo)
    d = ImageDraw.Draw(bg, "RGBA")

    d.ellipse([W // 2 - 70, 430, W // 2 + 70, 570], fill=(139, 124, 255, 240))
    d.rounded_rectangle([W // 2 - 44, 476, W // 2 - 28, 524], 5, fill=(255, 255, 255, 240))
    d.rounded_rectangle([W // 2 - 12, 458, W // 2 + 4, 542], 5, fill=(255, 255, 255, 240))
    d.rounded_rectangle([W // 2 + 22, 484, W // 2 + 38, 516], 5, fill=(255, 255, 255, 240))

    f_big = font(FONT_BD, 96)
    tw = text_size(d, "StemLab", f_big)[0]
    d.text(((W - tw) // 2, 620), "StemLab", font=f_big, fill=WHITE)
    f_tag = font(FONT_RG, 40)
    s = "本地运行 · 音频不上传云端"
    d.text(((W - text_size(d, s, f_tag)[0]) // 2, 748), s, font=f_tag, fill=(206, 200, 230))

    s2 = "多轨编曲 · 分轨混音 · 成品处理"
    f_s2 = font(FONT_RG, 38)
    d.text(((W - text_size(d, s2, f_s2)[0]) // 2, 830), s2, font=f_s2, fill=GREY)

    # 二维码
    qr_path = os.path.join(DOCS, "sponsor-wechat.png")
    if os.path.exists(qr_path):
        qr = Image.open(qr_path).convert("RGB").resize((360, 384), Image.LANCZOS)
        qr = rounded(qr, 22)
        qx, qy = (W - 360) // 2, 980
        plate = Image.new("RGBA", (400, 424), (0, 0, 0, 0))
        ImageDraw.Draw(plate).rounded_rectangle([0, 0, 399, 423], 30, fill=(255, 255, 255, 245))
        bg.alpha_composite(plate, (qx - 20, qy - 20))
        bg.paste(qr, (qx, qy), qr)
        d = ImageDraw.Draw(bg, "RGBA")
        f_q = font(FONT_RG, 32)
        s3 = "扫码赞助 / 加微信聊"
        d.text(((W - text_size(d, s3, f_q)[0]) // 2, qy + 430), s3, font=f_q, fill=GREY)

    f_gh = font(FONT_RG, 32)
    s4 = "github.com/hole5/StemLab"
    tw4 = int(d.textlength(s4, font=f_gh))
    bx0, bx1 = (W - tw4) // 2 - 40, (W + tw4) // 2 + 40
    d.rounded_rectangle([bx0, 1536, bx1, 1610], 37,
                        fill=(30, 24, 52), outline=(167, 139, 250, 160), width=2)
    d.text(((W - tw4) // 2, 1558), s4, font=f_gh, fill=(240, 236, 255))
    f_by = font(FONT_RG, 28)
    s5 = "作者 · 小烧"
    d.text(((W - text_size(d, s5, f_by)[0]) // 2, 1680), s5, font=f_by, fill=(140, 136, 160))
    return bg.convert("RGB")


# ---------------------------------------------------------------- 音频
def build_audio(shots):
    sr = 48000
    total = sum(s.dur for s in shots) + 0.6
    buf = np.zeros((int(total * sr), 2), np.float32)
    for s in shots:
        p = os.path.join(VO_DIR, "vo%02d.wav" % s.vo_index)
        y, sr0 = sf.read(p, dtype="float32")
        if y.ndim == 1:
            y = np.stack([y, y], 1)
        if sr0 != sr:  # 线性重采样足够（44.1k → 48k）
            n = int(round(y.shape[0] * sr / sr0))
            pos = np.linspace(0, y.shape[0] - 1, n)
            a = np.arange(y.shape[0])
            y = np.stack([np.interp(pos, a, y[:, c]) for c in range(2)], 1).astype(np.float32)
        i0 = int(s.start * sr)
        i1 = min(buf.shape[0], i0 + y.shape[0])
        buf[i0:i1] += y[: i1 - i0]
    peak = float(np.max(np.abs(buf))) or 1.0
    buf *= 0.72 / peak
    sf.write(AUDIO_WAV, buf, sr, subtype="PCM_16")
    return total


# ---------------------------------------------------------------- 主流程
def main():
    # 时长：旁白 + 前后留白
    shots = []
    t = 0.0
    for i, spec in enumerate(SHOTS):
        p = os.path.join(VO_DIR, "vo%02d.wav" % (i + 1))
        info = sf.info(p)
        lead = LEAD_FIRST if i == 0 else LEAD
        dur = lead + info.frames / info.samplerate + TAIL
        start = t
        t += dur
        sh = Shot(spec, dur)
        sh.vo_index = i + 1  # 旁白文件序号
        sh.start = start + lead
        sh.dur = dur
        shots.append(sh)
    total = build_audio(shots)
    print("旁白总长 %.2fs，视频 %.2fs，共 %d 帧" % (total, t, int(t * FPS)))

    ff = os.path.join(ROOT, "bin", "ffmpeg.exe")
    if not os.path.exists(ff):
        ff = "ffmpeg"
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "%dx%d" % (W, H), "-r", str(FPS), "-i", "pipe:0",
           "-i", AUDIO_WAV,
           "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", OUT_MP4]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    total_frames = int(round(t * FPS))
    fade = 7
    prev_last = None
    done = 0
    for idx, sh in enumerate(shots):
        n = int(round(sh.dur * FPS))
        for k in range(n):
            tt = k / FPS
            img = draw_endcard(tt, sh.dur) if idx == len(shots) - 1 else draw_shot(sh, tt)
            if prev_last is not None and k < fade:
                img = Image.blend(prev_last, img.convert("RGB"), (k + 1) / (fade + 1))
            proc.stdin.write(img.convert("RGB").tobytes())
            prev_last = img.convert("RGB")
            done += 1
            if done % 90 == 0:
                print("  %d / %d" % (done, total_frames), flush=True)
    proc.stdin.close()
    proc.wait()
    print("done:", OUT_MP4, os.path.getsize(OUT_MP4) // 1024, "KB")


if __name__ == "__main__":
    main()

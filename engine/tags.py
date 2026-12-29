"""音频文件资料（标签 / 封面）读写。

支持格式：MP3(ID3v2)、FLAC、M4A/MP4、OGG Vorbis、WAV(ID3 chunk)、AIFF(ID3)。
依赖 mutagen（纯 Python，约 1 MB）：`python -m pip install mutagen`。

对外两个入口：
    read(path)                     -> 一个文件的技术信息 + 标签 + 封面信息
    write(path, tags, cover=...)   -> 按"只写给了的字段"更新标签
"""
from __future__ import annotations

import base64
import os
import time

AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a", ".mp4", ".ogg", ".aiff", ".aif", ".aac", ".opus"}

# 界面上的字段顺序（跟参考图一致）
FIELDS = [
    ("title", "标题"),
    ("artist", "艺术家"),
    ("album", "专辑"),
    ("albumartist", "专辑艺术家"),
    ("composer", "作曲家"),
    ("year", "年份"),
    ("track", "音轨号"),
    ("disc", "CD 号"),
    ("genre", "流派"),
    ("comment", "注释"),
]

FIELD_LABEL = {k: v for k, v in FIELDS}

ID3_MAP = {
    "title": "TIT2",
    "artist": "TPE1",
    "album": "TALB",
    "albumartist": "TPE2",
    "composer": "TCOM",
    "track": "TRCK",
    "disc": "TPOS",
    "genre": "TCON",
    "year": "TDRC",
}

MP4_MAP = {
    "title": "\xa9nam",
    "artist": "\xa9ART",
    "album": "\xa9alb",
    "albumartist": "aART",
    "composer": "\xa9wrt",
    "year": "\xa9day",
    "genre": "\xa9gen",
    "comment": "\xa9cmt",
}

VORBIS_MAP = {
    "title": "title",
    "artist": "artist",
    "album": "album",
    "albumartist": "albumartist",
    "composer": "composer",
    "year": "date",
    "track": "tracknumber",
    "disc": "discnumber",
    "genre": "genre",
    "comment": "comment",
}


def _mutagen():
    try:
        import mutagen  # noqa: F401
    except Exception as e:  # pragma: no cover
        raise RuntimeError("没有安装 mutagen，无法读写标签（python -m pip install mutagen）") from e
    return True


def has_mutagen() -> bool:
    try:
        return _mutagen()
    except Exception:
        return False


# ---------------------------------------------------------------- 图片小工具

def image_size(data: bytes) -> tuple[int, int] | None:
    """从 JPEG / PNG / GIF / WEBP 头里读出像素尺寸（不解码整张图）。"""
    try:
        if data[:3] == b"\xff\xd8\xff":  # JPEG
            i = 2
            n = len(data)
            while i < n - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg = int.from_bytes(data[i + 2:i + 4], "big")
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB,
                              0xCD, 0xCE, 0xCF):
                    h = int.from_bytes(data[i + 5:i + 7], "big")
                    w = int.from_bytes(data[i + 7:i + 9], "big")
                    return w, h
                i += 2 + seg
            return None
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            w = int.from_bytes(data[16:20], "big")
            h = int.from_bytes(data[20:24], "big")
            return w, h
        if data[:6] in (b"GIF87a", b"GIF89a"):
            w = int.from_bytes(data[6:8], "little")
            h = int.from_bytes(data[8:10], "little")
            return w, h
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            if data[12:16] == b"VP8X":
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
                return w, h
    except Exception:
        return None
    return None


def image_mime(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


# ---------------------------------------------------------------- 读

def _tag_strings(v) -> str:
    """把 mutagen 里各种值统一成一行字符串（多值用 " / " 连，避免界面里换行）。"""
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        if not v:
            return ""
        if isinstance(v[0], (list, tuple)):
            return " / ".join(str(x) for pair in v for x in pair)
        return " / ".join(str(x) for x in v)
    return str(v)


def _read_id3(tag) -> tuple[dict, bytes | None, dict]:
    out: dict[str, str] = {}
    for key, frame_id in ID3_MAP.items():
        if frame_id == "TDRC":
            fr = tag.get("TDRC")
            if fr is None:
                fr = tag.get("TYER")
            out[key] = _tag_strings(fr.text if fr is not None else "")
        else:
            fr = tag.get(frame_id)
            out[key] = _tag_strings(getattr(fr, "text", None))
    comm = tag.get("COMM::eng") or tag.get("COMM:") or next(
        (t for t in tag.values() if t.FrameID == "COMM"), None)
    out["comment"] = _tag_strings(getattr(comm, "text", None))
    cover = None
    apics = [t for t in tag.values() if t.FrameID == "APIC"]
    if apics:
        apics.sort(key=lambda t: 0 if getattr(t, "type", 0) == 3 else 1)
        a = apics[0]
        cover = {"data": a.data, "mime": getattr(a, "mime", None) or image_mime(a.data)}
    ver = getattr(tag, "version", None)
    meta = {"id3_version": ver}
    return out, (cover["data"] if cover else None), meta


def _read_mp4(path) -> tuple[dict, bytes | None, dict]:
    from mutagen.mp4 import MP4

    f = MP4(path)
    t = f.tags or {}
    out = {k: _tag_strings(t.get(tag)) for k, tag in MP4_MAP.items()}
    trkn = t.get("trkn")
    out["track"] = f"{trkn[0][0]}/{trkn[0][1]}" if trkn and trkn[0][1] else (
        str(trkn[0][0]) if trkn else "")
    disk = t.get("disk")
    out["disc"] = f"{disk[0][0]}/{disk[0][1]}" if disk and disk[0][1] else (
        str(disk[0][0]) if disk else "")
    covr = t.get("covr")
    data = bytes(covr[0]) if covr else None
    return out, data, {"mp4": True}


def _read_vorbis(path) -> tuple[dict, bytes | None, dict]:
    from mutagen.oggvorbis import OggVorbis

    f = OggVorbis(path)
    out = {k: _tag_strings(f.get(key)) for k, key in VORBIS_MAP.items()}
    data = None
    for key, value in (f.tags or {}).items():
        if key.upper() in ("METADATA_BLOCK_PICTURE", "COVERART"):
            try:
                if key.upper() == "COVERART":
                    data = base64.b64decode(value[0])
                else:
                    from mutagen.flac import Picture

                    pic = Picture(base64.b64decode(value[0]))
                    data = pic.data
            except Exception:
                data = None
            if data:
                break
    return out, data, {}


def _read_ape(path: str) -> tuple[dict, bytes | None]:
    """读 APEv2 标签（Mp3tag / foobar 常给无损或 mp3 写这个，ID3 是空的）。

    Mp3tag 里看得见、本项目看不见，多半就是这种情况。
    """
    try:
        from mutagen.apev2 import APEv2

        a = APEv2(path)
        if not a:
            return {}, None
    except Exception:
        return {}, None
    low = {str(k).lower(): v for k, v in a.items()}

    def pick(*keys):
        for k in keys:
            if k in low:
                return _tag_strings(str(low[k]))
        return ""

    out = {
        "title": pick("title"),
        "artist": pick("artist"),
        "album": pick("album"),
        "albumartist": pick("album artist", "albumartist"),
        "composer": pick("composer"),
        "year": pick("year", "date"),
        "track": pick("track", "tracknumber"),
        "disc": pick("disc", "discnumber"),
        "genre": pick("genre"),
        "comment": pick("comment"),
    }
    cover = None
    for k, v in a.items():
        if str(k).lower().startswith("cover art"):
            try:
                cover = bytes(v.value)
            except Exception:
                cover = None
            if cover:
                break
    return {k: v for k, v in out.items() if v}, cover


def _tech(path: str) -> dict:
    """技术信息：格式、编码、比特率、采样率、时长。"""
    ext = os.path.splitext(path)[1].lower()
    try:
        size = os.path.getsize(path)
    except OSError:  # 文件不存在 / 无权限：技术信息留空，由 read() 报「文件不存在」
        size = 0
    info = {
        "format": "", "codec": "", "bitrate": None, "sample_rate": None,
        "channels": None, "bits": None, "length": 0.0, "size": size, "id3": None,
    }
    try:
        if ext == ".mp3":
            from mutagen.mp3 import MP3

            f = MP3(path)
            info["format"] = "MP3"
            info["codec"] = "MPEG-1 Layer III" if f.info.version == 1.0 else f"MPEG-{f.info.version:.0f} Layer III"
            info["bitrate"] = f.info.bitrate
            info["sample_rate"] = f.info.sample_rate
            info["channels"] = f.info.channels
            info["length"] = f.info.length
            info["id3"] = getattr(f.tags, "version", None) if f.tags else None
        elif ext == ".flac":
            from mutagen.flac import FLAC

            f = FLAC(path)
            info["format"] = "FLAC"
            info["codec"] = "FLAC"
            info["sample_rate"] = f.info.sample_rate
            info["channels"] = f.info.channels
            info["bits"] = f.info.bits_per_sample
            info["length"] = f.info.length
            info["bitrate"] = int(size * 8 / f.info.length) if f.info.length else None
        elif ext in (".m4a", ".mp4", ".aac"):
            from mutagen.mp4 import MP4

            f = MP4(path)
            info["format"] = "MP4" if ext == ".mp4" else "M4A"
            info["codec"] = "MPEG-4 Audio"
            info["sample_rate"] = f.info.sample_rate
            info["channels"] = f.info.channels
            info["length"] = f.info.length
            info["bitrate"] = f.info.bitrate
        elif ext == ".wav":
            import wave as _w

            with _w.open(path, "rb") as w:
                info["sample_rate"] = w.getframerate()
                info["channels"] = w.getnchannels()
                info["bits"] = w.getsampwidth() * 8
                info["length"] = w.getnframes() / float(w.getframerate() or 1)
            info["format"] = "WAV"
            info["codec"] = "PCM"
            info["bitrate"] = int(size * 8 / info["length"]) if info["length"] else None
        elif ext in (".ogg", ".opus"):
            from mutagen.oggvorbis import OggVorbis

            f = OggVorbis(path)
            info["format"] = "OGG"
            info["codec"] = "Vorbis"
            info["sample_rate"] = f.info.sample_rate
            info["channels"] = f.info.channels
            info["bitrate"] = int(size * 8 / f.info.length) if f.info.length else None
            info["length"] = f.info.length
        elif ext in (".aiff", ".aif"):
            from mutagen.aiff import AIFF

            f = AIFF(path)
            info["format"] = "AIFF"
            info["codec"] = "PCM"
            info["sample_rate"] = f.info.sample_rate
            info["channels"] = f.info.channels
            info["bits"] = f.info.bits_per_sample
            info["length"] = f.info.length
            info["bitrate"] = int(size * 8 / info["length"]) if info["length"] else None
        else:
            info["format"] = ext.lstrip(".").upper() or "?"
    except Exception:
        pass
    return info


def read(path: str) -> dict:
    """读一个文件的资料：技术信息 + 标签 + 封面（不含图片本体，只给尺寸/大小）。"""
    _mutagen()
    name = os.path.basename(path)
    out = {"path": path, "name": name, "ok": False, "error": None,
           "tags": {k: "" for k, _ in FIELDS}, "cover": None, "tech": _tech(path)}
    if not os.path.isfile(path):
        out["error"] = "文件不存在"
        return out
    ext = os.path.splitext(path)[1].lower()
    try:
        cover_data = None
        if ext in (".mp3", ".wav", ".aiff", ".aif"):
            f, tag, _container = _id3_tag_for(path)
            if tag is not None:
                tags, cover_data, meta = _read_id3(tag)
                out["tech"]["id3"] = meta.get("id3_version")
            else:
                tags = {}
        elif ext == ".flac":
            from mutagen.flac import FLAC

            f = FLAC(path)
            tags = {k: _tag_strings(f.get(key)) for k, key in VORBIS_MAP.items()}
            cover_data = None
            for pic in f.pictures:
                if pic.type == 3 or cover_data is None:
                    cover_data = pic.data
                    if pic.type == 3:
                        break
            out["tech"]["format"] = "FLAC"
        elif ext in (".m4a", ".mp4", ".aac"):
            tags, cover_data, _ = _read_mp4(path)
        elif ext in (".ogg", ".opus"):
            tags, cover_data, _ = _read_vorbis(path)
        else:
            tags = {}
            out["error"] = "这个格式暂不支持编辑资料"
        out["tags"] = {**out["tags"], **{k: v for k, v in tags.items() if k in out["tags"]}}
        # 只写 RIFF LIST-INFO 的 WAV（录音 / 剪辑软件常见）也要读出来
        if ext == ".wav" and not any(out["tags"].values()):
            info_tags = _read_riff_info(path)
            if info_tags:
                out["tags"].update({k: v for k, v in info_tags.items() if k in out["tags"]})
                out["tech"]["info_chunk"] = True
        # 还是没有？再试 APEv2（Mp3tag 常把资料写在这里，而 ID3 是空的）
        if not any(out["tags"].values()):
            ape_tags, ape_cover = _read_ape(path)
            if ape_tags:
                out["tags"].update({k: v for k, v in ape_tags.items() if k in out["tags"]})
                out["tech"]["ape"] = True
            if ape_cover and not cover_data:
                cover_data = ape_cover
        if cover_data:
            w, h = image_size(cover_data) or (0, 0)
            out["cover"] = {"mime": image_mime(cover_data), "size": len(cover_data),
                            "width": w, "height": h}
        out["ok"] = True
    except Exception as e:
        out["error"] = f"读取失败：{e}"
    return out


def cover_bytes(path: str) -> tuple[bytes, str] | None:
    """取出封面原图字节（给界面显示缩略图用）。"""
    r = read_cover_raw(path)
    return r


def read_cover_raw(path: str) -> tuple[bytes, str] | None:
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in (".mp3", ".wav", ".aiff", ".aif"):
            _f, tag, _container = _id3_tag_for(path)
            if tag is None:
                _t, ape = _read_ape(path)
                return (ape, image_mime(ape)) if ape else None
            apics = [t for t in tag.values() if t.FrameID == "APIC"]
            if not apics:
                _t, ape = _read_ape(path)
                return (ape, image_mime(ape)) if ape else None
            apics.sort(key=lambda t: 0 if getattr(t, "type", 0) == 3 else 1)
            a = apics[0]
            return a.data, (getattr(a, "mime", None) or image_mime(a.data))
        if ext == ".flac":
            from mutagen.flac import FLAC

            f = FLAC(path)
            pics = sorted(f.pictures, key=lambda p: 0 if p.type == 3 else 1)
            if pics:
                return pics[0].data, (pics[0].mime or image_mime(pics[0].data))
            return None
        if ext in (".m4a", ".mp4", ".aac"):
            from mutagen.mp4 import MP4

            t = MP4(path).tags or {}
            covr = t.get("covr")
            if covr:
                data = bytes(covr[0])
                return data, image_mime(data)
            return None
        if ext in (".ogg", ".opus"):
            _tags, data, _meta = _read_vorbis(path)
            if data:
                return data, image_mime(data)
    except Exception:
        return None
    return None


# ---------------------------------------------------------------- 写

def _clean(v: str | None) -> str:
    return (v or "").strip()


def write_text_frame(path: str, desc: str, text: str) -> dict:
    """往 MP3 / WAV / AIFF 写一个自定义 TXXX 文本帧（供导出留痕用）。"""
    if not os.path.isfile(path):
        return {"ok": False, "error": "文件不存在"}
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".mp3", ".wav", ".aiff", ".aif"):
        return {"ok": False, "error": "该格式不支持自定义帧"}
    try:
        _mutagen()
        from mutagen.id3 import TXXX

        f, tag, container = _id3_tag_for(path)
        tag.delall("TXXX:" + desc)
        tag.add(TXXX(encoding=3, desc=desc, text=[text]))
        if container:
            f.save()
        else:
            f.tags = tag
            f.save(v2_version=4)
        return {"ok": True, "field": "TXXX:" + desc}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def read_text_frame(path: str, desc: str) -> str:
    """读出刚才写的自定义帧（验签工具 / 页面展示用）。"""
    try:
        _mutagen()
        from mutagen import File as MFile

        f = MFile(path)
        tag = getattr(f, "tags", None)
        if tag is None:
            return ""
        frame = tag.get("TXXX:" + desc)
        if frame is None:
            return ""
        txt = getattr(frame, "text", None)
        return str(txt[0]) if txt else ""
    except Exception:
        return ""


def stamp(path: str, tool: str = "StemLab", ver: str = "1.0") -> dict:
    """导出留痕：往文件里写一个「用哪个工具导出」的软标识（不可听、不影响音质）。

    - MP3 / WAV / AIFF：ID3 的 TXXX(desc="StemLab")，Mp3tag / foobar / 平台后台能看到
    - FLAC / OGG：VORBIS 的 STEMLAB 字段
    - M4A：©too（编码工具）字段
    不写任何隐藏水印、不碰音频数据；失败不影响导出结果。
    """
    ext = os.path.splitext(path)[1].lower()
    if not os.path.isfile(path):
        return {"ok": False, "error": "文件不存在"}
    text = f"{tool} {ver} · 导出于 {time.strftime('%Y-%m-%d %H:%M')}"
    try:
        _mutagen()
        if ext in (".mp3", ".wav", ".aiff", ".aif"):
            from mutagen.id3 import TXXX

            f, tag, container = _id3_tag_for(path)
            tag.delall("TXXX:StemLab")
            tag.add(TXXX(encoding=3, desc=tool, text=[text]))
            if container:
                f.save()
            else:
                f.tags = tag
                f.save(v2_version=4)
            return {"ok": True, "field": "TXXX:" + tool, "text": text}
        if ext in (".flac", ".ogg", ".oga"):
            from mutagen import File as MFile

            f = MFile(path)
            f["STEMLAB"] = text
            f.save()
            return {"ok": True, "field": "STEMLAB", "text": text}
        if ext in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4

            f = MP4(path)
            f["©too"] = [text]
            f.save()
            return {"ok": True, "field": "©too", "text": text}
    except Exception as e:  # 留痕失败不能影响导出
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "该格式暂不支持留痕"}


def write(path: str, tags: dict[str, str], cover: bytes | None = None,
          cover_action: str = "keep") -> dict:
    """只写传入的字段。cover_action: keep / set / remove。"""
    _mutagen()
    ext = os.path.splitext(path)[1].lower()
    if not os.path.isfile(path):
        return {"ok": False, "error": "文件不存在"}
    tags = {k: _clean(v) for k, v in (tags or {}).items() if k in FIELD_LABEL}
    try:
        if ext in (".mp3", ".wav", ".aiff", ".aif"):
            _write_id3(path, tags, cover, cover_action)
        elif ext == ".flac":
            _write_flac(path, tags, cover, cover_action)
        elif ext in (".m4a", ".mp4", ".aac"):
            _write_mp4(path, tags, cover, cover_action)
        elif ext in (".ogg", ".opus"):
            _write_vorbis(path, tags, cover, cover_action)
        else:
            return {"ok": False, "error": f"{ext} 暂不支持写入资料"}
    except Exception as e:
        return {"ok": False, "error": f"写入失败：{e}"}
    return {"ok": True}


def _id3_tag_for(path: str):
    """拿到（或建好）某个容器的 ID3 标签对象。

    WAV / AIFF 必须走 add_tags() 再改 f.tags，直接赋一个裸 ID3 会让 mutagen
    把 ID3 块写到文件开头，把 RIFF 头撞坏（整个 wav 就废了）。
    """
    ext = os.path.splitext(path)[1].lower()
    if ext == ".wav":
        from mutagen.wave import WAVE

        f = WAVE(path)
        container = True
    elif ext in (".aiff", ".aif"):
        from mutagen.aiff import AIFF

        f = AIFF(path)
        container = True
    else:
        from mutagen import File as MFile

        f = MFile(path)
        container = False
    tag = getattr(f, "tags", None)
    if container and tag is None:
        f.add_tags()
        tag = f.tags
    if tag is None or tag.__class__.__name__ not in ("ID3", "_WaveID3", "_IFFID3"):
        from mutagen.id3 import ID3

        tag = ID3()
        if not container:
            f.tags = tag
    return f, tag, container


def _write_id3(path: str, tags: dict, cover: bytes | None, cover_action: str):
    from mutagen.id3 import (APIC, COMM, ID3, TALB, TCOM, TCON, TDRC, TIT2, TPE1,
                             TPE2, TPOS, TRCK, TYER)

    f, tag, container = _id3_tag_for(path)
    v23 = getattr(tag, "version", (2, 4, 0))[1] == 3

    for key, frame_id in ID3_MAP.items():
        if key not in tags:
            continue
        val = tags[key]
        if not val:
            tag.delall(frame_id)
            if key == "year":
                tag.delall("TYER")
                tag.delall("TDAT")
            continue
        if key == "year" and v23:
            tag.delall("TDAT")
            tag.delall("TDRC")
            tag.setall("TYER", [TYER(encoding=3, text=val)])
            continue
        cls = {"TIT2": TIT2, "TPE1": TPE1, "TALB": TALB, "TPE2": TPE2, "TCOM": TCOM,
               "TRCK": TRCK, "TPOS": TPOS, "TCON": TCON, "TDRC": TDRC}[frame_id]
        tag.setall(frame_id, [cls(encoding=3, text=val)])

    if "comment" in tags:
        tag.delall("COMM")
        if tags["comment"]:
            tag.add(COMM(encoding=3, lang="eng", desc="", text=tags["comment"]))

    if cover_action == "remove":
        tag.delall("APIC")
    elif cover_action == "set" and cover:
        tag.delall("APIC")
        tag.add(APIC(encoding=3, mime=image_mime(cover), type=3, desc="Front Cover", data=cover))

    if container:
        f.save()
        return
    f.tags = tag
    if v23:
        try:
            tag.update_to_v23()
        except Exception:
            pass
        f.save(v2_version=3)
    else:
        f.save(v2_version=4)


def _write_flac(path: str, tags: dict, cover: bytes | None, cover_action: str):
    from mutagen.flac import FLAC, Picture

    f = FLAC(path)
    for key, vkey in VORBIS_MAP.items():
        if key not in tags:
            continue
        if tags[key]:
            f[vkey] = tags[key]
        elif vkey in f:
            del f[vkey]
    if cover_action == "remove":
        f.clear_pictures()
    elif cover_action == "set" and cover:
        f.clear_pictures()
        pic = Picture()
        pic.type = 3
        pic.mime = image_mime(cover)
        pic.desc = "Front Cover"
        w, h = image_size(cover) or (0, 0)
        pic.width, pic.height = w, h
        pic.depth = 24
        pic.data = cover
        f.add_picture(pic)
    f.save()


def _write_mp4(path: str, tags: dict, cover: bytes | None, cover_action: str):
    from mutagen.mp4 import MP4, MP4Cover

    f = MP4(path)
    if f.tags is None:
        f.add_tags()
    for key, mkey in MP4_MAP.items():
        if key not in tags:
            continue
        if tags[key]:
            f.tags[mkey] = [tags[key]]
        elif mkey in f.tags:
            del f.tags[mkey]
    for key, mkey in (("track", "trkn"), ("disc", "disk")):
        if key not in tags:
            continue
        val = tags[key]
        if not val:
            if mkey in f.tags:
                del f.tags[mkey]
            continue
        num, _, total = val.replace("／", "/").partition("/")
        pair = (int(num or 0), int(total or 0))
        f.tags[mkey] = [pair]
    if cover_action == "remove":
        if "covr" in f.tags:
            del f.tags["covr"]
    elif cover_action == "set" and cover:
        fmt = MP4Cover.FORMAT_PNG if cover[:8] == b"\x89PNG\r\n\x1a\n" else MP4Cover.FORMAT_JPEG
        f.tags["covr"] = [MP4Cover(cover, imageformat=fmt)]
    f.save()


def _write_vorbis(path: str, tags: dict, cover: bytes | None, cover_action: str):
    from mutagen.flac import Picture
    from mutagen.oggvorbis import OggVorbis

    f = OggVorbis(path)
    for key, vkey in VORBIS_MAP.items():
        if key not in tags:
            continue
        if tags[key]:
            f[vkey] = tags[key]
        elif vkey in f:
            del f[vkey]
    if cover_action == "remove":
        for k in ("metadata_block_picture", "coverart", "coverartmime"):
            if k in f:
                del f[k]
    elif cover_action == "set" and cover:
        pic = Picture()
        pic.type = 3
        pic.mime = image_mime(cover)
        pic.desc = "Front Cover"
        w, h = image_size(cover) or (0, 0)
        pic.width, pic.height, pic.depth = w, h, 24
        pic.data = cover
        f["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
    f.save()


# ---------------------------------------------------------------- 扫描

def scan(folder: str, recursive: bool = True, limit: int = 3000) -> dict:
    """扫一个目录里的音频文件（默认递归）。"""
    if not os.path.isdir(folder):
        return {"ok": False, "error": "目录不存在", "files": []}
    files = []
    walker = os.walk(folder) if recursive else [(folder, [], os.listdir(folder))]
    for root, _dirs, names in walker:
        for n in sorted(names):
            if os.path.splitext(n)[1].lower() in AUDIO_EXT:
                files.append(os.path.join(root, n))
            if len(files) >= limit:
                break
        if len(files) >= limit:
            break
    return {"ok": True, "dir": folder, "files": files, "truncated": len(files) >= limit}

# ---------------------------------------------------------------- 内存读取 / RIFF INFO
RIFF_INFO_MAP = {
    "INAM": "title", "IART": "artist", "IPRD": "album", "ICRD": "year",
    "IGNR": "genre", "ICMT": "comment", "ICOP": "comment", "ISBJ": None,
}


def _read_riff_info(path: str) -> dict:
    """读 WAV 的 RIFF LIST-INFO 块。

    很多录音 / 剪辑 / 宿主软件只写 INFO，不写 ID3 —— 只读 ID3 会显示「没有标签」，
    这里补上，顺序是：先 INFO 拿到的字段，ID3 里有的再覆盖。
    """
    out: dict[str, str] = {}
    try:
        size_total = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(12)
            if len(head) < 12 or head[:4] not in (b"RIFF", b"RF64"):
                return out
            pos = 12
            while pos + 8 <= min(int.from_bytes(head[4:8], "little") + 8, size_total):
                f.seek(pos)
                cid = f.read(4)
                if len(cid) < 4:
                    break
                csize = int.from_bytes(f.read(4), "little")
                if cid == b"LIST":
                    if f.read(4) == b"INFO":
                        end = pos + 8 + csize
                        cur = pos + 12
                        while cur + 8 <= end:
                            f.seek(cur)
                            sid = f.read(4)
                            if len(sid) < 4:
                                break
                            ssize = int.from_bytes(f.read(4), "little")
                            raw = f.read(ssize)
                            key = RIFF_INFO_MAP.get(sid.decode("latin-1", "replace"))
                            if key:
                                val = raw.split(b"\x00")[0]
                                text = ""
                                for enc in ("utf-8", "gbk", "latin-1"):
                                    try:
                                        text = val.decode(enc)
                                        break
                                    except UnicodeDecodeError:
                                        continue
                                text = text.strip()
                                if text:
                                    out.setdefault(key, text)
                            cur += 8 + ssize + (ssize & 1)
                pos += 8 + csize + (csize & 1)
    except Exception:
        return out
    return out


def read_bytes(data: bytes, filename: str) -> dict:
    """从内存字节读标签与封面（导入 mp3/flac/m4a 时把源文件资料带过来用）。"""
    import tempfile

    ext = os.path.splitext(filename)[1].lower() or ".bin"
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(suffix=ext)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        info = read(tmp)
        raw = read_cover_raw(tmp)
    except Exception:
        return {"tags": {}, "cover": None}
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    tags = {k: v for k, v in (info.get("tags") or {}).items() if v}
    return {"tags": tags, "cover": raw[0] if raw else None}

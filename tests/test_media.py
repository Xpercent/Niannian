import os
from pathlib import Path

from niannian.ids import account_scope
from niannian.media import (hash_from_blob, pick_tier, safe_media_path,
                            tier_rank)


def test_hash_from_blob_takes_packed_info_not_xml():
    packed = b'\x08\x05\x10D\x1a"" 3d11d910dfa03787d8b96a2964079fd2X\x00'
    assert hash_from_blob(packed) == "3d11d910dfa03787d8b96a2964079fd2"
    assert hash_from_blob(b"\x08D\x10\x05X\x00") == ""
    assert hash_from_blob(None) == ""


def test_pick_tier_prefers_original_and_drops_empty_shell():
    assert pick_tier({}) is None
    assert pick_tier({"thumb": ("/p/_t.dat", 5000)}) == ("thumb", "/p/_t.dat")
    assert pick_tier({"mid": ("/p/m.dat", 40000), "thumb": ("/p/t.dat", 5000)})[0] == "mid"
    assert pick_tier({"original": ("/p/h.dat", 900), "mid": ("/p/m.dat", 40000)})[0] == "mid"
    assert pick_tier({"original": ("/p/h.dat", 900000), "mid": ("/p/m.dat", 40000)})[0] == "original"


def test_tier_rank_orders_tiers_and_unknown_is_lowest():
    """重扫升级靠这个比高低：认不出的旧档位当最低，这样它一定会被新结果换掉。"""
    assert tier_rank("original") > tier_rank("mid") > tier_rank("thumb")
    assert tier_rank("thumb") > tier_rank("") and tier_rank(None) == 0


def test_safe_media_path_blocks_traversal_and_absolute(tmp_path):
    base = tmp_path / "media"
    (base / "abc123").mkdir(parents=True)
    (base / "abc123" / "pic.jpg").write_bytes(b"x")
    assert safe_media_path(base, "abc123/pic.jpg") == base / "abc123" / "pic.jpg"
    assert safe_media_path(base, "abc123\\pic.jpg") == base / "abc123" / "pic.jpg"
    for bad in ("", "/etc/passwd", "C:\\Windows\\a.jpg", "\\\\srv\\sh\\a.jpg",
                "abc123/../secret", "../../etc/passwd", "abc123/sub/pic.jpg",
                "abc123/missing.jpg"):
        assert safe_media_path(base, bad) is None, bad


def test_account_scope_names_the_media_directory():
    assert account_scope("wxid_me") == account_scope("wxid_me")
    assert len(account_scope("wxid_me")) == 16
    assert account_scope("wxid_me") != account_scope("wxid_you")


def test_image_store_writes_inside_its_directory(tmp_path, monkeypatch):
    """attach 只用上游的“定位 + 解密 + 落盘”，链接必须是媒体目录内的相对路径。"""
    from niannian.media import ImageStore

    class FakeMedia:
        def __init__(self):
            self._image_key = None

        def _derive_cfg_key(self):
            return ("k" * 32, 0x88)      # cfg 在手：钥匙免费，构造时即就绪

        def _load_persisted_key(self):
            return None

        def _persist_key(self, key):
            pass

        def _image_files(self, user, digest):
            return {"thumb": (f"/fake/{digest}_t.dat", 4096)}

        def decrypt_image(self, path):
            return b"\xff\xd8\xff\xe0" + b"0" * 40

        def _write_decrypted(self, data, stem, save_dir):
            os.makedirs(save_dir, exist_ok=True)
            out = Path(save_dir) / (stem + ".jpg")
            out.write_bytes(data)
            return str(out)

    store = ImageStore(FakeMedia(), tmp_path, "wxid_me")
    assert store.key_ready is True
    linked = store.attach("room@chatroom", "ab" * 16, "room@chatroom_123")
    assert linked["tier"] == "thumb" and linked["tier_label"] == "预览图"
    assert linked["local_file"].startswith(f"{account_scope('wxid_me')}/")
    assert (tmp_path / "data" / "wechat" / "media" / linked["local_file"]).is_file()
    assert store.resolve(linked["local_file"]) is not None
    assert store.attach("room@chatroom", "", "x") is None


class GuardedMedia:
    """上游替身：把"要钥匙"的三个入口都记下来，用来证明解密不会被顺手触发扫描。"""

    def __init__(self, cfg_key=None, persisted=None, scanned=None):
        self._image_key = None
        self.calls = []
        self._cfg_key = cfg_key
        self._persisted = persisted
        self._scanned = scanned

    def _derive_cfg_key(self):
        self.calls.append("derive")
        return self._cfg_key

    def _load_persisted_key(self):
        self.calls.append("persisted")
        return self._persisted

    def _scan_aes_key(self, monitor=False):
        self.calls.append(f"scan:{monitor}")
        return self._scanned

    def _persist_key(self, key):
        self.calls.append(f"persist:{key}")

    def _image_files(self, user, digest):
        return {"mid": (f"/fake/{digest}.dat", 4096)}

    def decrypt_image(self, path):
        self.calls.append("decrypt")
        return b"\xff\xd8\xff\xe0"

    def _write_decrypted(self, data, stem, save_dir):
        os.makedirs(save_dir, exist_ok=True)
        out = Path(save_dir) / (stem + ".jpg")
        out.write_bytes(data)
        return str(out)


def test_attach_refuses_without_key_and_never_reaches_the_scanner(tmp_path):
    """没钥匙就是不解密：上游那条"没钥匙就去扫内存"的路一条都不能走。

    这条闸门是转圈两分钟的根治点——网页请求线程也会调 attach，但绝不允许它
    连带触发进程内存扫描。
    """
    from niannian.media import ImageStore

    media = GuardedMedia()
    store = ImageStore(media, tmp_path, "wxid_me")
    assert store.key_ready is False
    assert store.attach("wxid_a", "ab" * 16, "wxid_a_1") is None
    assert "decrypt" not in media.calls and not any("scan" in c for c in media.calls)


def test_prepare_key_scans_once_without_monitor_and_persists(tmp_path):
    """补钥匙时扫内存只扫一次（monitor=False），扫到就落盘，之后不再扫。"""
    from niannian.media import ImageStore

    media = GuardedMedia(scanned="s" * 32)
    store = ImageStore(media, tmp_path, "wxid_me")
    assert store.prepare_key() is True
    assert "scan:False" in media.calls and "scan:True" not in media.calls
    assert "persist:" + "s" * 32 in media.calls
    assert media._image_key == "s" * 32
    assert store.attach("wxid_a", "ab" * 16, "wxid_a_1")["tier"] == "mid"
    assert store.prepare_key() is True                    # 已就绪，不再扫
    assert media.calls.count("scan:False") == 1


def test_prepare_key_keeps_the_gate_closed_when_nothing_is_found(tmp_path):
    """扫不到就照旧关着：宁可显示"本机暂无"，也不让请求线程去反复扫内存。"""
    from niannian.media import ImageStore

    media = GuardedMedia(scanned=None)
    store = ImageStore(media, tmp_path, "wxid_me")
    assert store.prepare_key() is False
    assert store.key_ready is False
    assert store.attach("wxid_a", "ab" * 16, "wxid_a_1") is None


def test_key_from_cache_avoids_any_scan(tmp_path):
    """上次扫到的钥匙落盘后，这一轮直接复用，一次内存都不扫。"""
    from niannian.media import ImageStore

    media = GuardedMedia(persisted="p" * 32)
    store = ImageStore(media, tmp_path, "wxid_me")
    assert store.key_ready is True
    assert not any("scan" in c for c in media.calls)
    assert media._image_key == "p" * 32


def test_cfg_derived_key_is_persisted_for_next_time(tmp_path):
    """cfg 现派的钥匙要落盘：下次服务在微信没开时启动，也能直接解图，不用再等。

    微信重启后这把钥匙会变，所以取用缓存时上游自己会校验，过期缓存不会将错就错。
    """
    from niannian.media import ImageStore

    media = GuardedMedia(cfg_key=("c" * 32, 0x88))
    store = ImageStore(media, tmp_path, "wxid_me")
    assert store.key_ready is True
    assert "persist:" + "c" * 32 in media.calls
    assert not any("scan" in c for c in media.calls)

    cached = GuardedMedia(persisted="c" * 32)
    assert ImageStore(cached, tmp_path, "wxid_me").key_ready is True
    assert not any(c.startswith("persist:") for c in cached.calls)   # 本就是缓存来的


def test_discard_removes_the_replaced_copy_and_nothing_else(tmp_path):
    """升级换链接时要删掉替下来的那份，媒体目录里不堆孤儿；越界链接一律不碰。"""
    from niannian.media import ImageStore

    store = ImageStore(GuardedMedia(cfg_key=("k" * 32, 0x88)), tmp_path, "wxid_me")
    linked = store.attach("wxid_a", "ab" * 16, "wxid_a_1")
    path = store.resolve(linked["local_file"])
    assert path.is_file()
    store.discard("../etc/passwd")        # 越界：静略过，不报错
    store.discard("")
    assert path.is_file()
    store.discard(linked["local_file"])
    assert not path.exists()


def test_hevc_to_jpg_tells_ffmpeg_the_stream_format(monkeypatch):
    """兜底转码必须显式给 ``-f hevc``：裸流没有容器头，ffmpeg 自动探测会直接报错。

    不真跑 ffmpeg，只验我们拼出来的命令，以及"产物不是 FF D8 FF 就当没转出来"——
    坏字节一旦落盘，气泡上又是一个破图。
    """
    import niannian.media as media_mod

    calls = []

    class Done:
        def __init__(self, code=0):
            self.returncode = code

    def write_jpg(argv, **kwargs):
        calls.append(argv)
        Path(argv[-1]).write_bytes(b"\xff\xd8\xff\xe0fake")
        return Done()

    monkeypatch.setattr(media_mod.subprocess, "run", write_jpg)
    got = media_mod.hevc_to_jpg(b"\x00\x00\x00\x01hevc", "ffmpeg")
    assert got == b"\xff\xd8\xff\xe0fake"
    assert calls[0][calls[0].index("-f") + 1] == "hevc"

    def write_junk(argv, **kwargs):
        Path(argv[-1]).write_bytes(b"not a jpeg")
        return Done()

    monkeypatch.setattr(media_mod.subprocess, "run", write_junk)
    assert media_mod.hevc_to_jpg(b"\x00", "ffmpeg") is None

    def fail(argv, **kwargs):
        return Done(1)

    monkeypatch.setattr(media_mod.subprocess, "run", fail)
    assert media_mod.hevc_to_jpg(b"\x00", "ffmpeg") is None


def test_wxgf_override_only_steps_in_when_upstream_gives_up(monkeypatch):
    """先让上游自己转：它哪天修好这段，我们的兜底就该自动不再触发。"""
    import sys
    import niannian.media as media_mod
    from pathlib import Path as P

    root = P(__file__).resolve().parent.parent
    if str(root / "wechatauto-replica") not in sys.path:
        sys.path.insert(0, str(root / "wechatauto-replica"))
    from wechatauto.media import MediaDownloader

    monkeypatch.setattr(MediaDownloader, "_wxgf_to_jpg",
                        lambda self, data: b"upstream-jpg")
    monkeypatch.setattr(media_mod, "hevc_to_jpg", lambda *a: (_ for _ in ()).throw(
        AssertionError("上游已经转成功，不该再跑兜底")))
    downloader = media_mod.build_downloader(object())
    assert downloader._wxgf_to_jpg(b"wxgf") == b"upstream-jpg"

    monkeypatch.setattr(MediaDownloader, "_wxgf_to_jpg", lambda self, data: None)
    monkeypatch.setattr(MediaDownloader, "_ffmpeg_exe", staticmethod(lambda: "ffmpeg"))
    monkeypatch.setattr(MediaDownloader, "_extract_hevc",
                        lambda self, data: b"hevc-stream")
    seen = []
    monkeypatch.setattr(media_mod, "hevc_to_jpg",
                        lambda hevc, exe: seen.append((hevc, exe)) or b"ours")
    assert downloader._wxgf_to_jpg(b"wxgf") == b"ours"
    assert seen == [(b"hevc-stream", "ffmpeg")]


def test_v2_image_uses_digest_and_does_not_scan_on_key_mismatch(tmp_path, monkeypatch):
    """新版摘要能解带 XOR 尾部的图片；另一把钥匙加密的图片不能触发扫描。"""
    from hashlib import md5
    from struct import pack
    from types import SimpleNamespace

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from niannian.media import ImageStore, build_downloader

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "wechatauto-replica"))
    from wechatauto.media import MediaDownloader, V2_MAGIC

    user = "wxid_other"
    attach = tmp_path / "msg" / "attach" / md5(user.encode()).hexdigest() / "2026-01" / "Img"
    attach.mkdir(parents=True)
    wx = SimpleNamespace(account="wxid_me", wxid="wxid_me", account_dir=str(tmp_path),
                         workdir=str(tmp_path), cfg_dword=77, image_digest="ab" * 16)
    head, tail = b"\xff\xd8\xffimage", b"\xff\xd9"

    def write_image(name, key):
        padding = bytes([16 - len(head)]) * (16 - len(head))
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        (attach / f"{name}.dat").write_bytes(
            V2_MAGIC + pack("<LLB", len(head), len(tail), 0)
            + enc.update(head + padding) + enc.finalize()
            + bytes(b ^ wx.cfg_dword for b in tail))

    scans = []

    def scan(self, monitor=False, **kwargs):
        scans.append(monitor)
        return None

    monkeypatch.setattr(MediaDownloader, "_scan_aes_key", scan)
    first, second = "1" * 32, "2" * 32
    write_image(first, wx.image_digest[:16].encode())
    store = ImageStore(build_downloader(wx), tmp_path, wx.wxid)
    linked = store.attach(user, first, "first")
    assert store.resolve(linked["local_file"]).read_bytes() == head + tail

    write_image(second, b"x" * 16)
    assert store.attach(user, second, "second") is None
    assert store.key_ready is True          # 单张图片验钥失败不废弃账号级钥匙
    assert scans == []                      # 解图本身不进入扫描

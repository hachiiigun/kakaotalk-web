"""Unit tests for SQLCipher 4 + WAL decryption, SSRF guard, and auth helpers."""
from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import hmac
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

WEBUI_DIR = Path(__file__).resolve().parent
if str(WEBUI_DIR) not in sys.path:
    sys.path.insert(0, str(WEBUI_DIR))

from crypto_db import PAGE_SIZE, RESERVE_SIZE, decrypt_bytes_with_wal, derive_hmac_key, verify_sqlcipher4_key
from kakao_store import (
    _KAKAO_WEBP_XOR_PAD,
    KakaoStore,
    build_watermark_index,
    count_unread_fast,
    decrypt_kakao_webp,
    emoticon_play_filename_from_path,
    emoticon_png_filename_from_path,
    format_last_preview,
    is_plain_webp,
)
from server import (
    is_allowed_proxy_url,
    is_valid_emoticon_asset,
    sanitize_filename,
    sign_session,
    verify_password,
    verify_session,
)


def _aes256_cbc_encrypt(key: bytes, iv: bytes, pt: bytes) -> bytes:
    lib = ctypes.CDLL(ctypes.util.find_library("crypto") or "libcrypto.so.3")
    ctx_new = lib.EVP_CIPHER_CTX_new
    ctx_new.restype = ctypes.c_void_p
    ctx_free = lib.EVP_CIPHER_CTX_free
    ctx_free.argtypes = [ctypes.c_void_p]
    evp = lib.EVP_aes_256_cbc
    evp.restype = ctypes.c_void_p
    enc_init = lib.EVP_EncryptInit_ex
    enc_init.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    set_pad = lib.EVP_CIPHER_CTX_set_padding
    set_pad.argtypes = [ctypes.c_void_p, ctypes.c_int]
    enc_upd = lib.EVP_EncryptUpdate
    enc_upd.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]
    enc_fin = lib.EVP_EncryptFinal_ex
    enc_fin.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]

    ctx = ctx_new()
    try:
        enc_init(ctx, evp(), None, key, iv)
        set_pad(ctx, 0)
        out = (ctypes.c_ubyte * (len(pt) + 16))()
        ol = ctypes.c_int(0)
        fl = ctypes.c_int(0)
        enc_upd(ctx, ctypes.byref(out), ctypes.byref(ol), pt, len(pt))
        enc_fin(ctx, ctypes.c_void_p(ctypes.addressof(out) + ol.value), ctypes.byref(fl))
        return bytes(out[: ol.value + fl.value])
    finally:
        ctx_free(ctx)


def _encrypt_page(plain: bytes, pgno: int, enc_key: bytes, db_salt: bytes) -> bytes:
    assert len(plain) == PAGE_SIZE
    hk = derive_hmac_key(enc_key, db_salt)
    iv = hashlib.sha256(db_salt + pgno.to_bytes(4, "little")).digest()[:16]
    pt = plain[16 : PAGE_SIZE - RESERVE_SIZE] if pgno == 1 else plain[: PAGE_SIZE - RESERVE_SIZE]
    ct = _aes256_cbc_encrypt(enc_key, iv, pt)
    mac = hmac.new(hk, ct + iv + pgno.to_bytes(4, "little"), hashlib.sha512).digest()
    prefix = db_salt if pgno == 1 else b""
    return prefix + ct + iv + mac


def _make_sqlite_with_reserve(sql_stmts: list[str]) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        p = tf.name
    try:
        conn = sqlite3.connect(p)
        conn.execute(f"PRAGMA page_size = {PAGE_SIZE}")
        for st in sql_stmts:
            conn.execute(st)
        conn.commit()
        conn.close()
        raw = bytearray(Path(p).read_bytes())
        # Shift B-tree page cell content left by RESERVE_SIZE so SQLite reserves 80 trailing bytes per page
        raw[20] = RESERVE_SIZE
        n_pages = len(raw) // PAGE_SIZE
        for i in range(n_pages):
            pg = i * PAGE_SIZE
            hdr = 100 if i == 0 else 0
            n_cells = int.from_bytes(raw[pg + hdr + 3 : pg + hdr + 5], "big")
            cell_start = int.from_bytes(raw[pg + hdr + 5 : pg + hdr + 7], "big") or 65536
            if n_cells > 0 and cell_start <= PAGE_SIZE:
                content = bytes(raw[pg + cell_start : pg + PAGE_SIZE])
                new_start = cell_start - RESERVE_SIZE
                raw[pg + new_start : pg + PAGE_SIZE - RESERVE_SIZE] = content
                raw[pg + hdr + 5 : pg + hdr + 7] = new_start.to_bytes(2, "big")
                for c in range(n_cells):
                    cp = pg + hdr + 8 + 2 * c
                    old_off = int.from_bytes(raw[cp : cp + 2], "big")
                    raw[cp : cp + 2] = (old_off - RESERVE_SIZE).to_bytes(2, "big")
            raw[pg + PAGE_SIZE - RESERVE_SIZE : pg + PAGE_SIZE] = b"\x00" * RESERVE_SIZE
        return bytes(raw)
    finally:
        try:
            os.unlink(p)
        except OSError:
            pass


class TestCryptoAndWal(unittest.TestCase):
    def test_roundtrip_sqlcipher4_and_wal_overlay(self) -> None:
        key = os.urandom(32)
        db_salt = os.urandom(16)
        base_plain = _make_sqlite_with_reserve([
            "CREATE TABLE t(id INTEGER PRIMARY KEY, msg TEXT)",
            "INSERT INTO t VALUES(1, 'hello baseline')",
        ])
        new_plain = _make_sqlite_with_reserve([
            "CREATE TABLE t(id INTEGER PRIMARY KEY, msg TEXT)",
            "INSERT INTO t VALUES(1, 'hello baseline')",
            "INSERT INTO t VALUES(2, 'from wal frame')",
        ])

        enc_base = b"".join(
            _encrypt_page(base_plain[i * PAGE_SIZE : (i + 1) * PAGE_SIZE], i + 1, key, db_salt)
            for i in range(len(base_plain) // PAGE_SIZE)
        )
        self.assertTrue(verify_sqlcipher4_key(enc_base[:PAGE_SIZE], key))
        self.assertFalse(verify_sqlcipher4_key(enc_base[:PAGE_SIZE], os.urandom(32)))

        # Build WAL containing all pages from new_plain with commit on final frame
        wsalt = os.urandom(8)
        wal = bytearray()
        wal.extend((0x377F0682).to_bytes(4, "big"))
        wal.extend((3007000).to_bytes(4, "big"))
        wal.extend(PAGE_SIZE.to_bytes(4, "big"))
        wal.extend((0).to_bytes(4, "big"))
        wal.extend(wsalt)
        wal.extend(b"\x00" * 8)
        n_new = len(new_plain) // PAGE_SIZE
        for i in range(n_new):
            pgno = i + 1
            commit = n_new if pgno == n_new else 0
            wal.extend(pgno.to_bytes(4, "big"))
            wal.extend(commit.to_bytes(4, "big"))
            wal.extend(wsalt)
            wal.extend(b"\x00" * 8)
            wal.extend(_encrypt_page(new_plain[i * PAGE_SIZE : (i + 1) * PAGE_SIZE], pgno, key, db_salt))

        dec_bytes, applied = decrypt_bytes_with_wal(enc_base, bytes(wal), key)
        self.assertEqual(applied, n_new)

        conn = sqlite3.connect(":memory:")
        conn.deserialize(dec_bytes)
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        rows = conn.execute("SELECT id, msg FROM t ORDER BY id").fetchall()
        self.assertEqual(rows, [(1, "hello baseline"), (2, "from wal frame")])
        conn.close()


class TestSecurityAndHelpers(unittest.TestCase):
    def test_ssrf_allowlist(self) -> None:
        self.assertTrue(is_allowed_proxy_url("https://k.kakaocdn.net/dn/abc.jpg", resolve_dns=False)[0])
        self.assertTrue(is_allowed_proxy_url("https://talk.kakaocdn.net/dna/123", resolve_dns=False)[0])
        self.assertTrue(is_allowed_proxy_url("https://t1.daumcdn.net/msg/1.png", resolve_dns=False)[0])
        self.assertFalse(is_allowed_proxy_url("http://k.kakaocdn.net/a.jpg", resolve_dns=False)[0])
        self.assertFalse(is_allowed_proxy_url("https://127.0.0.1/a.jpg", resolve_dns=False)[0])
        self.assertFalse(is_allowed_proxy_url("https://kakao.com.evil.com/a.jpg", resolve_dns=False)[0])
        self.assertFalse(is_allowed_proxy_url("https://user:pass@k.kakaocdn.net/a.jpg", resolve_dns=False)[0])
        self.assertFalse(is_allowed_proxy_url("https://k.kakaocdn.net:8443/a.jpg", resolve_dns=False)[0])

    def test_auth_and_session(self) -> None:
        secret = b"0" * 32
        tok = sign_session(secret, now=1000)
        self.assertTrue(verify_session(tok, secret, now=1005))
        self.assertFalse(verify_session(tok + "x", secret, now=1005))
        self.assertFalse(verify_session(tok, secret, now=1000 + 31 * 86400))
        self.assertTrue(verify_password("secret-pw", "secret-pw"))
        self.assertFalse(verify_password("wrong", "secret-pw"))

    def test_sanitize_filename_and_preview(self) -> None:
        self.assertEqual(sanitize_filename("../../etc/passwd"), "passwd")
        self.assertEqual(sanitize_filename("C:\\Users\\test\\사진.png"), "사진.png")
        self.assertEqual(format_last_preview(18, "", '{"name":"report.pdf"}'), "[파일] report.pdf")
        self.assertEqual(format_last_preview(2, "사진", ""), "[사진]")


class TestEmoticonHelpers(unittest.TestCase):
    def test_emoticon_path_normalization(self) -> None:
        self.assertEqual(
            emoticon_png_filename_from_path("4419790.emot_006.webp"),
            ("4419790", "4419790.thum_006.png"),
        )
        self.assertEqual(
            emoticon_png_filename_from_path("dw/2212560.emot_001.png", prefer_static_full=True),
            ("2212560", "2212560.emot_001.png"),
        )
        self.assertEqual(
            emoticon_png_filename_from_path("dw/1400100.emoji_001.webp", prefer_static_full=True),
            ("1400100", "1400100.thum_001.png"),
        )
        self.assertIsNone(emoticon_png_filename_from_path("../evil.png"))

    def test_emoticon_asset_validation(self) -> None:
        self.assertTrue(is_valid_emoticon_asset("4419790", "4419790.thum_001.png"))
        self.assertTrue(is_valid_emoticon_asset("4419790", "4419790.emot_001.webp"))
        self.assertFalse(is_valid_emoticon_asset("4419790", "4419790.emot_001.gif"))
        self.assertFalse(is_valid_emoticon_asset("../123", "a.png"))
        self.assertFalse(is_valid_emoticon_asset("4419790", "../a.png"))
        self.assertFalse(is_valid_emoticon_asset("4419790", "../a.webp"))

    def test_emoticon_play_path_and_webp_decrypt(self) -> None:
        self.assertEqual(
            emoticon_play_filename_from_path("dw/4419790.emot_006.webp"),
            ("4419790", "4419790.emot_006.webp"),
        )
        self.assertEqual(
            emoticon_play_filename_from_path("dw/1400100.emoji_001.webp"),
            ("1400100", "1400100.emoji_001.webp"),
        )
        self.assertIsNone(emoticon_play_filename_from_path("../evil.webp"))
        self.assertEqual(_KAKAO_WEBP_XOR_PAD[:16].hex(), "e7ad425b16f1811966423c44678d44b8")

        plain = b"RIFF" + (152).to_bytes(4, "little") + b"WEBPVP8X" + (b"\x11\x22\x33\x44" * 36)
        self.assertEqual(len(plain), 160)
        obfuscated = bytes(a ^ b for a, b in zip(plain[:128], _KAKAO_WEBP_XOR_PAD)) + plain[128:]
        self.assertFalse(is_plain_webp(obfuscated))
        self.assertEqual(decrypt_kakao_webp(obfuscated), plain)
        self.assertEqual(decrypt_kakao_webp(plain), plain)


class TestWindowedMessages(unittest.TestCase):
    def test_unread_watermark_bisect_equivalence(self) -> None:
        self.assertEqual(count_unread_fast([], {}, "u1", 100), 0)
        wms = [("u1", 50), ("u2", 80), ("u3", 100), ("u4", 120), ("u2", 90)]
        sorted_wms, wm_by_uid = build_watermark_index(wms)
        deduped = list(wm_by_uid.items())
        for sender in ("u1", "u2", "u3", "u999"):
            for lid in (10, 50, 80, 90, 95, 100, 120, 200):
                expected = sum(1 for m_uid, wm in deduped if m_uid != sender and wm < lid)
                self.assertEqual(count_unread_fast(sorted_wms, wm_by_uid, sender, lid), expected)

        big_wms = [(f"u{i}", i * 10) for i in range(1000)]
        big_sorted, big_map = build_watermark_index(big_wms)
        expected_big = sum(1 for m_uid, wm in big_wms if m_uid != "u42" and wm < 5000)
        self.assertEqual(count_unread_fast(big_sorted, big_map, "u42", 5000), expected_big)

    def test_windowed_messages_pagination_and_reply(self) -> None:
        key = os.urandom(32)
        db_salt = os.urandom(16)
        stmts = [
            "CREATE TABLE chatLogs ("
            "logId UNSIGNED BIG INT primary key, authorId UNSIGNED BIG INT, type INTEGER, "
            "clientMsgId UNSIGNED BIG INT, sendAt INTEGER, message TEXT, attachement TEXT, "
            "deleted INTEGER DEFAULT 0, threadId UNSIGNED BIG INT DEFAULT 0)"
        ]
        # 25 messages: logIds 101..125, plus an ignored type=0 row at 126, plus reply at 125 referencing 110
        stmts.append("INSERT INTO chatLogs VALUES(126, 1, 0, 0, 2000, 'ignored', '', 0, 0)")
        for idx in range(1, 26):
            lid = 100 + idx
            if lid == 110:
                msg = "target keyword message"
            else:
                msg = f"msg {lid}"
            if lid == 125:
                att = '{"src_logId": 110, "src_userId": 2, "src_type": 1}'
                typ = 26
            else:
                att = ""
                typ = 1
            stmts.append(f"INSERT INTO chatLogs VALUES({lid}, {1 if idx % 2 else 2}, {typ}, 0, {1000 + idx}, '{msg}', '{att}', 0, 0)")

        plain = _make_sqlite_with_reserve(stmts)
        enc = b"".join(
            _encrypt_page(plain[i * PAGE_SIZE : (i + 1) * PAGE_SIZE], i + 1, key, db_salt)
            for i in range(len(plain) // PAGE_SIZE)
        )

        with tempfile.TemporaryDirectory() as td:
            acc = Path(td)
            cdir = acc / "chat_data"
            cdir.mkdir(parents=True)
            (cdir / "chatLogs_999.edb").write_bytes(enc)

            store = KakaoStore(key_cache_path=str(acc / "keys.json"))
            store._account_dir = str(acc)
            store._my_id = "1"
            store._users = {
                "1": {"id": "1", "link_id": "0", "name": "나", "avatar": ""},
                "2": {"id": "2", "link_id": "0", "name": "상대", "avatar": ""},
            }
            room_obj = {
                "id": "999",
                "type": "DirectChat",
                "type_label": "1:1 채팅",
                "name": "상대",
                "link_id": "0",
                "member_count": 2,
                "unlocked": True,
                "writable": True,
            }
            store._rooms = [room_obj]
            store._rooms_by_id = {"999": room_obj}
            store._list_sig = (1, 1)
            store._user_sig = (1, 1)
            store._room_watermarks["999"] = [("2", 120)]
            store._room_wm_index["999"] = build_watermark_index([("2", 120)])
            store.keys._keys["chatLogs_999.edb"] = key

            p1 = store.get_messages("999", limit=10)
            self.assertEqual(p1["total"], 25)
            self.assertTrue(p1["has_more"])
            self.assertEqual([m["log_id"] for m in p1["messages"]], list(range(116, 126)))
            self.assertEqual(p1["messages"][-1]["reply_to"]["text"], "target keyword message")
            self.assertEqual(p1["messages"][-1]["unread"], 1)
            self.assertEqual(p1["messages"][0]["unread"], 0)

            p2 = store.get_messages("999", limit=10, before_log_id=p1["messages"][0]["log_id"])
            self.assertTrue(p2["has_more"])
            self.assertEqual([m["log_id"] for m in p2["messages"]], list(range(106, 116)))

            pq = store.get_messages("999", limit=10, q="TARGET")
            self.assertEqual([m["log_id"] for m in pq["messages"]], [110])

    def test_deleted_messages_preserved_with_base_type(self) -> None:
        key = os.urandom(32)
        db_salt = os.urandom(16)
        stmts = [
            "CREATE TABLE chatLogs ("
            "logId UNSIGNED BIG INT primary key, authorId UNSIGNED BIG INT, type INTEGER, "
            "clientMsgId UNSIGNED BIG INT, sendAt INTEGER, message TEXT, attachement TEXT, "
            "deleted INTEGER DEFAULT 0, threadId UNSIGNED BIG INT DEFAULT 0)",
            "INSERT INTO chatLogs VALUES(200, 1, 0, 0, 1000, 'ignored', '', 1, 0)",
            "INSERT INTO chatLogs VALUES(201, 1, 16384, 0, 1001, 'ignored flag0', '', 0, 0)",
            "INSERT INTO chatLogs VALUES(202, 2, 16385, 0, 1002, 'deleted original text', '', 0, 0)",
            """INSERT INTO chatLogs VALUES(203, 1, 16410, 0, 1003, 'deleted reply', '{"src_logId": 202, "src_userId": 2, "src_type": 1}', 0, 0)""",
            "INSERT INTO chatLogs VALUES(204, 2, 32769, 0, 1004, 'hidden original text', '', 0, 0)",
            "INSERT INTO chatLogs VALUES(205, 2, 1, 0, 1005, '', '', 1, 0)",
        ]
        plain = _make_sqlite_with_reserve(stmts)
        enc = b"".join(
            _encrypt_page(plain[i * PAGE_SIZE : (i + 1) * PAGE_SIZE], i + 1, key, db_salt)
            for i in range(len(plain) // PAGE_SIZE)
        )
        with tempfile.TemporaryDirectory() as td:
            acc = Path(td)
            cdir = acc / "chat_data"
            cdir.mkdir(parents=True)
            (cdir / "chatLogs_888.edb").write_bytes(enc)
            store = KakaoStore(key_cache_path=str(acc / "keys.json"))
            store._account_dir = str(acc)
            store._my_id = "1"
            store._users = {
                "1": {"id": "1", "link_id": "0", "name": "나", "avatar": ""},
                "2": {"id": "2", "link_id": "0", "name": "상대", "avatar": ""},
            }
            room_obj = {
                "id": "888", "type": "DirectChat", "type_label": "1:1 채팅",
                "name": "상대", "link_id": "0", "member_count": 2, "unlocked": True, "writable": True,
            }
            store._rooms = [room_obj]
            store._rooms_by_id = {"888": room_obj}
            store._list_sig = (1, 1)
            store._user_sig = (1, 1)
            store.keys._keys["chatLogs_888.edb"] = key

            res = store.get_messages("888", limit=20)
            self.assertEqual(res["total"], 4)
            by_id = {m["log_id"]: m for m in res["messages"]}
            self.assertEqual(set(by_id.keys()), {202, 203, 204, 205})

            self.assertTrue(by_id[202]["deleted"])
            self.assertEqual(by_id[202]["type"], 1)
            self.assertEqual(by_id[202]["kind"], "text")
            self.assertEqual(by_id[202]["text"], "deleted original text")

            self.assertTrue(by_id[203]["deleted"])
            self.assertEqual(by_id[203]["type"], 26)
            self.assertEqual(by_id[203]["kind"], "reply")
            self.assertEqual(by_id[203]["text"], "deleted reply")
            self.assertEqual(by_id[203]["reply_to"]["text"], "deleted original text")

            self.assertTrue(by_id[204]["deleted"])
            self.assertEqual(by_id[204]["type"], 1)
            self.assertEqual(by_id[204]["text"], "hidden original text")

            self.assertTrue(by_id[205]["deleted"])
            self.assertEqual(by_id[205]["kind"], "deleted")
            self.assertEqual(by_id[205]["text"], "삭제된 메시지입니다.")

    def test_decrypt_deleted_payload_and_encrypted_row(self) -> None:
        import json
        from crypto_db import decrypt_deleted_payload
        enc_msg = "oxNx3xxx/xsxAx9xaxjxDx1xCxSxjxVxZxfx6xjx4xTx3xRxZxfxpxBxFxxxjx2xZxexZxDxixxxdx1xLxpxoxcxWxRxjxGxIxdx8x+x9xDxHxAxAxNxNx9xexOxuxWxUxSxTxtx6xXxIxpxFxsxlxxxqxSxKxPx5xIxixYxixAx=x=x"
        enc_att = "WxoxDxixyx/xBx6xqxkxxxex6xExpxDxLxExXxpxxxdxWx1xBx+xDxexjxDxwxXxix5xCxLxcx9x0xYxwx5xmxFxlxEx9xUxVxNxrxrxqxuxyx/xZxXxRxhxExGxtxVxxxqxSxDxtxxxKx0x5xox3xUxPxQxgxtxNxCx8xAxpxwx=x=x"
        self.assertEqual(decrypt_deleted_payload(enc_msg), "삭제된 테스트 메시지 https://example.com/sample")
        dec_att = decrypt_deleted_payload(enc_att)
        self.assertIsNotNone(dec_att)
        self.assertIn("lastFeedId", dec_att)
        self.assertIsNone(decrypt_deleted_payload("plain korean text"))

        key = os.urandom(32)
        db_salt = os.urandom(16)
        att_json = json.dumps({"enc": enc_att})
        stmts = [
            "CREATE TABLE chatLogs ("
            "logId UNSIGNED BIG INT primary key, authorId UNSIGNED BIG INT, type INTEGER, "
            "clientMsgId UNSIGNED BIG INT, sendAt INTEGER, message TEXT, attachement TEXT, "
            "deleted INTEGER DEFAULT 0, threadId UNSIGNED BIG INT DEFAULT 0, "
            "is_encrypt_delete_msg INTEGER DEFAULT 0)",
            f"INSERT INTO chatLogs VALUES(301, 2, 16385, 0, 1001, '{enc_msg}', '{att_json}', 0, 0, 1)",
        ]
        plain = _make_sqlite_with_reserve(stmts)
        enc = b"".join(
            _encrypt_page(plain[i * PAGE_SIZE : (i + 1) * PAGE_SIZE], i + 1, key, db_salt)
            for i in range(len(plain) // PAGE_SIZE)
        )
        with tempfile.TemporaryDirectory() as td:
            acc = Path(td)
            cdir = acc / "chat_data"
            cdir.mkdir(parents=True)
            (cdir / "chatLogs_777.edb").write_bytes(enc)
            store = KakaoStore(key_cache_path=str(acc / "keys.json"))
            store._account_dir = str(acc)
            store._my_id = "1"
            store._users = {"2": {"id": "2", "link_id": "0", "name": "상대", "avatar": ""}}
            room_obj = {
                "id": "777", "type": "DirectChat", "type_label": "1:1 채팅",
                "name": "상대", "link_id": "0", "member_count": 2, "unlocked": True, "writable": True,
            }
            store._rooms = [room_obj]
            store._rooms_by_id = {"777": room_obj}
            store._list_sig = (1, 1)
            store._user_sig = (1, 1)
            store.keys._keys["chatLogs_777.edb"] = key
            res = store.get_messages("777", limit=10)
            self.assertEqual(len(res["messages"]), 1)
            m = res["messages"][0]
            self.assertTrue(m["deleted"])
            self.assertEqual(m["type"], 1)
            self.assertEqual(m["text"], "삭제된 테스트 메시지 https://example.com/sample")


if __name__ == "__main__":
    unittest.main()

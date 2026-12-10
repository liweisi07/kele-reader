#!/usr/bin/env python3
"""Unit tests for kele app.py (no server needed).

Run: python3 tests/test_server.py
Uses tests/fixtures/books/ as the book folder and a temp data dir.
"""

import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures", "books")

DATA_DIR = tempfile.mkdtemp(prefix="kele-test-")
os.environ["KELE_DATA_DIR"] = DATA_DIR
os.environ["KELE_PORT"] = "18099"

sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, os.path.join(ROOT, "app", "vendor"))

import app as appmod  # noqa: E402


# Path validation (1.0.7) only accepts /vol<N> folders, so stage the
# fixtures under a fake volume to exercise the real validator.
# Created at /vol1/kele-test-fixtures and removed after the run;
# if /vol1 cannot be created (non-root), fall back to allowing the
# fixtures dir directly via a test-only validator wrapper.
_FAKE_VOL = "/vol1/kele-test-fixtures"
_vol1_existed = os.path.isdir("/vol1")
try:
    if os.path.isdir(FIXTURES):
        shutil.copytree(FIXTURES, _FAKE_VOL, dirs_exist_ok=True)
    else:
        os.makedirs(_FAKE_VOL, exist_ok=True)
except OSError:
    _FAKE_VOL = None
if _FAKE_VOL is None:
    _real_validate = appmod.validate_book_folder

    def _validate_allow_fixtures(folder):
        if folder and os.path.realpath(folder) == os.path.realpath(FIXTURES):
            return os.path.realpath(folder), ""
        return _real_validate(folder)

    appmod.validate_book_folder = _validate_allow_fixtures
BOOK_FOLDER = _FAKE_VOL if _FAKE_VOL else FIXTURES


def _cleanup_fake_vol():
    if _FAKE_VOL:
        shutil.rmtree(_FAKE_VOL, ignore_errors=True)
        if (not _vol1_existed and os.path.isdir("/vol1")
                and not os.listdir("/vol1")):
            try:
                os.rmdir("/vol1")
            except OSError:
                pass


class FakeHandler:
    """Minimal stand-in for BaseHTTPRequestHandler (Range tests)."""

    def __init__(self, headers=None, command="GET"):
        self.headers = headers or {}
        self.command = command
        self.wfile = io.BytesIO()
        self.status = None
        self.sent_headers = {}
        self._error = None

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.sent_headers[key] = value

    def end_headers(self):
        pass

    def send_error(self, code, message=None):
        self._error = (code, message)
        self.status = code


def scan():
    with appmod._config_lock:
        appmod._config["book_folder"] = BOOK_FOLDER
    books, error = appmod.scan_books(force=True)
    assert error == "", error
    return books


class TestScan(unittest.TestCase):
    def test_finds_all_books(self):
        books = scan()
        self.assertEqual(len(books), 9)
        formats = sorted(b["format"] for b in books)
        self.assertEqual(formats,
                         ["azw3", "epub", "img", "mobi", "pdf", "pdf",
                          "txt", "txt", "txt"])

    def test_mobi_listed(self):
        books = scan()
        mobi = [b for b in books if b["format"] == "mobi"]
        self.assertEqual(len(mobi), 1)
        self.assertEqual(mobi[0]["title"], "sample-book-mobi")
        self.assertEqual(mobi[0]["folder"], "小说")

    def test_subfolders(self):
        books = scan()
        folders = sorted({b["folder"] for b in books})
        self.assertEqual(folders, ["小说", "漫画"])

    def test_epub_metadata_from_opf(self):
        books = scan()
        epub = [b for b in books if b["format"] == "epub"][0]
        self.assertEqual(epub["title"], "测试小说：满月之下")
        self.assertEqual(epub["author"], "测试作者")

    def test_ids_stable(self):
        first = {b["id"]: b["rel_path"] for b in scan()}
        second = {b["id"]: b["rel_path"] for b in scan()}
        self.assertEqual(first, second)

    def test_big_pdf_over_20mb(self):
        books = scan()
        big = [b for b in books
               if b["title"] == "测试漫画-大文件"][0]
        self.assertGreater(big["size"], 20 * 1024 * 1024)

    def test_missing_folder_error(self):
        with appmod._config_lock:
            appmod._config["book_folder"] = "/vol1/kele-missing"
        books, error = appmod.scan_books(force=True)
        self.assertEqual(books, [])
        self.assertIn("不存在", error)

    def test_folder_status(self):
        with appmod._config_lock:
            appmod._config["book_folder"] = BOOK_FOLDER
        readable, error = appmod.folder_status()
        self.assertTrue(readable)
        self.assertEqual(error, "")


@unittest.skipIf(_FAKE_VOL is None, "no fake /vol1 available")
class TestValidateFolder(unittest.TestCase):
    """POST /api/settings path validation (1.0.7 review fix)."""

    def test_empty_means_unset(self):
        self.assertEqual(appmod.validate_book_folder(""), ("", ""))
        self.assertEqual(appmod.validate_book_folder("   "), ("", ""))

    def test_relative_rejected(self):
        _, error = appmod.validate_book_folder("relative/path")
        self.assertIn("绝对路径", error)

    def test_etc_rejected(self):
        _, error = appmod.validate_book_folder("/etc")
        self.assertIn("存储卷", error)

    def test_traversal_rejected(self):
        _, error = appmod.validate_book_folder("/vol1/a/../../etc")
        self.assertIn("存储卷", error)

    def test_volume_prefix_spoof_rejected(self):
        _, error = appmod.validate_book_folder("/volume-fake/x")
        self.assertIn("存储卷", error)
        _, error = appmod.validate_book_folder("/vol1-share/x")
        self.assertIn("存储卷", error)

    def test_symlink_escape_rejected(self):
        link = os.path.join(_FAKE_VOL, "link-to-etc")
        if os.path.islink(link) or os.path.exists(link):
            os.unlink(link)
        os.symlink("/etc", link)
        _, error = appmod.validate_book_folder(link)
        self.assertIn("存储卷", error)
        os.unlink(link)

    def test_good_folder_accepted_and_canonical(self):
        canonical, error = appmod.validate_book_folder(
            _FAKE_VOL + "/../kele-test-fixtures")
        self.assertEqual(error, "")
        self.assertEqual(canonical, _FAKE_VOL)

    def test_missing_folder_error(self):
        _, error = appmod.validate_book_folder("/vol1/kele-missing")
        self.assertIn("不存在", error)

    def test_missing_volume_error(self):
        _, error = appmod.validate_book_folder("/vol9/x")
        self.assertIn("存储卷不存在", error)

    def test_encoded_traversal_rejected(self):
        _, error = appmod.validate_book_folder(
            "/vol1/books/%2e%2e/%2e%2e/etc")
        self.assertNotEqual(error, "")


class TestImgBook(unittest.TestCase):
    """图片文件夹当一本漫画（1.0.8 新增）。"""

    def setUp(self):
        self.books = scan()
        img = [b for b in self.books if b["format"] == "img"]
        self.assertEqual(len(img), 1)
        self.img = img[0]

    def test_img_folder_is_a_book(self):
        self.assertEqual(self.img["title"], "图片漫画")
        self.assertEqual(self.img["folder"], "漫画")
        self.assertEqual(self.img["pages"], 3)
        self.assertGreater(self.img["size"], 0)

    def test_pages_natural_order(self):
        # 001/002/010 按数字排；字典排会把 010 排到 002 前面。
        self.assertEqual(appmod.imgbook_pages(self.img),
                         ["001.jpg", "002.png", "010.jpg"])

    def test_natural_key(self):
        self.assertLess(appmod._natural_key("2.jpg"),
                        appmod._natural_key("10.jpg"))
        self.assertLess(appmod._natural_key("001.jpg"),
                        appmod._natural_key("002.png"))

    def test_page_path_and_serve(self):
        path = appmod.imgbook_page_path(self.img, 0)
        self.assertTrue(os.path.isfile(path))
        self.assertTrue(path.endswith("001.jpg"))
        handler = FakeHandler({})
        appmod.send_file_range(handler, path, "image/jpeg")
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.wfile.getvalue()[:3], b"\xff\xd8\xff")
        # 第 3 页是 PNG（002.png 在第 2 位）。
        path2 = appmod.imgbook_page_path(self.img, 1)
        self.assertTrue(path2.endswith("002.png"))
        handler2 = FakeHandler({})
        appmod.send_file_range(handler2, path2, "image/png")
        self.assertEqual(handler2.status, 200)
        self.assertEqual(handler2.wfile.getvalue()[:8],
                         b"\x89PNG\r\n\x1a\n")
        # 越界拒绝。
        self.assertIsNone(appmod.imgbook_page_path(self.img, 3))
        self.assertIsNone(appmod.imgbook_page_path(self.img, -1))
        self.assertIsNone(appmod.imgbook_page_path(self.img, "0"))

    def test_cover_is_first_page(self):
        path = appmod.cover_path_for(self.img)
        self.assertTrue(os.path.isfile(path))
        self.assertTrue(path.endswith("001.jpg"))
        public = appmod.public_book(self.img)
        self.assertEqual(public["cover_url"],
                         "/api/cover/%s" % self.img["id"])
        self.assertNotIn("_pages", public)
        self.assertNotIn("_path", public)

    def test_empty_and_non_image_folders_not_books(self):
        titles = {b["title"] for b in self.books}
        self.assertNotIn("空文件夹", titles)
        self.assertNotIn("不是书", titles)

    @unittest.skipIf(_FAKE_VOL is None, "no fake /vol1 available")
    def test_symlink_page_outside_skipped(self):
        link = os.path.join(BOOK_FOLDER, "漫画", "图片漫画",
                            "evil.jpg")
        if os.path.islink(link) or os.path.exists(link):
            os.unlink(link)
        try:
            os.symlink("/etc/passwd", link)
            books = scan()
            img = [b for b in books if b["format"] == "img"][0]
            self.assertEqual(appmod.imgbook_pages(img),
                             ["001.jpg", "002.png", "010.jpg"])
        finally:
            if os.path.islink(link):
                os.unlink(link)


class TestBrowse(unittest.TestCase):
    """Folder picker (1.0.9): browse_dirs lists subfolders only."""

    def test_root_lists_volumes(self):
        res = appmod.browse_dirs("")
        self.assertTrue(res["ok"], res)
        self.assertIn("/vol1", [e["path"] for e in res["entries"]])
        self.assertFalse(res["can_select"])

    def test_lists_subdirs_only(self):
        res = appmod.browse_dirs(BOOK_FOLDER)
        self.assertTrue(res["ok"], res)
        names = [e["name"] for e in res["entries"]]
        self.assertIn("漫画", names)
        self.assertIn("小说", names)
        self.assertTrue(res["can_select"])
        manga = appmod.browse_dirs(os.path.join(BOOK_FOLDER, "漫画"))
        self.assertTrue(manga["ok"], manga)
        self.assertNotIn("测试漫画-大文件.pdf",
                         [e["name"] for e in manga["entries"]])

    def test_nested_and_parent(self):
        manga = os.path.join(BOOK_FOLDER, "漫画")
        res = appmod.browse_dirs(manga)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["parent"], BOOK_FOLDER)
        names = [e["name"] for e in res["entries"]]
        self.assertIn("图片漫画", names)
        self.assertIn("空文件夹", names)

    def test_rejects_outside_volumes(self):
        for bad in ("/etc", "vol1/x", "/vol1/../etc", "/volume-fake/x"):
            res = appmod.browse_dirs(bad)
            self.assertFalse(res["ok"], bad)

    def test_symlink_escape_skipped(self):
        link = os.path.join(BOOK_FOLDER, "外链")
        try:
            os.symlink("/etc", link)
            res = appmod.browse_dirs(BOOK_FOLDER)
            self.assertTrue(res["ok"], res)
            self.assertNotIn("外链", [e["name"] for e in res["entries"]])
        finally:
            if os.path.islink(link):
                os.unlink(link)

    def test_permission_error(self):
        with mock.patch.object(appmod.os, "scandir",
                               side_effect=PermissionError(13, "denied")):
            res = appmod.browse_dirs(BOOK_FOLDER)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "permission")


class TestRange(unittest.TestCase):
    def setUp(self):
        self.books = scan()
        self.big = [b for b in self.books
                    if b["title"] == "测试漫画-大文件"][0]

    def _serve(self, range_hdr):
        handler = FakeHandler(
            {"Range": range_hdr} if range_hdr else {})
        appmod.send_file_range(handler, self.big["_path"],
                               "application/pdf")
        return handler

    def test_full_200(self):
        handler = self._serve(None)
        self.assertEqual(handler.status, 200)
        self.assertEqual(int(handler.sent_headers["Content-Length"]),
                         self.big["size"])
        self.assertEqual(handler.sent_headers["Accept-Ranges"], "bytes")
        self.assertEqual(len(handler.wfile.getvalue()), self.big["size"])

    def test_first_kb_206(self):
        handler = self._serve("bytes=0-1023")
        self.assertEqual(handler.status, 206)
        self.assertEqual(handler.sent_headers["Content-Range"],
                         "bytes 0-1023/%d" % self.big["size"])
        self.assertEqual(len(handler.wfile.getvalue()), 1024)
        self.assertEqual(handler.wfile.getvalue()[:4], b"%PDF")

    def test_open_ended_range_past_20mb(self):
        handler = self._serve("bytes=20000000-")
        self.assertEqual(handler.status, 206)
        self.assertEqual(
            handler.sent_headers["Content-Range"],
            "bytes 20000000-%d/%d"
            % (self.big["size"] - 1, self.big["size"]))
        self.assertEqual(len(handler.wfile.getvalue()),
                         self.big["size"] - 20000000)

    def test_suffix_range(self):
        handler = self._serve("bytes=-100")
        self.assertEqual(handler.status, 206)
        self.assertEqual(len(handler.wfile.getvalue()), 100)

    def test_out_of_range_416(self):
        handler = self._serve("bytes=%d-" % (self.big["size"] + 100))
        self.assertEqual(handler.status, 416)
        self.assertEqual(handler.sent_headers["Content-Range"],
                         "bytes */%d" % self.big["size"])

    def test_overlong_end_clamps_to_eof(self):
        # RFC 7233: bytes=0-<past EOF> clamps to the last byte (206),
        # it is NOT a 416. The TXT reader asks for 0-204799 on a
        # 169,994-byte file; a 416 here made TXT unreadable.
        txt = [b for b in self.books if b["title"] == "测试文章"][0]
        handler = FakeHandler({"Range": "bytes=0-204799"})
        appmod.send_file_range(handler, txt["_path"], "text/plain")
        self.assertEqual(handler.status, 206)
        self.assertEqual(handler.sent_headers["Content-Range"],
                         "bytes 0-%d/%d" % (txt["size"] - 1, txt["size"]))
        self.assertEqual(len(handler.wfile.getvalue()), txt["size"])

    def test_reversed_range_416(self):
        handler = self._serve("bytes=100-50")
        self.assertEqual(handler.status, 416)

    def test_head_no_body(self):
        handler = FakeHandler({}, command="HEAD")
        appmod.send_file_range(handler, self.big["_path"],
                               "application/pdf")
        self.assertEqual(handler.status, 200)
        self.assertEqual(len(handler.wfile.getvalue()), 0)


class TestProgress(unittest.TestCase):
    def test_round_trip_and_persistence(self):
        appmod.set_progress("abc123", 7, 36)
        appmod.set_progress("def456", "epubcfi(/6/2!)", 12)
        got = appmod.get_progress_copy()["books"]
        self.assertEqual(got["abc123"]["loc"], 7)
        self.assertEqual(got["abc123"]["total"], 36)
        self.assertEqual(got["def456"]["loc"], "epubcfi(/6/2!)")
        # Reloaded from disk by a fresh load.
        with open(appmod.PROGRESS_PATH, "r", encoding="utf-8") as fh:
            disk = json.load(fh)
        self.assertEqual(disk["books"]["abc123"]["loc"], 7)


class TestCovers(unittest.TestCase):
    def test_epub_embedded_cover(self):
        books = scan()
        epub = [b for b in books if b["format"] == "epub"][0]
        path = appmod.extract_epub_cover(epub)
        self.assertIsNotNone(path)
        self.assertTrue(os.path.isfile(path))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(8), b"\x89PNG\r\n\x1a\n")

    def test_detect_image_ext(self):
        self.assertEqual(appmod._detect_image_ext(b"\xff\xd8\xffxxx"),
                         ".jpg")
        self.assertEqual(
            appmod._detect_image_ext(b"\x89PNG\r\n\x1a\nxxx"), ".png")
        self.assertIsNone(appmod._detect_image_ext(b"hello"))


class TestSafeJoin(unittest.TestCase):
    def test_escape_rejected(self):
        root = "/tmp/kele-root"
        self.assertIsNone(appmod._safe_join(root, "..", "etc", "passwd"))
        self.assertIsNone(appmod._safe_join(root, "a", "..", "..", "x"))
        self.assertEqual(
            appmod._safe_join(root, "a", "b.png"),
            "/tmp/kele-root/a/b.png")


class TestAzw3(unittest.TestCase):
    def setUp(self):
        self.books = scan()
        self.azw3 = [b for b in self.books
                     if b["format"] == "azw3"][0]
        self.mobi = [b for b in self.books
                     if b["format"] == "mobi"][0]

    def test_extract_real_sample(self):
        meta = appmod.ensure_azw3(self.azw3)
        self.assertEqual(meta["kind"], "epub")
        self.assertEqual(meta["res_root"], "epub")
        index = os.path.join(appmod.AZW3_DIR, self.azw3["id"],
                             "index.html")
        self.assertTrue(os.path.isfile(index))
        with open(index, "r", encoding="utf-8") as fh:
            text = fh.read()
        # All three chapters present, in spine order.
        self.assertIn("Choosing the paper", text)
        self.assertIn("Folding the classic boat", text)
        self.assertIn("Launching and floating", text)
        self.assertLess(text.index("Choosing the paper"),
                        text.index("Folding the classic boat"))
        # Image rewritten to a res/ URL.
        self.assertIn("/api/azw3/%s/res/OEBPS/Images/image00014.png"
                      % self.azw3["id"], text)
        # Internal chapter link became an in-page anchor, not a res URL.
        self.assertNotIn("res/OEBPS/Text/part0001.xhtml", text)
        self.assertIn('href="#ch1"', text)

    def test_extract_mobi_sample(self):
        # MOBI 走同一条解包管线（mobi.extract + EPUB/HTML 分支）。
        meta = appmod.ensure_azw3(self.mobi)
        self.assertEqual(meta["kind"], "epub")
        index = os.path.join(appmod.AZW3_DIR, self.mobi["id"],
                             "index.html")
        self.assertTrue(os.path.isfile(index))
        with open(index, "r", encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("Choosing the paper", text)
        self.assertIn("Folding the classic boat", text)
        self.assertIn("/api/azw3/%s/res/" % self.mobi["id"], text)

    def test_extract_is_cached(self):
        first = appmod.ensure_azw3(self.azw3)
        index = os.path.join(appmod.AZW3_DIR, self.azw3["id"],
                             "index.html")
        mtime = os.path.getmtime(index)
        second = appmod.ensure_azw3(self.azw3)
        self.assertEqual(first, second)
        self.assertEqual(mtime, os.path.getmtime(index))

    def test_bad_magic_rejected(self):
        bad = os.path.join(DATA_DIR, "bad.azw3")
        with open(bad, "wb") as fh:
            fh.write(b"X" * 200)
        book = dict(self.azw3)
        book["_path"] = bad
        book["id"] = "badbadbadbadbad1"
        with self.assertRaises(RuntimeError) as ctx:
            appmod.ensure_azw3(book)
        self.assertIn("不是有效的 AZW3", str(ctx.exception))

    def test_rewrite_refs(self):
        chapter_map = {"OEBPS/Text/part0001.xhtml": "kele-ch-ch1"}
        out = appmod._rewrite_refs(
            '<img src="../Images/a.png">'
            '<a href="part0001.xhtml#ch1">next</a>'
            '<a href="https://example.com/x">ext</a>',
            "OEBPS/Text", "deadbeef00000001",
            chapter_map=chapter_map)
        self.assertIn(
            'src="/api/azw3/deadbeef00000001/res/OEBPS/Images/a.png"',
            out)
        self.assertIn('href="#ch1"', out)
        self.assertIn('href="https://example.com/x"', out)


class TestEpubHtml(unittest.TestCase):
    def test_build_from_unzipped_epub(self):
        import zipfile
        books = scan()
        epub = [b for b in books if b["format"] == "epub"][0]
        tmp = tempfile.mkdtemp(prefix="kele-epub-")
        try:
            with zipfile.ZipFile(epub["_path"]) as zf:
                zf.extractall(tmp)
            out = os.path.join(tmp, "out.html")
            appmod.build_epub_html(tmp, out, "deadbeef00000002")
            with open(out, "r", encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("第一章 月升", text)
            self.assertIn("第二章 月落", text)
            self.assertIn(
                "/api/azw3/deadbeef00000002/res/OEBPS/Images/cover.png",
                text)
            # No scripts survive, no external stylesheet links.
            self.assertNotIn("<script", text.lower())
            self.assertNotIn("<link", text.lower())
            # Images lazy-load so a big book does not fetch them all.
            self.assertIn('loading="lazy"', text)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_build_with_epub_prefix(self):
        import zipfile
        books = scan()
        epub = [b for b in books if b["format"] == "epub"][0]
        tmp = tempfile.mkdtemp(prefix="kele-epub-")
        try:
            with zipfile.ZipFile(epub["_path"]) as zf:
                zf.extractall(tmp)
            out = os.path.join(tmp, "out.html")
            appmod.build_epub_html(tmp, out, "deadbeef00000003",
                                   url_prefix="/api/epub")
            with open(out, "r", encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn(
                "/api/epub/deadbeef00000003/res/OEBPS/Images/cover.png",
                text)
            self.assertNotIn("/api/azw3/", text)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_manga_images_fit_width(self):
        # Issue 2: manga EPUBs whose own CSS fixes image sizes (e.g.
        # width:1200px / height:100vh) used to clip pages to a partial
        # view. The base CSS must come AFTER the EPUB's own CSS and
        # force images to fit width with height:auto.
        import zipfile
        books = scan()
        epub = [b for b in books if b["format"] == "epub"][0]
        tmp = tempfile.mkdtemp(prefix="kele-epub-")
        try:
            with zipfile.ZipFile(epub["_path"]) as zf:
                zf.extractall(tmp)
            out = os.path.join(tmp, "out.html")
            appmod.build_epub_html(tmp, out, "deadbeef00000004",
                                   url_prefix="/api/epub")
            with open(out, "r", encoding="utf-8") as fh:
                text = fh.read()
            # EPUB's own CSS (font-size:18px) must precede the base CSS.
            idx_epub = text.find("font-size:18px")
            idx_base = text.find("max-width:100%!important")
            self.assertGreater(idx_epub, 0)
            self.assertGreater(idx_base, idx_epub)
            self.assertIn("height:auto!important", text)
            self.assertIn("display:block", text)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestEpub(unittest.TestCase):
    def setUp(self):
        self.books = scan()
        self.epub = [b for b in self.books
                     if b["format"] == "epub"][0]

    def test_extract_real_epub(self):
        meta = appmod.ensure_epub(self.epub)
        self.assertEqual(meta["kind"], "epub")
        self.assertEqual(meta["res_root"], "epub")
        index = os.path.join(appmod.EPUB_DIR, self.epub["id"],
                             "index.html")
        self.assertTrue(os.path.isfile(index))
        with open(index, "r", encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("第一章 月升", text)
        self.assertIn("第二章 月落", text)
        # Resources point at the EPUB endpoint, not AZW3.
        self.assertIn("/api/epub/%s/res/OEBPS/Images/cover.png"
                      % self.epub["id"], text)
        self.assertNotIn("/api/azw3/", text)
        self.assertIn('loading="lazy"', text)

    def test_extract_is_cached(self):
        first = appmod.ensure_epub(self.epub)
        index = os.path.join(appmod.EPUB_DIR, self.epub["id"],
                             "index.html")
        mtime = os.path.getmtime(index)
        second = appmod.ensure_epub(self.epub)
        self.assertEqual(first, second)
        self.assertEqual(mtime, os.path.getmtime(index))

    def test_bad_file_rejected(self):
        bad = os.path.join(DATA_DIR, "bad.epub")
        with open(bad, "wb") as fh:
            fh.write(b"X" * 200)
        book = dict(self.epub)
        book["_path"] = bad
        book["id"] = "badbadbadbadbad3"
        with self.assertRaises(RuntimeError) as ctx:
            appmod.ensure_epub(book)
        self.assertIn("打不开", str(ctx.exception))

    def test_not_an_epub_rejected(self):
        # A valid zip that is not an EPUB (no META-INF/container.xml).
        bad = os.path.join(DATA_DIR, "notepub.epub")
        import zipfile
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("hello.txt", "hello")
        book = dict(self.epub)
        book["_path"] = bad
        book["id"] = "badbadbadbadbad4"
        with self.assertRaises(RuntimeError) as ctx:
            appmod.ensure_epub(book)
        self.assertIn("不是有效的 EPUB", str(ctx.exception))


class TestAuth(unittest.TestCase):
    def setUp(self):
        import copy
        self._saved_config = copy.deepcopy(appmod._config)
        self._saved_sessions = copy.deepcopy(appmod._sessions)
        # 从干净状态开始：config 里没有 auth（像 load_config 没跑过），
        # get_auth() 应回落到内存态默认 admin/admin。
        with appmod._config_lock:
            appmod._config.pop("auth", None)
        with appmod._sessions_lock:
            appmod._sessions.clear()

    def tearDown(self):
        import copy
        with appmod._config_lock:
            appmod._config.clear()
            appmod._config.update(copy.deepcopy(self._saved_config))
        with appmod._sessions_lock:
            appmod._sessions.clear()
            appmod._sessions.update(copy.deepcopy(self._saved_sessions))

    def test_default_admin_login(self):
        self.assertTrue(appmod.verify_login("admin", "admin"))

    def test_wrong_password_rejected(self):
        self.assertFalse(appmod.verify_login("admin", "wrong"))
        self.assertFalse(appmod.verify_login("other", "admin"))
        self.assertFalse(appmod.verify_login("admin", ""))
        self.assertFalse(appmod.verify_login("", "admin"))
        self.assertFalse(appmod.verify_login("admin", 123))

    def test_password_hash_is_salted(self):
        a1 = appmod._new_auth("admin", "secret")
        a2 = appmod._new_auth("admin", "secret")
        # 同一密码，两次盐不同、哈希不同；不存明文。
        self.assertNotEqual(a1["salt"], a2["salt"])
        self.assertNotEqual(a1["password_hash"], a2["password_hash"])
        self.assertNotIn("secret", json.dumps(a1["password_hash"]))
        # 密码明文不存盘（按 JSON 字符串值查；键名 totp_secret 不算）。
        self.assertNotIn('"secret"', json.dumps(a1))
        self.assertEqual(len(a1["password_hash"]), 64)  # sha256 hex
        self.assertEqual(len(a1["salt"]), 32)  # 16 字节 hex
        # 不是无盐 sha256（证明加了盐）。
        self.assertNotEqual(
            a1["password_hash"],
            hashlib.sha256(b"secret").hexdigest())

    def test_session_create_validate_destroy(self):
        token = appmod.create_session("admin")
        self.assertTrue(token)
        self.assertEqual(appmod.validate_session(token), "admin")
        self.assertIsNone(appmod.validate_session("bogus"))
        self.assertIsNone(appmod.validate_session(""))
        appmod.destroy_session(token)
        self.assertIsNone(appmod.validate_session(token))

    def test_session_expires(self):
        token = appmod.create_session("admin")
        with appmod._sessions_lock:
            appmod._sessions[token]["expires"] = int(time.time()) - 1
        self.assertIsNone(appmod.validate_session(token))
        # 过期会话被清掉。
        with appmod._sessions_lock:
            self.assertNotIn(token, appmod._sessions)

    def test_destroy_other_sessions_keeps_current(self):
        t1 = appmod.create_session("admin")
        t2 = appmod.create_session("admin")
        appmod.destroy_other_sessions(t1)
        self.assertEqual(appmod.validate_session(t1), "admin")
        self.assertIsNone(appmod.validate_session(t2))

    def test_load_config_seeds_default_auth(self):
        # 模拟从旧版升级：config 只有 book_folder，没有 auth。
        with open(appmod.CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump({"book_folder": FIXTURES}, fh)
        with appmod._config_lock:
            appmod._config.clear()
            appmod._config["book_folder"] = ""
        appmod.load_config()
        auth = appmod._config.get("auth")
        self.assertTrue(appmod._valid_auth(auth))
        self.assertEqual(auth["username"], "admin")
        self.assertTrue(appmod.verify_login("admin", "admin"))
        self.assertEqual(appmod._config.get("book_folder"), FIXTURES)
        # 已存盘，且是加盐哈希。
        with open(appmod.CONFIG_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertTrue(appmod._valid_auth(saved.get("auth")))
        self.assertNotEqual(
            saved["auth"]["password_hash"],
            hashlib.sha256(b"admin").hexdigest())

    def test_rename_session_user_syncs_username(self):
        # 1.0.13 回归：改账号名后，会话里记的账号名必须同步，否则同一
        # 会话里再改密码会拿旧账号名去验，永远报“当前密码不对”。
        token = appmod.create_session("admin")
        self.assertEqual(appmod.validate_session(token), "admin")
        appmod.rename_session_user(token, "kele2")
        self.assertEqual(appmod.validate_session(token), "kele2")
        # token 为空或不存在不崩；同名不改。
        appmod.rename_session_user(None, "x")
        appmod.rename_session_user("bogus", "x")
        appmod.rename_session_user(token, "kele2")
        self.assertEqual(appmod.validate_session(token), "kele2")

    def test_stale_session_username_fails_verify(self):
        # 根因演示：会话在改名前建成（记 admin），改名后配置里是
        # kele2；拿会话里的旧账号名验新密码永远失败，必须按配置里
        # 的当前账号名验。
        token = appmod.create_session("admin")
        appmod.set_auth("kele2", "PW456")
        self.assertFalse(appmod.verify_login("admin", "PW456"))
        self.assertTrue(appmod.verify_login(
            appmod.get_auth()["username"], "PW456"))
        self.assertEqual(appmod.validate_session(token), "admin")

    def test_change_password_preserves_config_and_progress(self):
        # 改密码只动 auth 段：书库与进度必须原样保留。
        with appmod._config_lock:
            appmod._config["book_folder"] = FIXTURES
        appmod.set_progress("f9be17429ddccce8", 12, 36)
        appmod.set_auth("admin", "newpass123")
        self.assertTrue(appmod.verify_login("admin", "newpass123"))
        self.assertFalse(appmod.verify_login("admin", "admin"))
        self.assertEqual(appmod._config.get("book_folder"), FIXTURES)
        with open(appmod.PROGRESS_PATH, encoding="utf-8") as fh:
            prog = json.load(fh)
        self.assertEqual(prog["books"]["f9be17429ddccce8"]["loc"], 12)
        with open(appmod.CONFIG_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved.get("book_folder"), FIXTURES)
        self.assertNotIn("newpass123", json.dumps(saved))


class TestHttps(unittest.TestCase):
    """HTTPS 监听口（1.0.11）：证书加载、端口冲突、路径校验、配置存取。"""

    def setUp(self):
        self.tls_dir = os.path.join(appmod.DATA_DIR, "tls")
        os.makedirs(self.tls_dir, exist_ok=True)
        self.cert = os.path.join(self.tls_dir, "cert.pem")
        self.key = os.path.join(self.tls_dir, "key.pem")
        self._saved = {k: appmod._config.get(k)
                       for k in ("https_port", "tls_cert", "tls_key")}
        with appmod._config_lock:
            appmod._config["https_port"] = 18093
            appmod._config["tls_cert"] = self.cert
            appmod._config["tls_key"] = self.key

    def tearDown(self):
        with appmod._config_lock:
            for key, value in self._saved.items():
                if value is None:
                    appmod._config.pop(key, None)
                else:
                    appmod._config[key] = value
        shutil.rmtree(self.tls_dir, ignore_errors=True)

    def _gen(self, cert=None, key=None, cn="localhost"):
        cert = cert or self.cert
        key = key or self.key
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048",
             "-keyout", key, "-out", cert, "-days", "365", "-nodes",
             "-subj", "/CN=%s" % cn],
            check=True, capture_output=True)
        return cert, key

    def test_valid_cert_enables_https(self):
        self._gen()
        ctx, error = appmod.load_tls_context()
        self.assertIsNotNone(ctx)
        self.assertEqual(error, "")
        status = appmod.https_status()
        self.assertTrue(status["enabled"])
        self.assertEqual(status["port"], 18093)
        self.assertEqual(status["error"], "")

    def test_missing_cert_disables(self):
        self._gen()
        os.remove(self.cert)
        ctx, error = appmod.load_tls_context()
        self.assertIsNone(ctx)
        self.assertIn("证书文件不存在", error)
        self.assertIn(self.cert, error)
        self.assertFalse(appmod.https_status()["enabled"])

    def test_missing_key_disables(self):
        self._gen()
        os.remove(self.key)
        ctx, error = appmod.load_tls_context()
        self.assertIsNone(ctx)
        self.assertIn("密钥文件不存在", error)

    def test_bad_cert_disables(self):
        self._gen()
        with open(self.cert, "w", encoding="utf-8") as fh:
            fh.write("not a certificate\n")
        ctx, error = appmod.load_tls_context()
        self.assertIsNone(ctx)
        self.assertIn("证书加载失败", error)

    def test_mismatched_key_disables(self):
        cert2 = os.path.join(self.tls_dir, "cert2.pem")
        key2 = os.path.join(self.tls_dir, "key2.pem")
        self._gen(cert2, key2)
        self._gen()
        with appmod._config_lock:
            appmod._config["tls_key"] = key2
        ctx, error = appmod.load_tls_context()
        self.assertIsNone(ctx)
        self.assertIn("证书加载失败", error)

    def test_port_conflict_rejected(self):
        self._gen()
        with appmod._config_lock:
            appmod._config["https_port"] = 18099  # KELE_PORT
        ctx, error = appmod.load_tls_context()
        self.assertIsNone(ctx)
        self.assertIn("HTTPS 端口不能与 HTTP 端口相同", error)

    def test_validate_tls_path(self):
        self._gen()
        canonical, error = appmod.validate_tls_path(self.cert)
        self.assertEqual(error, "")
        self.assertEqual(canonical, os.path.realpath(self.cert))
        # 不存在的文件。
        _c, error = appmod.validate_tls_path(
            os.path.join(self.tls_dir, "nope.pem"))
        self.assertIn("证书文件不存在", error)
        # 数据目录外的路径。
        outside = "/tmp/kele-test-outside.pem"
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("x")
        try:
            _c, error = appmod.validate_tls_path(outside)
            self.assertIn("须放在 NAS 存储卷", error)
        finally:
            os.remove(outside)
        # 相对路径。
        _c, error = appmod.validate_tls_path("tls/cert.pem")
        self.assertIn("须是绝对路径", error)
        # 空表示默认。
        canonical, error = appmod.validate_tls_path("")
        self.assertEqual((canonical, error), ("", ""))

    def test_config_roundtrip(self):
        self._gen()
        with appmod._config_lock:
            appmod._config["https_port"] = 18443
        appmod.save_config()
        with open(appmod.CONFIG_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["https_port"], 18443)
        self.assertEqual(saved["tls_cert"], self.cert)
        self.assertEqual(saved["tls_key"], self.key)
        # 重新加载：文件里的值能读回来。
        with appmod._config_lock:
            appmod._config.pop("https_port", None)
            appmod._config.pop("tls_cert", None)
            appmod._config.pop("tls_key", None)
        appmod.load_config()
        self.assertEqual(appmod._config["https_port"], 18443)
        self.assertEqual(appmod._config["tls_cert"], self.cert)
        self.assertEqual(appmod._config["tls_key"], self.key)

    def test_https_status_shape(self):
        status = appmod.https_status()
        self.assertEqual(set(status.keys()), {"enabled", "port", "error"})
        self.assertIsInstance(status["enabled"], bool)
        self.assertIsInstance(status["port"], int)
        self.assertIsInstance(status["error"], str)


class TestTotp(unittest.TestCase):
    """两步验证 TOTP（1.0.12）：RFC 6238 向量、容差窗口、恢复码、改密码保留 2FA。"""

    # RFC 6238 附录 B 的 SHA1 测试向量：密钥是 ASCII
    # "12345678901234567890" 的 base32。
    RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    RFC_VECTORS = [
        (59, "287082"),
        (1111111109, "081804"),
        (1111111111, "050471"),
        (1234567890, "005924"),
        (2000000000, "279037"),
        # T=0（RFC 4226 HOTP 计数 0 的向量）：独立验算过，353404 那组
        # 记忆值与两次独立 HMAC 计算（353130）不符，故不用。
        (0, "755224"),
    ]

    def setUp(self):
        import copy
        self._saved_config = copy.deepcopy(appmod._config)
        self._saved_sessions = copy.deepcopy(appmod._sessions)
        with appmod._config_lock:
            appmod._config.pop("auth", None)
        with appmod._sessions_lock:
            appmod._sessions.clear()

    def tearDown(self):
        import copy
        with appmod._config_lock:
            appmod._config.clear()
            appmod._config.update(copy.deepcopy(self._saved_config))
        with appmod._sessions_lock:
            appmod._sessions.clear()
            appmod._sessions.update(copy.deepcopy(self._saved_sessions))

    def _seed_auth_with_totp(self, secret):
        codes, stored = appmod._new_recovery_codes()
        with appmod._config_lock:
            appmod._config["auth"] = appmod._new_auth(
                "admin", "admin", totp_secret=secret,
                recovery_codes=stored)
        appmod.save_config()
        return codes

    def test_rfc6238_vectors(self):
        for when, expect in self.RFC_VECTORS:
            self.assertEqual(
                appmod._totp_code(self.RFC_SECRET, when), expect,
                "T=%d" % when)

    def test_verify_window(self):
        # 当前步 ±1 步都接受，±2 步拒绝。
        code = appmod._totp_code(self.RFC_SECRET, 1234567890)
        self.assertTrue(appmod._totp_verify(
            self.RFC_SECRET, code, when=1234567890))
        self.assertTrue(appmod._totp_verify(
            self.RFC_SECRET, code, when=1234567890 - 30))
        self.assertTrue(appmod._totp_verify(
            self.RFC_SECRET, code, when=1234567890 + 30))
        self.assertFalse(appmod._totp_verify(
            self.RFC_SECRET, code, when=1234567890 - 60))
        self.assertFalse(appmod._totp_verify(
            self.RFC_SECRET, code, when=1234567890 + 60))

    def test_verify_rejects_bad_codes(self):
        self.assertFalse(appmod._totp_verify(
            self.RFC_SECRET, "000000", when=1234567890))
        self.assertFalse(appmod._totp_verify(
            self.RFC_SECRET, "28708", when=59))
        self.assertFalse(appmod._totp_verify(
            self.RFC_SECRET, "2870821", when=59))
        self.assertFalse(appmod._totp_verify(
            self.RFC_SECRET, "abcdef", when=59))
        self.assertFalse(appmod._totp_verify(
            self.RFC_SECRET, "", when=59))
        self.assertFalse(appmod._totp_verify(
            self.RFC_SECRET, None, when=59))
        self.assertFalse(appmod._totp_verify("!!!not-base32!!!", "123456"))

    def test_new_secret_format(self):
        import base64 as _b64
        s1 = appmod._new_totp_secret()
        s2 = appmod._new_totp_secret()
        self.assertNotEqual(s1, s2)
        self.assertEqual(len(s1), 32)  # 160 位 base32，不带 = 填充
        self.assertEqual(len(_b64.b32decode(s1)), 20)
        # 小写密钥也能解（验证器 App 有时给小写）。
        self.assertEqual(
            appmod._totp_code(s1.lower(), 1234567890),
            appmod._totp_code(s1, 1234567890))

    def test_totp_uri(self):
        uri = appmod._totp_uri("admin", "ABCDEFGH")
        self.assertTrue(uri.startswith("otpauth://totp/"))
        self.assertIn("secret=ABCDEFGH", uri)
        self.assertIn("issuer=", uri)
        self.assertIn("admin", uri)

    def test_recovery_codes_format_and_hash(self):
        codes, stored = appmod._new_recovery_codes()
        self.assertEqual(len(codes), 10)
        self.assertEqual(len(set(codes)), 10)  # 不重复
        for code in codes:
            self.assertRegex(code, r"^\d{4}-\d{4}$")
        for digest in stored:
            self.assertEqual(len(digest), 64)  # sha256 hex
        # 存的只能是哈希：完整恢复码（带/不带横线）绝不能以明文出现。
        # 注意：只查前 4 位没用，4 位十六进制串随机撞进 64 位哈希是常事。
        self.assertNotIn(codes[0], json.dumps(stored))
        self.assertNotIn(codes[0].replace("-", ""), json.dumps(stored))

    def test_recovery_code_consume_once(self):
        codes = self._seed_auth_with_totp(self.RFC_SECRET)
        first, second = codes[0], codes[1]
        self.assertTrue(appmod._recovery_code_valid(first))
        self.assertTrue(appmod._consume_recovery_code(first))
        # 用过即失效，别的码还能用。
        self.assertFalse(appmod._recovery_code_valid(first))
        self.assertFalse(appmod._consume_recovery_code(first))
        self.assertTrue(appmod._recovery_code_valid(second))
        # 带不带横线都能用；错码不行。
        self.assertTrue(appmod._consume_recovery_code(
            second.replace("-", "")))
        self.assertFalse(appmod._recovery_code_valid("0000-0000"))
        self.assertFalse(appmod._consume_recovery_code("not-a-code"))
        # 消耗后已存盘。
        with open(appmod.CONFIG_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(len(saved["auth"]["recovery_codes"]), 8)

    def test_totp_status_and_enabled(self):
        self.assertFalse(appmod._totp_enabled())
        self.assertEqual(appmod._totp_status(),
                         {"enabled": False, "recovery_codes_left": 0})
        self._seed_auth_with_totp(self.RFC_SECRET)
        self.assertTrue(appmod._totp_enabled())
        status = appmod._totp_status()
        self.assertTrue(status["enabled"])
        self.assertEqual(status["recovery_codes_left"], 10)

    def test_change_password_preserves_totp(self):
        # 改密码不影响 2FA 开关与恢复码（1.0.12 要求）。
        self._seed_auth_with_totp(self.RFC_SECRET)
        appmod.set_auth("admin", "newpass123")
        self.assertTrue(appmod.verify_login("admin", "newpass123"))
        self.assertTrue(appmod._totp_enabled())
        self.assertEqual(appmod._totp_status()["recovery_codes_left"], 10)
        with open(appmod.CONFIG_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["auth"]["totp_secret"], self.RFC_SECRET)
        self.assertEqual(len(saved["auth"]["recovery_codes"]), 10)

    def test_old_auth_without_totp_fields_gets_defaults(self):
        # 旧版 config 的 auth 没有 2FA 字段：读入后补默认，不启用。
        old_auth = {"username": "admin",
                    "salt": "0" * 32,
                    "password_hash": "1" * 64}
        with open(appmod.CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump({"book_folder": FIXTURES, "auth": old_auth}, fh)
        with appmod._config_lock:
            appmod._config.clear()
            appmod._config["book_folder"] = ""
        appmod.load_config()
        auth = appmod._config.get("auth")
        self.assertTrue(appmod._valid_auth(auth))
        self.assertEqual(auth.get("totp_secret"), "")
        self.assertEqual(auth.get("recovery_codes"), [])
        self.assertFalse(appmod._totp_enabled())


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        _cleanup_fake_vol()
        shutil.rmtree(DATA_DIR, ignore_errors=True)

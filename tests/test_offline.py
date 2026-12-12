"""Offline tests: no network, no browser, no NTULearn account. Run: python -m unittest discover tests"""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ntu_dl import auth, blackboard, config, files, manifest, videos, zoom  # noqa: E402


def item(handler, title="t", path=(), **extra):
    return {"id": f"_{abs(hash((handler, title))) % 10**6}_1", "contentHandler": handler, "title": title, "_path": list(path), **extra}


class NamesAndPaths(unittest.TestCase):
    def test_safe_name_unchanged_from_v01(self):
        self.assertEqual(config.safe_name("Week 1: Intro & Setup?"), "Week 1_ Intro _ Setup")
        self.assertEqual(config.safe_name("ultraDocumentBody"), "unnamed")

    def test_folder_name_is_windows_legal(self):
        self.assertEqual(config.folder_name('26S2-CA6115-AI IN BANKING & FINANCE'), "26S2-CA6115-AI IN BANKING & FINANCE")
        self.assertEqual(config.folder_name('a:b/c*d?'), "a_b_c_d_")

    def test_fit_path_shortens_only_on_windows(self):
        long = Path(tempfile.gettempdir()) / ("x" * 300 + ".pdf")
        self.assertEqual(config.fit_path(long), long) if not config.WINDOWS else None
        with mock.patch.object(config, "WINDOWS", True):
            short = config.fit_path(long)
            self.assertLessEqual(len(str(short.resolve())), config.WINDOWS_PATH_LIMIT)
            self.assertEqual(short.suffix, ".pdf")
            self.assertEqual(short, config.fit_path(long))  # deterministic, so reruns find the file

    def test_venv_python_per_platform(self):
        with mock.patch.object(config, "WINDOWS", True):
            self.assertEqual(config.venv_python(Path("v")).as_posix(), "v/Scripts/python.exe")
        with mock.patch.object(config, "WINDOWS", False):
            self.assertEqual(config.venv_python(Path("v")).as_posix(), "v/bin/python")

    def test_env_overrides_config_file(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"NTU_CONFIG": f"{d}/c.json", "NTU_AUTH_MODE": "cookies"}):
            config.save(auth_mode="profile", courses=[{"id": "_1_1"}])
            self.assertEqual(config.get("auth_mode"), "cookies")
            self.assertEqual(config.courses(), [{"id": "_1_1"}])


    @unittest.skipUnless(sys.platform == "win32", "real Windows path limit")
    def test_windows_long_path_including_temp_file(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / ("f" * 60) / ("g" * 60)
            folder.mkdir(parents=True)
            target = config.fit_path(folder / ("x" * 200 + ".mp4"))
            part = target.with_name(target.name + ".part")
            part.write_bytes(b"ok")
            part.replace(target)
            self.assertEqual(target.read_bytes(), b"ok")

    def test_windows_reserved_names_and_deep_folders(self):
        with mock.patch.object(config, "WINDOWS", True):
            self.assertEqual(config.fit_path(Path("CON.pdf")).name, "_CON.pdf")
            with self.assertRaises(OSError):
                config.fit_path(Path("/" + "d" * 300) / "a.pdf")

    def test_redact_removes_tokens(self):
        text = config.redact("fail https://cdn/p/1/playManifest/ks/SECRET1/a.m3u8?x=SECRET2 https://ntu-sg.zoom.us/rec/share/a?pwd=SECRET3")
        self.assertNotIn("SECRET", text)


class Manifest(unittest.TestCase):
    def test_merge_keeps_deleted_extra_fields_and_marks_offline(self):
        old = [{"id": "a", "status": "deleted_silent_recording", "note": "user removed"},
               {"id": "b", "status": "cached", "custom": 1}, {"id": "c", "status": "cached"}]
        new = [{"id": "a", "status": "downloaded"}, {"id": "b", "status": "cached", "bytes": 5}, {"id": "d", "status": "downloaded"}]
        merged = {e["id"]: e for e in manifest.merge(old, new, lambda e: e["id"])}
        self.assertEqual(merged["a"]["status"], "deleted_silent_recording")
        self.assertEqual((merged["b"]["custom"], merged["b"]["bytes"], merged["b"]["online"]), (1, 5, True))
        self.assertFalse(merged["c"]["online"])
        self.assertIn("d", merged)

    def test_backup_rotation_and_atomic_save(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "course_manifest.json"
            manifest.save(path, {"files": []})
            self.assertIsNotNone(manifest.backup(path, {"files": []}))
            self.assertEqual(manifest.load(path), {"files": []})
            self.assertEqual([p.name for p in Path(d).glob(".ntu-*")], [])


class Discovery(unittest.TestCase):
    def test_files_attachments_and_embedded(self):
        body = '<a href="/bbcswebdav/x/data.csv" data-bbfile="{&quot;linkName&quot;:&quot;data.csv&quot;}">data</a>'
        items = [item("resource/x-bb-file", "Slides", ["Week 1"], contentDetail={"resource/x-bb-file": {"file": {"fileName": "L1.pdf", "permanentUrl": "/bbcswebdav/L1.pdf"}}}),
                 item("resource/x-bb-document", "Lab", ["Week 2"], body={"rawText": body})]
        found = files.discover(items)
        self.assertEqual([(f["file_name"], f["folder"]) for f in found], [("L1.pdf", "Week 1"), ("data.csv", "Week 2")])
        self.assertTrue(found[0]["url"].startswith("https://ntulearn.ntu.edu.sg/"))

    def test_gallery_recognised_by_type_not_title(self):
        launch = {"launchLink": "/webapps/blackboard/execute/blti/launchPlacement?x=1"}
        items = [item("resource/x-bb-bltiplacement-NewUCVGalleryLTI_1_1", "Recorded Lectures", contentDetail={"resource/x-bb-bltiplacement-NewUCVGalleryLTI_1_1": launch}),
                 item("resource/x-bb-blti-link", "Lecture 1", contentDetail={"resource/x-bb-blti-link": launch})]
        self.assertEqual([(e["title"], e["gallery"]) for e in videos.lti_entries(items)], [("Recorded Lectures", True), ("Lecture 1", False)])

    def test_zoom_passcode_variants(self):
        for text in ("Passcode: a1@B", "Please use the password.\nPasscode : a1@B", "Passcode：a1@B",
                     "Access Passcode: a1@B", "Password : a1@B", "密码：a1@B，请勿转发。",
                     "Meeting Password: zz9 Recording Passcode: a1@B", "Password:\nPasscode: a1@B"):
            it = item("resource/x-bb-externallink", "Week 1", ["Zoom recordings"], description=text,
                      contentDetail={"resource/x-bb-externallink": {"url": "https://ntu-sg.zoom.us/rec/share/abc"}})
            self.assertEqual(zoom.links([it])[0]["_passcode"], "a1@B", text)


    def test_items_no_step_handles_are_reported(self):
        import ntu
        link = lambda url: {"resource/x-bb-externallink": {"url": url}}  # noqa: E731
        items = [item("resource/x-bb-folder", "Week 1"), item("resource/x-bb-file", "a.pdf"),
                 item("resource/x-bb-externallink", "Zoom", contentDetail=link("https://ntu-sg.zoom.us/rec/share/x")),
                 item("resource/x-bb-externallink", "Kaggle", contentDetail=link("https://www.kaggle.com/code/x")),
                 item("resource/x-bb-asmt-test-link", "Quiz")]
        launch = {"resource/x-bb-blti-link": {"launchLink": "/x"}}
        items += [item("resource/x-bb-blti-link", "Lecture", contentDetail=launch),
                  item("resource/x-bb-bltiplacement-Turnitin", "Turnitin"),
                  item("resource/x-bb-externallink", "Broken", contentDetail=link("https://[bad"))]
        self.assertEqual([i["title"] for i in ntu._not_handled(items, videos.lti_entries(items), blackboard, zoom)],
                         ["Kaggle", "Quiz", "Turnitin", "Broken"])

    def test_ambiguous_passcodes_are_left_to_the_user(self):
        self.assertIsNone(zoom.passcode_in("Passcode: a1 ... Passcode: b2"))
        self.assertEqual(zoom.passcode_in("Passcode: a1 (repeat) Passcode: a1"), "a1")


class Collisions(unittest.TestCase):
    def test_same_file_name_in_same_folder_gets_distinct_paths(self):
        claimed = {}
        a = {"content_id": "_1_1", "file_name": "Lab.ipynb", "title": "Lab", "folder": "Week 1"}
        b = {"content_id": "_2_1", "file_name": "Lab.ipynb", "title": "Lab", "folder": "Week 1"}
        pa, pb = files._target(Path("c"), a, claimed), files._target(Path("c"), b, claimed)
        self.assertNotEqual(pa, pb)
        self.assertEqual(pb.name, "Lab (2_1).ipynb")
        self.assertEqual(files._target(Path("c"), {**a, "folder": "", "file_name": "course_pages.md"}, {}).name, "course_pages (1_1).md")

    def test_zoom_share_query_never_stored(self):
        it = item("resource/x-bb-externallink", "Week 9", ["Zoom"], description="Passcode: x",
                  contentDetail={"resource/x-bb-externallink": {"url": "https://ntu-sg.zoom.us/rec/share/abc?pwd=SECRET"}})
        link = zoom.links([it])[0]
        self.assertEqual(link["share_url"], "https://ntu-sg.zoom.us/rec/share/abc")
        self.assertFalse(zoom.is_zoom("https://zoom.us.evil.example/rec/share/abc"))
        self.assertFalse(zoom.is_zoom("http://ntu-sg.zoom.us/rec/share/abc"))


class Ownership(unittest.TestCase):
    def test_path_shared_by_two_old_entries_is_trusted_for_neither(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "c").mkdir()
            (ws / "c" / "Lab.ipynb").write_text("x")
            old = [{"content_id": "_1_1", "file_name": "Lab.ipynb", "local_path": "c/Lab.ipynb"},
                   {"content_id": "_2_1", "file_name": "Lab.ipynb", "local_path": "c/Lab.ipynb"}]
            owned = manifest.owners(old, files.key, ws)
            self.assertIsNone(manifest.local_file(old[0], ws, owned, files.key(old[0])))
            new = manifest.claim(ws / "c" / "Lab.ipynb", files.key(old[0]), "1_1", owned)
            self.assertEqual(new.name, "Lab (1_1).ipynb")

    def test_several_same_name_attachments_in_one_page_all_get_distinct_paths(self):
        owned, paths = {}, set()
        for name in ("Lab+A.pdf", "Lab@A.pdf", "Lab#A.pdf"):
            meta = {"content_id": "_5_1", "file_name": name, "title": name, "folder": ""}
            paths.add(files._target(Path("c"), meta, owned))
        self.assertEqual(len(paths), 3)

    def test_archive_outside_workspace_is_stored_absolute(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as archive, \
                mock.patch.dict(os.environ, {"NTU_WORKSPACE": ws}):
            inside, outside = Path(ws) / "learn" / "a.pdf", Path(archive) / "a.pdf"
            self.assertEqual(config.stored_path(inside), str(Path("learn") / "a.pdf"))
            self.assertEqual(config.stored_path(outside), str(outside.resolve()))

    def test_keyless_old_entries_are_kept(self):
        old = [{"note": "hand-written A"}, {"file_name": "slides.pdf", "folder": "W1", "status": "deleted_by_me"},
               {"file_name": "slides.pdf", "folder": "W2"}, {"content_id": "x", "file_name": "f", "status": "cached"}]
        merged = manifest.merge(old, [], files.key)
        self.assertEqual(len(merged), 4)
        self.assertIn("deleted_by_me", [e.get("status") for e in merged])

    def test_old_zoom_passcodes_and_queries_are_dropped(self):
        cleaned = zoom._clean([{"share_url": "https://ntu-sg.zoom.us/rec/share/a?pwd=S", "passcode": "S", "title": "W1"}])
        self.assertEqual(cleaned, [{"share_url": "https://ntu-sg.zoom.us/rec/share/a", "title": "W1"}])


class CookieErrors(unittest.TestCase):
    def _load_with(self, exc, platform="darwin", windows=False):
        fake = types.SimpleNamespace(chrome=mock.Mock(side_effect=exc))
        with mock.patch.dict(sys.modules, {"browser_cookie3": fake}), mock.patch.object(config, "WINDOWS", windows), \
                mock.patch.object(sys, "platform", platform), mock.patch.dict(os.environ, {"NTU_BROWSER": "chrome"}):
            with self.assertRaises(config.AuthError) as ctx:
                auth.browser_cookies()
        return str(ctx.exception)

    def test_macos_permission_points_to_full_disk_access(self):
        self.assertIn("Full Disk Access", self._load_with(PermissionError(1, "Operation not permitted")))

    def test_windows_app_bound_encryption_points_to_profile(self):
        self.assertIn("app-bound", self._load_with(ValueError("v20 decrypt failed"), "win32", True))

    def test_windows_locked_database(self):
        self.assertIn("Close chrome", self._load_with(RuntimeError("database is locked"), "win32", True))


if __name__ == "__main__":
    unittest.main()

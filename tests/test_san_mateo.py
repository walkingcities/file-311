import io
import json
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/san-mateo/scripts"
sys.path.insert(0, str(SCRIPTS))
import sanmateo311 as city
from portal import Portal, TOKEN, catalog

# Small public-form fixtures retain Catalis field names and serialization types.
TOKEN_FIELD = f'<input name="{TOKEN}" value="fixture-token">'
FORM = TOKEN_FIELD + """
<input id="reqentry-user-signed-in" value="False"><input id="reqentry-instance-id" value="">
<input id="reqentry-default-city-id" value="2"><input id="reqentry-file-types" value="png,txt">
<input id="reqentry-max-file-count" value="5"><input id="reqentry-max-file-size" value="32">
<input id="reqentry-max-file-total-size" value="64">
<div data-section="request">
<input name="typeId" data-type="number" required><input name="typeName">
<textarea name="comments" required></textarea>
<input name="latitude" data-type="number"><input name="longitude" data-type="number">
<input name="streetId" data-type="number"><input name="cityId" data-type="number"><input name="crossStreetId" data-type="number"><input name="streetNumber">
</div><div data-section="submitter">
<input name="email" type="email" required><input name="phone">
<input type="checkbox" name="notifyPhoneSms"><input type="checkbox" checked name="notifyEmail">
</div>"""
PICKER = """<ul><li class="mldd-category-parent"><span>Lighting</span><ul>
<li class="mldd-option" data-id="370"><span>Street Light Repair</span></li></ul></li>
<li class="mldd-option" data-id="305"><span>Support</span></li></ul>"""
CUSTOM = """<label for="uc_2">Which service?</label><select id="uc_2" name="uc_2" data-id="2" required>
<option value=""></option><option value="desk">Front desk</option></select>
<input type="checkbox" name="uc_3" data-id="3">"""


class FilingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        state = patch.object(city, "STATE", self.root / "state")
        state.start()
        self.addCleanup(state.stop)
        self.portal = Portal()
        self.transport = MagicMock()
        self.transport.open.side_effect = self.handle
        self.portal.http = self.transport
        self.posts = []
        self.upload_error = False
        self.create_error = None
        self.signed = False
        self.available = True
        self.inside = True
        self.types = catalog(PICKER)

    def handle(self, req, timeout):
        if isinstance(req, str):
            url = urlsplit(req)
            data = None
        else:
            url = urlsplit(req.full_url)
            data = req.data
        path = url.path.removeprefix("/311/")
        query = parse_qs(url.query)
        if data is not None:
            if path == "api/v1/file/add":
                body = data.read()
                self.posts.append((path, body))
                return io.BytesIO(json.dumps({"files": [{"fileName": "photo.png"}],
                                              "errors": ["rejected"] if self.upload_error else []}).encode())
            self.posts.append((path, parse_qs(data.decode())))
        if path == "account/signin":
            self.signed = data is not None
            return io.BytesIO(TOKEN_FIELD.encode())
        if path == "request/add":
            return io.BytesIO(FORM.replace("False", str(self.signed)).encode())
        if path == "api/v1/type/list":
            return io.BytesIO((PICKER if self.available else PICKER.replace('data-id="370"', 'data-id="400"')).encode())
        if path == "api/type/customfields":
            return io.BytesIO(CUSTOM.encode() if query["typeId"] == ["305"] else b"")
        if path == "api/v1/request/add" and self.create_error:
            raise self.create_error
        result = {
            "api/v1/map/geocode": {"cityId": 2, "id": 128, "name": "W 20th Ave", "streetNumber": "330",
                                   "latitude": 37.54, "longitude": -122.31},
            "api/v1/map/insideboundaries": {"inside": self.inside},
            "api/v1/request/validate": {"insideBounds": True, "locationRequired": False},
            "api/v1/file/get": None,
            "api/v1/type/prompt": {"publicPrompt": "City request"}, "api/v1/notice/match": [],
            "api/v1/submitter/smsstatus": {"blackListed": []},
            "api/v1/request/add": {"id": 25, "token": "sample", "emailRequiresVerification": True},
        }[path]
        return io.BytesIO(json.dumps(result).encode())

    def prepare(self, **kwargs):
        args = dict(type="broken street light", photo=None, pin=None, address="330 W 20th Ave",
                    attach=[], answers={}, account=None, comments="Light is out", contact={"email": "a@example.invalid"})
        return city.prepare(Namespace(**(args | kwargs)), self.portal, self.types)

    def test_packaged_catalog(self):
        rows = json.loads((city.SKILL / "catalog.json").read_text())["types"]
        self.assertEqual(len(rows), 86)
        for row in rows:
            self.assertEqual(city.resolve(rows, str(row["id"])), row)
        self.assertEqual(city.resolve(rows, "broken street light")["id"], 370)
        with self.assertRaises(ValueError):
            city.resolve(rows, "Traffic Signals and Lighting")

    def test_preview_confirm_and_repeat(self):
        photo = self.root / "photo.png"
        photo.write_bytes(b"original")
        draft = self.prepare(attach=[photo], pin=[37.555, -122.32])
        self.assertEqual(self.posts, [])
        photo.write_bytes(b"changed")
        result = city.submit(draft["draft"], self.portal)
        self.assertEqual(result["url"], "https://sanmateoca.qscend.com/311/request/view/sample")
        self.assertEqual(city.submit(draft["draft"], self.portal), result)
        self.assertEqual(len(self.posts), 2)
        self.assertIn(b"original", self.posts[0][1])
        body = self.posts[1][1]
        self.assertEqual(body[TOKEN], ["fixture-token"])
        self.assertEqual(json.loads(body["json"][0]), draft["payload"])
        self.assertEqual(draft["payload"]["request"]["latitude"], 37.555)

    def test_no_confirmation(self):
        with patch.object(sys, "argv", ["client", "submit", "--draft", "abc"]), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                city.main()

    def test_missing_invalid_and_valid_custom_answers(self):
        for answers in ({}, {"uc_2": "absent"}, {"uc_2": "desk", "uc_3": "false"}):
            with self.assertRaises(ValueError):
                self.prepare(type="305", answers=answers)
        preview = self.prepare(type="305", answers={"uc_2": "desk", "uc_3": False})
        self.assertEqual(preview["payload"]["request"]["customFields"], [{"key": 2, "value": "desk"}, {"key": 3, "value": False}])

    def test_signed_in_sms(self):
        with patch.dict("os.environ", SANMATEO311_PASSWORD="fixture-password"):
            draft = self.prepare(account="a@example.invalid", contact={"email": "a@example.invalid", "phone": "650-555-0100", "notifyPhoneSms": True})
            city.submit(draft["draft"], self.portal)
        self.assertEqual([p for p, _ in self.posts], ["account/signin", "account/signin", "api/v1/submitter/smsstatus", "api/v1/request/add"])
        self.assertNotIn("fixture-password", (city.STATE / draft["draft"] / "preview.json").read_text())

    def test_recheck_location_and_type(self):
        draft = self.prepare()["draft"]
        self.inside = False
        with self.assertRaisesRegex(ValueError, "outside"):
            city.submit(draft, self.portal)
        self.inside = True
        self.available = False
        with self.assertRaises(ValueError):
            city.submit(draft, self.portal)
        self.assertFalse(self.posts)

    def test_upload_limits_and_rejection(self):
        paths = [self.root / f"{i}.txt" for i in range(6)]
        for p in paths:
            p.write_text("ok")
        self.assertEqual(len(self.prepare(attach=paths[:5])["attachments"]), 5)
        with self.assertRaises(ValueError):
            self.prepare(attach=paths)
        paths[0].write_bytes(bytes(33))
        with self.assertRaises(ValueError):
            self.prepare(attach=paths[:1])
        photo = self.root / "photo.png"
        photo.write_bytes(b"ok")
        draft = self.prepare(attach=[photo])
        self.upload_error = True
        with self.assertRaisesRegex(ValueError, "accept every"):
            city.submit(draft["draft"], self.portal)
        self.assertEqual([p for p, _ in self.posts], ["api/v1/file/add"])

    def test_expired_session_and_uncertain_create(self):
        draft = self.prepare()["draft"]
        self.create_error = HTTPError("", 403, "expired", {}, None)
        with self.assertRaisesRegex(ValueError, "403"):
            city.submit(draft, self.portal)
        self.create_error = TimeoutError()
        with self.assertRaisesRegex(ValueError, "unknown"):
            city.submit(draft, self.portal)
        with self.assertRaisesRegex(ValueError, "attempted"):
            city.submit(draft, self.portal)
        self.assertEqual(len(self.posts), 2)

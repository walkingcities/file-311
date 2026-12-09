"""Read the Catalis resident form and use its session-scoped HTTP endpoints."""
import http.cookiejar
import json
import mimetypes
import shutil
import tempfile
import uuid
from html.parser import HTMLParser
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPCookieProcessor, Request
from xml.etree.ElementTree import Element, SubElement

ROOT = "https://sanmateoca.qscend.com/311/"
API = "api/v1/"
TOKEN = "__forgeryPreventionToken__"


class Markup(HTMLParser):
    """Small searchable tree for the portal's form and HTML fragment responses."""
    void = set("area base br col embed hr img input link meta param source track wbr".split())

    def __init__(self, source):
        super().__init__()
        self.root = Element("root")
        self.stack = [self.root]
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = SubElement(self.stack[-1], tag, {k: v or "" for k, v in attrs})
        if tag not in self.void:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.void:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        node = self.stack[-1]
        if len(node):
            node[-1].tail = (node[-1].tail or "") + data
        else:
            node.text = (node.text or "") + data


def words(node):
    return " ".join(" ".join(node.itertext()).split())


def catalog(source):
    rows = []
    def collect(node, group):
        if node.tag == "li":
            label = words(node.find("span"))
            if node.get("class") == "mldd-option":
                rows.append({"id": int(node.get("data-id")), "name": label, "group": group})
            else:
                group = label
        for child in node:
            collect(child, group)
    collect(Markup(source).root, "")
    if not rows:
        raise ValueError("The portal returned an empty catalog.")
    return rows


def fields(node):
    labels = {x.get("for"): words(x) for x in node.iter("label")}
    result = {}
    for el in node.iter():
        name = el.get("name")
        if not name or el.tag not in ("input", "textarea", "select") or "data-no-collect" in el.attrib:
            continue
        kind = el.get("type", el.tag)
        options = {o.get("value", words(o)): words(o) for o in el.iter("option")}
        default = el.get("value", "")
        if kind == "checkbox":
            default = "checked" in el.attrib
        elif kind == "select" and options:
            default = next((o.get("value", words(o)) for o in el.iter("option") if "selected" in o.attrib), next(iter(options)))
        elif kind == "textarea":
            default = el.text or ""
        field = {"label": labels.get(el.get("id")) or name, "type": kind, "default": default,
                 "required": "required" in el.attrib or el.get("data-required") == "required",
                 "options": options, "max": int(el.get("maxlength") or 0),
                 "pattern": el.get("pattern"), "number": el.get("data-type") == "number", "key": el.get("data-id")}
        if kind == "radio":
            field = result.get(name, dict(field, default="", options={}))
            field["options"][el.get("value")] = labels.get(el.get("id"), el.get("value"))
            if "checked" in el.attrib:
                field["default"] = el.get("value")
        result[name] = field
    return result


class Portal:
    def __init__(self):
        self.http = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.http.addheaders = [("User-Agent", "file-311/1.0"), ("Accept", "*/*")]

    def read(self, path, params=None):
        if params:
            path += "?" + urlencode(params)
        with self.http.open(ROOT + path, timeout=40) as response:
            return response.read().decode("utf-8-sig")

    def post(self, path, params):
        request = Request(ROOT + path, data=urlencode(params).encode())
        with self.http.open(request, timeout=60) as response:
            return response.read().decode("utf-8-sig")

    def api(self, path, **params):
        return json.loads(self.read(API + path, params))

    def types(self):
        return catalog(self.read(API + "type/list", dict(output="html", legacy="false", q="", webform="")))

    def form(self, login=None):
        if login:
            signin = Markup(self.read("account/signin")).root
            self.post("account/signin", {**login, TOKEN: token(signin)})
        form = Markup(self.read("request/add")).root
        settings = {el.get("id")[9:]: el.get("value", "") for el in form.iter("input")
                    if (el.get("id") or "").startswith("reqentry-")}
        if login and settings.get("user-signed-in", "").lower() != "true":
            raise ValueError("City sign-in was unsuccessful. Check your account in My San Mateo.")
        sections = {"request": {}, "submitter": {}}
        for el in form.iter():
            if el.get("data-section") in sections:
                sections[el.get("data-section")].update(fields(el))
        return token(form), settings, sections

    def detail(self, type_id):
        prompt = self.api("type/prompt", id=type_id)
        controls = Markup(self.read("api/type/customfields", {"typeId": type_id})).root
        return words(Markup(prompt.get("publicPrompt") or "").root), fields(controls)

    def upload(self, attachments):
        boundary = uuid.uuid4().hex
        with tempfile.TemporaryFile() as body:
            def part(header):
                body.write(("--" + boundary + "\r\n" + header + "\r\n\r\n").encode())
            for name, value in {"parent": "0", "source": "1", "outputErrors": "true"}.items():
                part(f'Content-Disposition: form-data; name="{name}"')
                body.write((value + "\r\n").encode())
            for path in attachments:
                name = path.name
                if any(ch in name for ch in '\r\n"\\'):
                    raise ValueError("Rename the attachment to remove quotes, backslashes or line breaks.")
                mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
                part(f'Content-Disposition: form-data; name="{name}"; filename="{name}"\r\nContent-Type: {mime}')
                with path.open("rb") as source:
                    shutil.copyfileobj(source, body)
                body.write(b"\r\n")
            body.write(("--" + boundary + "--\r\n").encode())
            size = body.tell()
            body.seek(0)
            headers = {"Content-Type": "multipart/form-data; boundary=" + boundary, "Content-Length": str(size)}
            with self.http.open(Request(ROOT + API + "file/add", data=body, headers=headers), timeout=180) as response:
                result = json.load(response)
        names = {f["fileName"].casefold() for f in result.get("files", [])}
        if result.get("errors") or names != {p.name.casefold() for p in attachments}:
            raise ValueError("The portal did not accept every attachment: " + str(result.get("errors", [])))


def token(form):
    field = form.find(f".//input[@name='{TOKEN}']")
    if field is None or not field.get("value"):
        raise ValueError("The portal did not return a filing session token.")
    return field.get("value")

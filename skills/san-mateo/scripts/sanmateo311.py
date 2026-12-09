"""Prepare and file City of San Mateo requests through its resident HTTP API."""
import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote

from portal import API, ROOT, TOKEN, Portal

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL.parent / "file-311-common"))
from photo import jpeg_for_upload, photo_location

STATE = Path.home() / ".config/sanmateo311"
STREETLIGHT = {"broken street light", "street light out", "streetlight outage", "flickering streetlight", "broken streetlight"}


def resolve(types, query):
    query = query.strip().casefold()
    if query in STREETLIGHT:
        query = "street light repair"
    matches = [t for t in types if query in (str(t["id"]), t["name"].casefold())]
    if len(matches) != 1:
        raise ValueError("Choose an exact selectable type or its numeric ID using list.")
    return matches[0]


def credentials(email):
    if not email:
        return None
    password = os.environ.get("SANMATEO311_PASSWORD")
    if not password:
        import getpass
        password = getpass.getpass("My San Mateo password: ")
    return {"email": email, "password": password}


def locate(portal, query):
    if not query:
        return {}, ""
    place = portal.api("map/geocode", address=query) or {}
    point = {k: place.get(k) for k in ("latitude", "longitude")}
    if re.fullmatch(r"\s*-?[\d.]+\s*,\s*-?[\d.]+\s*", query):
        point = dict(zip(point, map(float, query.split(","))))
    if any(v is None or not math.isfinite(v) for v in point.values()):
        raise ValueError("The city could not locate that address. Supply a map pin.")
    if portal.api("map/insideboundaries", **point).get("inside") is not True:
        raise ValueError("The location is outside the City of San Mateo.")
    street = " ".join(str(place[k]) for k in ("streetNumber", "name") if place.get(k))
    if place.get("crossStreetName"):
        street += " & " + place["crossStreetName"]
    return {**point, "streetId": place.get("id", 0), "cityId": place.get("cityId", 0),
            "streetNumber": place.get("streetNumber") or "", "crossStreetId": place.get("crossStreetId", 0)}, street


def collect(schema, values, anonymous=False):
    unknown = values.keys() - schema.keys()
    if unknown:
        raise ValueError("Fields unavailable on the current form: " + ", ".join(sorted(unknown)))
    result = {"customFields": []}
    for name, field in schema.items():
        value = values.get(name, field["default"])
        if field["type"] == "checkbox":
            if not isinstance(value, bool):
                raise ValueError(f"{name} requires true or false.")
        elif field["number"]:
            value = value or 0
        elif not isinstance(value, str):
            raise ValueError(f"{name} requires text.")
        if field["required"] and not value and not anonymous:
            raise ValueError(f"Required field: {name} ({field['label']})")
        if value and field["type"] == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+", value):
            raise ValueError(f"Invalid email address for {name}.")
        if value and field.get("pattern") and not re.fullmatch(field["pattern"], value):
            raise ValueError(f"{name} does not match the city form's expected format.")
        if field["options"] and value not in field["options"]:
            raise ValueError(f"Invalid choice for {name}. Run show to see available values.")
        if isinstance(value, str) and field["max"] and len(value) > field["max"]:
            raise ValueError(f"{name} exceeds {field['max']} characters.")
        if field["key"] and name.startswith("uc_"):
            result["customFields"].append({"key": int(field["key"]), "value": value})
        else:
            result[name] = value
    return result


def build(portal, spec):
    csrf, settings, sections = portal.form(credentials(spec["account"]))
    issue = resolve(portal.types(), str(spec["type"]))
    prompt, questions = portal.detail(issue["id"])
    sections["request"].update(questions)
    location, address = locate(portal, spec["location"])
    point = {k: location[k] for k in ("latitude", "longitude") if k in location}
    rules = portal.api("request/validate", typeId=issue["id"], **point)
    if rules.get("insideBounds") is not True or rules.get("locationRequired") or rules.get("errorMessage"):
        raise ValueError(rules.get("errorMessage") or "The city requires a different location.")
    answers = spec["answers"]
    if answers.keys() - questions.keys():
        raise ValueError("A custom question changed or is unknown. Run show again.")
    request = collect(sections["request"], {**answers, **location, "typeId": issue["id"],
                      "typeName": issue["name"], "comments": spec["comments"]})
    request["cityId"] = request.get("cityId") or int(settings["default-city-id"])
    contact = collect(sections["submitter"], spec["contact"], rules.get("allowAnonymousSubmission", False))
    for flag, number in (("notifyPhoneSms", "phone"), ("notifyAltSms", "altPhone"),
                         ("notifyPhoneVoice", "phone"), ("notifyAltVoice", "altPhone"), ("notifyEmail", "email")):
        if contact.get(flag) and not contact.get(number):
            if flag == "notifyEmail" and number not in spec["contact"] and rules.get("allowAnonymousSubmission"):
                contact[flag] = False
            else:
                raise ValueError(f"{flag} requires {number}.")
    payload = {"request": request, "submitter": contact}
    preview = {"type": issue, "prompt": prompt, "address": address, "account": spec["account"],
               "questions": {name: f["label"] for name, f in questions.items()},
               "notices": portal.api("notice/match", requestTypeId=issue["id"], **point),
               "payload": payload}
    return preview, csrf, settings


def validate_files(paths, settings):
    allowed = set(settings["file-types"].lower().split(","))
    if len(paths) > int(settings["max-file-count"]):
        raise ValueError("Too many attachments for the city form.")
    if len({p.name.casefold() for p in paths}) != len(paths):
        raise ValueError("Attachments must have distinct filenames.")
    total = 0
    for path in paths:
        size = path.stat().st_size
        if not path.is_file() or path.suffix.lower()[1:] not in allowed or size > int(settings["max-file-size"]):
            raise ValueError(f"The portal does not accept this attachment: {path.name}")
        total += size
    if total > int(settings["max-file-total-size"]):
        raise ValueError("Attachments exceed the portal's combined size limit.")


def fingerprint(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"name": path.name, "bytes": path.stat().st_size, "sha256": digest.hexdigest()}


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        json.dump(data, out, indent=2)
    os.replace(out.name, path)


def prepare(args, portal, types):
    location = args.address
    if args.pin:
        location = ",".join(map(str, args.pin))
    if args.photo and not location:
        location = ",".join(map(str, photo_location(args.photo)))
    spec = {"type": resolve(types, args.type)["id"], "comments": args.comments, "location": location,
            "account": args.account, "answers": args.answers, "contact": args.contact}
    preview, _, settings = build(portal, spec)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    draft = STATE / uuid.uuid4().hex
    draft.mkdir(mode=0o700)
    try:
        folder = draft / "files"
        folder.mkdir(mode=0o700)
        paths = []
        for raw in ([args.photo] if args.photo else []) + args.attach:
            source = Path(raw).expanduser()
            if source.suffix.lower() in (".heif", ".heic"):
                with tempfile.TemporaryDirectory() as tmp:
                    converted = jpeg_for_upload(str(source), tmp)
                    dest = folder / (source.stem + ".jpg")
                    if dest.exists():
                        raise ValueError("Duplicate attachment filename.")
                    shutil.copyfile(converted, dest)
            else:
                dest = folder / source.name
                if dest.exists():
                    raise ValueError("Duplicate attachment filename.")
                shutil.copyfile(source, dest)
            paths.append(dest)
        validate_files(paths, settings)
        preview["attachments"] = [fingerprint(p) for p in paths]
        save(draft / "preview.json", {"spec": spec, "preview": preview})
    except BaseException:
        shutil.rmtree(draft)
        raise
    return {"draft": draft.name, **preview}


def submit(draft_id, portal):
    if not re.fullmatch("[0-9a-f]{32}", draft_id):
        raise ValueError("Invalid draft ID.")
    draft = STATE / draft_id
    with (draft / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        receipt = draft / "receipt.json"
        if receipt.exists():
            return json.loads(receipt.read_text())
        marker = draft / "create-attempted"
        if marker.exists():
            raise ValueError("A create was attempted. Check the portal or confirmation email before filing again.")
        saved = json.loads((draft / "preview.json").read_text())
        preview, csrf, settings = build(portal, saved["spec"])
        paths = [draft / "files" / f["name"] for f in saved["preview"]["attachments"]]
        validate_files(paths, settings)
        preview["attachments"] = [fingerprint(p) for p in paths]
        if preview != saved["preview"]:
            raise ValueError("The city form, location, or attachments changed. Prepare a new preview.")
        contact = preview["payload"]["submitter"]
        if contact.get("notifyPhoneSms") or contact.get("notifyAltSms"):
            sms = {k: str(contact.get(k, "")).lower() for k in ("phone", "altPhone", "notifyPhoneSms", "notifyAltSms")}
            if json.loads(portal.post(API + "submitter/smsstatus", sms)).get("blackListed"):
                raise ValueError("The city cannot send SMS to the selected number. Update the draft.")
        if portal.api("file/get"):
            raise ValueError("The portal session already has staged files. Start a fresh session before filing.")
        if paths:
            portal.upload(paths)
        marker.touch(exist_ok=False)
        try:
            response = portal.post(API + "request/add", {"json": json.dumps(preview["payload"]),
                                   "instance": settings["instance-id"], TOKEN: csrf})
            result = json.loads(response)
        except HTTPError as error:
            error.close()
            if error.code in (400, 401, 403, 422):
                marker.unlink()
                raise ValueError(f"The city rejected the request (HTTP {error.code}). "
                                 "Check sign-in and the form answers.") from error
            raise ValueError("Create outcome unknown. Check the portal or email before filing again.") from error
        except (OSError, ValueError) as error:
            raise ValueError("Create outcome unknown. Check the portal or email before filing again.") from error
        if not isinstance(result, dict) or type(result.get("id")) is not int or not result.get("token"):
            raise ValueError("No verified receipt. Check the portal or email before filing again.")
        url = ROOT + "request/view/" + quote(result["token"], safe="")
        answer = {"id": result["id"], "url": url, "emailRequiresVerification": bool(result.get("emailRequiresVerification"))}
        save(receipt, answer)
        return answer


def mapping(value):
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("Expected a JSON object.")
    return parsed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("list").add_argument("query", nargs="?", default="")
    show = commands.add_parser("show")
    show.add_argument("type")
    show.add_argument("--account")
    prep = commands.add_parser("prepare")
    prep.add_argument("--type", required=True)
    prep.add_argument("--comments", required=True)
    prep.add_argument("--photo")
    loc = prep.add_mutually_exclusive_group()
    loc.add_argument("--address")
    loc.add_argument("--pin", nargs=2, type=float)
    prep.add_argument("--attach", action="append", default=[])
    prep.add_argument("--contact", type=mapping, default={})
    prep.add_argument("--answers", type=mapping, default={})
    prep.add_argument("--account")
    send = commands.add_parser("submit")
    send.add_argument("--draft", required=True)
    send.add_argument("--confirm", action="store_true", required=True)
    args = parser.parse_args()
    types = json.loads((SKILL / "catalog.json").read_text())["types"]
    portal = Portal()
    if args.cmd == "list":
        result = [t for t in types if args.query.casefold() in f"{t['group']} {t['name']} {t['id']}".casefold()]
    elif args.cmd == "show":
        issue = resolve(types, args.type)
        _, _, sections = portal.form(credentials(args.account))
        prompt, questions = portal.detail(issue["id"])
        result = {"type": issue, "prompt": prompt, "questions": questions, "contact": sections["submitter"],
                  "locationRules": portal.api("request/validate", typeId=issue["id"]),
                  "notices": portal.api("notice/match", requestTypeId=issue["id"])}
    elif args.cmd == "prepare":
        result = prepare(args, portal, types)
    else:
        result = submit(args.draft, portal)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError) as exc:
        sys.exit(str(exc))

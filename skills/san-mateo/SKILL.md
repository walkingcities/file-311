---
name: san-mateo
description: Prepare and file City of San Mateo non-emergency service requests through My San Mateo. Supports the public request catalog, including broken street lights, photo or typed locations, guest and signed-in filing. Confirm the preview before filing.
---

# My San Mateo

Run `scripts/sanmateo311.py` with Python 3. Install `file-311-common` beside this skill. Use the city the resident named. San Mateo County has a separate reporting system.

1. Use `list [search]` to find a category and `show TYPE` to read its current questions, options, contact fields and location rules. A broken or flickering street light is **Street Light Repair (370)**. For an identified PG&E-managed light, use the city's [streetlight ownership guidance](https://www.cityofsanmateo.org/2121/Streetlights). Ask before choosing between ambiguous categories.
2. Run `prepare --type TYPE --comments TEXT`. Supply `--photo PATH` for a camera photo, `--pin LAT LON`, or `--address TEXT`. An explicit address or pin takes precedence over image GPS. Add files with repeatable `--attach PATH`. A type can accept a location-free report when the city allows it. Preparation sends the type and location to My San Mateo for validation.
3. Supply `--answers` and `--contact` as JSON objects keyed by the names from `show`. Use JSON booleans for checkboxes and the option value for selects. Collect required answers from the resident. The guest form generally asks for firstName, lastName, and email. Ask which email, SMS, or voice updates the resident wants. The city advises that providing a phone number consents to automated service-request calls. For signed-in filing, pass `--account EMAIL` to show and prepare. The script reads the password from a hidden terminal prompt or `SANMATEO311_PASSWORD`. Never put the password in a command or print it. If the city requires interactive verification, direct the resident to [My San Mateo](https://sanmateoca.qscend.com/311/account/signin).
4. Show the type, location, comments, custom answers with their labels, contact and notification settings, city notices, and attachment filenames. Use the returned draft ID. Changes require a new preview. Cancellation ends the workflow.
5. After explicit confirmation of that preview, run `submit --draft ID --confirm`. Signed-in drafts need the same account. Return the city's receipt and mention email verification when requested. If the outcome is uncertain, check the resident's receipt or portal history before attempting another filing.

`~/.config/sanmateo311/<draft-id>/` holds the preview, private attachment copies and any receipt. Deleting the directory discards that local record. City session cookies live only for the current invocation.

Example of a guest preview with an address:

```sh
python3 "$SCRIPT" prepare --type 370 --address "330 W 20th Ave, San Mateo" \
  --comments "The street light outside the entrance is dark." \
  --contact '{"firstName":"Example","lastName":"Resident","email":"resident@example.invalid"}'
```

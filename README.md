# Alamat

Alamat helps delivery teams find the right entrance for a Malaysian address. It checks the written address, collects evidence for the house number and gate, and returns a verified arrival point and approach street. Residents can claim a reusable Alamat Code and share delivery details with a merchant for a single checkout.

## Open the standalone pitch

From the repository root, start the static server with Python 3.

```sh
python3 -m http.server 4175 --bind 127.0.0.1 --directory pitch-demo
```

Open the pitch in a browser on the same computer. Slide 4 links to the PasarGo and Kek Studio checkouts. [Open the pitch on port 4175](http://localhost:4175/)

## Run the engine-backed demo

Install Node.js 22.13 or newer, `uv`, and `qrencode` on your PATH. The setup below uses Python 3.14. Run these commands from the repository root.

```sh
npm ci
test -x .addresses/bin/python || uv venv --python 3.14 .addresses
uv pip install --python .addresses/bin/python -r server/requirements.txt
npm run pitch:demo
```

Open the local pitch and click the demo button in the top-right corner. [Open the pitch at port 4817](http://127.0.0.1:4817/)

1. The demo reads two synthetic gate photos using local OCR and compares both readings with the order's house number. A unique match goes to the resident for confirmation.
2. Resident confirmation creates an Alamat Code and an address reference. The demo merchant uses the reference to issue a driver QR with the fields the resident chose to share.
3. The driver can redeem the QR once within 15 minutes. With `OPENAI_API_KEY` configured, the driver can also ask the voice guide how to recognize the gate or find the meeting point.

The OCR and QR flow runs with synthetic data and local dependencies. The opening map uses example locations and accepts measured points to compare the Google Maps driving endpoint and Alamat handoff point against a reference entrance. QR grants are stored in memory for the demo session.

To scan from a phone on the same network, set `ALAMAT_DEMO_HOST=0.0.0.0` and set `ALAMAT_DEMO_ORIGIN` to the demo computer's LAN URL before starting the server.

## How Alamat uses OpenAI

The **OpenAI Agents SDK for Python** runs Alamat's tool-calling loop with `Agent`, `Runner`, and Python function tools. A survey agent chooses its next inspection from views and actions that the backend offers. The OpenAI Python SDK provides the Responses client for the agents and handles direct calls such as cited street lookup and Batch evaluation. OpenAI vision reads the evidence, and Alamat checks geometry, agreement between readings, and gate ownership before confirming a survey result. An operator can save a reviewed entrance to the address registry.

| OpenAI capability | What it does in Alamat |
| --- | --- |
| **Agents SDK** | Runs the frontage investigator, street-walk, camera, and frontage census workflows. Function tools let the agent inspect a candidate view, enlarge a plate, move to an adjacent Street View position, or check whether a gate belongs to a separate home. The backend bounds tool calls and applies the survey's request budgets. [Agents SDK guide](https://developers.openai.com/api/docs/guides/agents/sdk) · [Frontage agent](server/facade_scan_agent.py) · [Camera agent](server/house_survey_camera.py) · [Frontage census](server/house_survey_boundary_agent.py) |
| **Responses API with vision** | Analyzes authorized facade and street images to locate a physical house-number plate, read its characters, and check which gate it belongs to. Alamat crops a candidate plaque and can reread it independently before confirming the full number. [Images and vision](https://developers.openai.com/api/docs/guides/images-vision) · [House-number reader](server/house_number_vision.py) · [Facade transcription](server/facade_transcription.py) |
| **Structured Outputs** | Returns schema-checked fields from images and abbreviated address text. For addresses, the model extracts the house number, postcode, locality, street, city, and state from the original text. Alamat checks the returned fields against the input and its local data before offering a match. [Structured Outputs guide](https://developers.openai.com/api/docs/guides/structured-outputs) · [Address parsing](server/short_address_search.py) |
| **Responses API web search** | Looks for cited public references when local lookup leaves abbreviated street wording unresolved within the pilot area. Alamat presents supported street candidates for the user to review. [Web search guide](https://developers.openai.com/api/docs/guides/tools-web-search) · [Street lookup](server/short_address_search.py) |
| **Batch API** | Runs offline evaluation of facade and plaque reading on labeled examples. The evaluation script submits image and crop requests, collects the results, and scores them against expected readings. [Batch API guide](https://developers.openai.com/api/docs/guides/batch) · [Facade evaluation](server/facade_batch_eval.py) |
| **Realtime API over WebRTC** | Powers the optional driver voice guide after QR redemption. The Node server starts a short audio session with the order's authorized handoff instructions. The session ends after two minutes or when its grant expires, whichever comes first. [WebRTC guide](https://developers.openai.com/api/docs/guides/realtime-webrtc) · [Driver voice service](server/deliveryVoice.js) |

The general investigation agents default to `gpt-5.4-mini` through `ALAMAT_AGENT_MODEL`. The household-survey vision model defaults to `gpt-6.2-sol` through `ALAMAT_HOUSE_SURVEY_MODEL`. The dedicated facade and crop readers also use `gpt-5.4`. The pitch voice guide defaults to `gpt-realtime` through `ALAMAT_REALTIME_MODEL`.

## What you can do

- **Check a Malaysian address.** Validate postcode, city, state, and missing address fields against local postal data. Enable Google Address Validation for an additional postal check at submission. [Address check API](docs/api.md)
- **Survey a street or area.** Draw a boundary on the map, inspect suggested home outlines, and review or correct splits, merges, frontage lines, and arrival points. Start a capture run from the selected area. [Household survey guide](docs/house-survey-pilot.md)
- **Review house-number evidence.** The survey starts with wide facade views, revisits unresolved homes with targeted angles or crops, and can estimate missing numbers from the confirmed order of homes on the same row. Estimates are labeled for review. Recheck a home, review its original images, or pause and resume a survey. [Survey evaluation](docs/temiang-blind-test.md)
- **Resolve a verified entrance.** Look up a house number and street to get the verified gate coordinates, the driving approach street, and a verification summary. The registry stores arrival points separately from camera positions.
- **Claim and reuse an Alamat Code.** A resident requests a code and an operator verifies the resident and entrance, then issues a one-time confirmation link. The resident can reuse the resulting code in supported checkout forms. [Resident and merchant walkthrough](docs/integration.md)
- **Share details per order.** The resident approves each checkout before the merchant's form receives the address. The checkout grant is bound to that merchant site, origin, and session and can be redeemed once within 15 minutes.
- **Integrate through HTTP, MCP, or a browser script.** The server exposes a verified address resolver and an address checker. MCP clients use the same contracts, and merchants can install the checkout script on a standard HTML form. [OpenAPI contract](docs/address-resolver.openapi.json) · [Checkout example](docs/examples/checkout.html)

Alamat's address flows cover Malaysia. Free-text input should include a Malaysian postcode, locality, or country, and a merchant can pass the ISO country code `MY` with `data-alamat-country`.

## Run the address service and workbench

After installing the dependencies above, load the synthetic pilot fixture into a separate SQLite database and start the service.

```sh
alamat_demo_dir="$(mktemp -d)"
export ALAMAT_ADDRESS_DB="$alamat_demo_dir/registry.sqlite3"
export ALAMAT_BETA_CLAIMS=1
.addresses/bin/python server/import_addresses.py test/fixtures/address-pilot.json
ALAMAT_RESOLVER_TOKENS=local-demo npm run addresses:server
```

Open the resident home page or merchant install page. [Resident home](http://127.0.0.1:8101/) · [Merchant setup](http://127.0.0.1:8101/merchants)

In a second terminal, query the verified entrance for a synthetic address.

```sh
curl --json '{"address":"Jln Murni 3, No. 28, Seri Murni"}' \
  -H 'Authorization: Bearer local-demo' \
  http://127.0.0.1:8101/v1/addresses/resolve
```

The sample returns `resolved` with an address, gate coordinates, and approach street. Other resolver outcomes include `needs_clarification`, `needs_verification`, and `not_found`.

To open the map workbench, leave the address service running and use `npm run dev` in another terminal. Open the Vite URL printed in the terminal. Draw a polygon around the area to survey. Review the proposed home boundaries, then start the survey when you are ready to capture photos.

### Configure the survey and optional services

Vite reads browser settings from `.env.local`. The `pitch:demo` and `addresses:server` npm commands load the same file for their local services. Export credentials and settings in the process environment when running Python tools directly.

| Setting | Purpose |
| --- | --- |
| `OPENAI_API_KEY` | Server-side credential for agent tool calling, vision, address enrichment, evaluation, and the optional pitch voice guide. |
| `VITE_GOOGLE_MAPS_API_KEY` | Browser key for Google Maps and native Street View. Restrict it to the browser origins that use the workbench or run street captures. |
| `GOOGLE_MAPS_STATIC_API_KEY`, `GOOGLE_STREET_VIEW_API_KEY` | Server-side keys for satellite and Street View imagery. Native captures use Chrome or Playwright Chromium, with static Street View available as a fallback. |
| `ALAMAT_SURVEY_BROWSER_ORIGIN` | Origin used by the native Street View capture browser. It defaults to `http://127.0.0.1:5174` and must be allowed by the browser Maps key. |
| `ALAMAT_GOOGLE_SURVEY_AUTHORIZED=1` | Enable Google imagery analysis after obtaining authorization for the intended capture, processing, and evidence retention. |
| `ALAMAT_HOUSE_SURVEY_DEMO=1` | Show the bundled Temiang building outlines and any saved household outlines over the selected area. |
| `VITE_ALAMAT_GOOGLE_PAUSED=1` | Pause Google calls while keeping saved surveys accessible. |
| `GOOGLE_ADDRESS_VALIDATION_API_KEY` | Enable the optional postal check with `ALAMAT_GOOGLE_DAILY_LIMIT` and a site budget where applicable. |

Survey checkpoints are stored in SQLite. List recent runs at `GET /api/surveys` and filter results at `GET /api/surveys/<run>/houses`. Each run can produce a local evidence report under `.addresses/house-surveys/evidence/<run>/`, with the source and annotated photos, recheck decisions, and entrance evidence. Configure persistent storage and an HTTPS gateway for a pilot deployment. [Operations guide](docs/operations.md) · [Google Street View policy](https://developers.google.com/maps/documentation/streetview/policies)

## Integrate Alamat

### HTTP and MCP

Call `POST /v1/addresses/check` for field validation or `POST /v1/addresses/resolve` for a verified entrance. Both trusted routes require a Bearer token configured in `ALAMAT_RESOLVER_TOKENS`. Use the resolver's `approachStreet` for driver access when it differs from the mailing street.

For MCP, configure your client to start `.addresses/bin/python` with `server/address_mcp.py` using absolute paths. Set `ALAMAT_RESOLVER_TOKEN` for the process. The `check_address` and `resolve_address` tools call the local address service by default. Configure `ALAMAT_RESOLVER_URL` and, if needed, `ALAMAT_CHECKER_URL` for a pilot gateway. [HTTP and MCP reference](docs/api.md)

### Merchant checkout

Register each merchant with a site ID and its exact browser origin in `ALAMAT_CHECKOUT_SITES`. Load the hosted script on the checkout page and configure its form and address field selectors.

```html
<script defer src="https://alamat.example/v1/checkout.v1.js?rev=3"
        data-alamat-site="store-a"
        data-alamat-form="#checkout"
        data-alamat-address="[name='address']"
        data-alamat-postcode="[name='postcode']"
        data-alamat-city="[name='city']"
        data-alamat-state="[name='state']"
        data-alamat-feedback="#address-feedback"></script>
```

The script emits `alamat:address-check` with field-level feedback. To accept Alamat Codes, enable `alamatCode` for the site, set the merchant display name, and add `data-alamat-use` for the form's **Use Alamat** button. Once the resident authorizes the checkout, the script fills the form and emits `alamat:address-authorized` with a `checkoutRef` for that order. [Merchant installation and two-shop walkthrough](docs/integration.md)

### Pilot data and resident claims

Import reviewed entrances using the same structure as the synthetic pilot fixture. Record the street, string house number, and stable address ID. Add verified WGS84 gate coordinates and the driving approach street when confirmed. Operators can also save an entrance from reviewed map evidence. [Synthetic import fixture](test/fixtures/address-pilot.json)

```sh
.addresses/bin/python server/import_addresses.py /path/to/reviewed.json
.addresses/bin/python server/alamat_pilot.py pending
.addresses/bin/python server/alamat_pilot.py invite REQUEST_ID RESIDENT_ID ADDRESS_ID
.addresses/bin/python server/alamat_pilot.py revoke RESIDENT_ID
```

The operator CLI and address service use the same `ALAMAT_ADDRESS_DB`. Set `ALAMAT_PUBLIC_ORIGIN` to the pilot HTTPS origin to generate the correct resident links. Invites expire after 24 hours. New codes include a check character and use the format `ALM-XXXX-XXXX-C`. Keep the stable address ID when updating an entrance so existing resident codes continue to work. [Pilot operations](docs/operations.md)

## Stack and data

- **Frontend and pitch.** React, Vite, and MapLibre GL power the workbench. The Node.js pitch server runs the synthetic OCR and delivery demo and uses `qrencode` for driver passes.
- **Backend and evidence.** Python and SQLite handle the address registry, survey checkpoints, and authorization state. Shapely handles geometry. Pillow and RapidOCR with ONNX Runtime support crop processing and local plate reading. Playwright controls native browser captures.
- **Map and postal data.** OpenStreetMap supplies road geometry. Google Maps and Street View supply imagery in configured survey flows. Overture and Google Research Open Buildings provide building footprint references, and the bundled postcode table comes from MCMC. [OpenStreetMap attribution](https://www.openstreetmap.org/copyright) · [Overture building attribution](https://docs.overturemaps.org/attribution/#buildings) · [Google Open Buildings V3](https://developers.google.com/earth-engine/datasets/catalog/GOOGLE_Research_open-buildings_v3_polygons) · [Malaysian postcode data](https://data.gov.my/data-catalogue/poskod)

## Tests and documentation

```sh
npm test
npm run build
.addresses/bin/python -B -m unittest discover -s server -p 'test_address*.py'
.addresses/bin/python -B -m unittest discover -s server -p 'test_alamat_codes.py'
PYTHONPATH=server .addresses/bin/python -B -m unittest discover -s server -p 'test_house_survey*.py'
```

- [Architecture and flow diagrams](docs/architecture.md)
- [API reference](docs/api.md) and [OpenAPI 3.1 contract](docs/address-resolver.openapi.json)
- [Merchant, resident, and agent integration walkthrough](docs/integration.md)
- [Household survey acceptance](docs/house-survey-pilot.md) and [blind evaluation protocol](docs/temiang-blind-test.md)
- [Deployment, storage, and operations](docs/operations.md)

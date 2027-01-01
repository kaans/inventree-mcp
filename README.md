# inventree-mcp

An MCP server that lets Claude manage an [InvenTree](https://inventree.org) inventory of electronic
parts and maker projects, plus a Docker Compose stack that runs InvenTree locally.

What Claude can do with it:

- **Track existing parts.** Search, inspect and edit parts, categories, stock locations and stock
  (count, consume, add, move).
- **Add components with full data.** Import a part from **Mouser**, **DigiKey**, **LCSC** or **Pollin** in one call. That
  call adds the description, product picture, datasheet link, parametric data, manufacturer and MPN, the
  distributor (with description and website), SKU, link, availability and price breaks. For shops without
  an API (Reichelt, Conrad, AliExpress…), Claude researches the data and enters it with the generic tools.
- **Keep prices and availability current.** `refresh_supplier_parts` pulls live stock and price breaks
  from the distributor APIs.
- **Find similar parts.** Matching understands component values (100nF ≡ 0.1µF, 4k7 ≡ 4.7kΩ), packages,
  categories and parameters, and penalises conflicting values. It shows what you already have in stock and
  what the distributors have.
- **Manage projects.** A project is an assembly part with a BOM. `project_status` shows what is missing for
  N builds, the cheapest known offer for each missing part, the estimated cost, and similar parts you already
  have in stock.

## 1. Start InvenTree

```bash
cp .env.example .env        # then change the passwords in .env
docker compose up -d
```

The first start runs the database migrations, which take 2–4 minutes. Then open
<http://localhost:8080> and log in with `INVENTREE_ADMIN_USER` / `INVENTREE_ADMIN_PASSWORD` from `.env`.

| Service            | Purpose                                                      |
| ------------------ | ------------------------------------------------------------ |
| `inventree-db`     | PostgreSQL 17                                                |
| `inventree-cache`  | Redis                                                        |
| `inventree-server` | InvenTree (gunicorn, port 8000 inside the network)           |
| `inventree-worker` | Background tasks (pricing, currency rates, notifications)    |
| `inventree-proxy`  | Caddy: serves static and media files, exposes port 8080      |

Data lives in the Docker volumes `inventree_inventree_db` and `inventree_inventree_data`.
`docker compose down` keeps them. `docker compose down -v` **deletes your inventory**.

To update InvenTree, run `docker compose pull && docker compose up -d`. Migrations run automatically.

**Troubleshooting: "If you see this text there might be an issue with your update (INVE-E1)".** The
frontend files were not copied into the static folder. Run `docker exec inventree-server invoke static` and
reload the page.
To pin a version, set `INVENTREE_TAG` in `.env`, for example `1.7.5`.

## 2. Configure the MCP server

Requires [uv](https://docs.astral.sh/uv/). uv fetches Python ≥ 3.11 itself if needed. You don't need to clone
this repository: `uvx` runs the server straight from GitHub.

Settings come from environment variables (e.g. passed with `claude mcp add -e`) or from an env file. The server
reads the first one it finds:

1. the file named in `INVENTREE_MCP_ENV_FILE`
2. `~/.inventree-mcp/mcp.env` (recommended)
3. `mcp.env` in the project root, if you run from a clone

Environment variables win over the file. Copy [`mcp.env.example`](mcp.env.example) to one of these places to
start.

Set `INVENTREE_TOKEN`. To create one, open the InvenTree UI → user menu → *Account settings* →
*API Tokens*. Alternatively, set `INVENTREE_USERNAME` / `INVENTREE_PASSWORD`. The server then creates a token
once and caches it in `~/.inventree-mcp/`.

### Uploading local files

`upload_attachment` attaches a file from the machine the server runs on, such as a KiCad footprint or a
STEP model, without its content passing through Claude. It reads only from these folders:

| Variable | Default | Meaning |
| --- | --- | --- |
| `INVENTREE_MCP_UPLOAD_DIRS` | the server's working directory | Folders it may read from, separated by `:` (Linux, macOS) or `;` (Windows). |
| `INVENTREE_MCP_UPLOAD_MAX_MB` | `50` | Largest file it uploads. Keep it below the proxy's body limit (100 MB in the `Caddyfile`). |

Symlinks are followed before the check. Files in dot folders (`.git`, `.ssh`…), dot files (`.env`), the
token cache in `~/.inventree-mcp/` and the server's env files are always refused. A file whose name is
already attached to the object is not uploaded again; `replace=true` deletes the old one first.
`add_attachment(download=true)` follows the same rule.

### Distributor connectors (optional)

| Distributor | Needs                                                                                   |
| ----------- | --------------------------------------------------------------------------------------- |
| Mouser      | Free *Search API* key from <https://www.mouser.com/api-hub/> → `MOUSER_API_KEY`         |
| DigiKey     | App at <https://developer.digikey.com/> with *Product Information v4*, client-credentials flow → `DIGIKEY_CLIENT_ID` / `DIGIKEY_CLIENT_SECRET` (set locale/currency too) |
| LCSC        | Nothing. Uses the public endpoint behind lcsc.com (unofficial, may change). Disable with `LCSC_ENABLED=false` |
| Pollin      | Nothing. Pollin has no API. Product pages are read via their schema.org data, and search uses the official sitemap (cached 24 h), because robots.txt disallows the shop search. Requests go one at a time, one per second. Disable with `POLLIN_ENABLED=false` |
| Conrad      | Not connected. The website blocks automated access (Cloudflare), and the official API at developer.conrad.com needs a key. For now, add Conrad offers with `add_supplier_part` |

**Pollin specifics:**
- **No stock counts:** Pollin shows only availability text ("in stock, Lieferzeit 1-3 Werktage"). The MCP stores it in the supplier part note and treats the quantity as unknown.
- **Packs:** many small parts are sold in packs ("1000 Stück"). The pack size is stored as InvenTree's `pack_quantity`, and prices are per pack. `project_status` calculates unit prices and the number of packs to order.
- **Lookups:** use the article number (e.g. `452316`) or the product URL. German search terms work best.

The supplier company in InvenTree must be named `Mouser`, `DigiKey`, `LCSC` or `Pollin` for `refresh_supplier_parts`
to match it. `import_part_from_distributor` creates the company with those names.

## 3. Register it with Claude

**Claude Code, available in every directory (recommended):**

```bash
claude mcp add inventree --scope user -- uvx --from git+https://github.com/kaans/inventree-mcp inventree-mcp
```

To pass settings without an env file, add `-e INVENTREE_URL=... -e INVENTREE_TOKEN=...` before `--`.
To pin a release, append a tag: `git+https://github.com/kaans/inventree-mcp@v0.2.0`.

**Claude Code, from a clone of this repository:** the bundled `.mcp.json` runs the local checkout with
`uv run inventree-mcp`. Start `claude` in the repository folder and approve the server.

**Claude Desktop:** add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "inventree": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/kaans/inventree-mcp", "inventree-mcp"],
      "env": {
        "INVENTREE_URL": "http://localhost:8080",
        "INVENTREE_TOKEN": "..."
      }
    }
  }
}
```

### Claude on the phone and claude.ai

These clients cannot start a program on your machine. They need the server at a public HTTPS address, see
[Run it on a server](#4-run-it-on-a-server).

### Dev containers

Inside a container, `localhost` is the container itself, not your machine. If InvenTree runs on the host,
use `http://host.docker.internal:8080`. Example `.devcontainer/devcontainer.json`:

```jsonc
{
  "features": {
    "ghcr.io/va-h/devcontainers-features/uv:1": {}
  },
  // Linux hosts need this for host.docker.internal; Docker Desktop provides it already
  "runArgs": ["--add-host=host.docker.internal:host-gateway"],
  "remoteEnv": {
    "INVENTREE_URL": "http://host.docker.internal:8080",
    "INVENTREE_TOKEN": "${localEnv:INVENTREE_TOKEN}"
  },
  "postCreateCommand": "claude mcp add inventree --scope user -- uvx --from git+https://github.com/kaans/inventree-mcp inventree-mcp"
}
```

The token comes from `INVENTREE_TOKEN` on your host, so it never ends up in the repository. Alternatively,
commit a `.mcp.json` with the `uvx` command to the project that uses the container.

## 4. Run it on a server

With `--http` the server answers at `http://<host>:<port>/mcp` (Streamable HTTP) instead of stdio:

```bash
export INVENTREE_MCP_AUTH_TOKEN=$(openssl rand -hex 32)
inventree-mcp --http --host 0.0.0.0 --port 8000
```

Every request needs `Authorization: Bearer <INVENTREE_MCP_AUTH_TOKEN>`; only `/healthz` answers without it. The
server does not start without a token of at least 32 characters. Whoever has the token can do everything the
InvenTree token can, so give that one to an InvenTree user with only the rights Claude needs, and put HTTPS in
front.

`upload_attachment` is not offered in this mode unless you set `INVENTREE_MCP_UPLOAD_DIRS`: it reads files of the
machine the server runs on.

**Photos from the phone:** with `INVENTREE_MCP_PUBLIC_URL=https://<your host>` Claude gets the tool
`create_upload_link`. It answers with a link to a page where you take or choose a photo for one part. The link is
random (256 bits), works once and for 15 minutes, and needs no token, so `/upload/` must be reachable from the
phone. Photos are shrunk and lose their metadata, such as the place. Claude can also
send a photo from the chat itself, if code execution is on and may reach this host (claude.ai > Settings > Capabilities;
in an organization its owner allows the domain). The server logs how long each step of an upload took. A restart of the server ends open links.

**Connect Claude:** at <https://claude.ai/customize/connectors> add a custom connector with the URL
`https://<your host>/mcp`, sign-in method *API key*, sent as *Authorization: Bearer*. It then works in the phone
apps too. Claude connects from Anthropic's servers, so the address must be public.

### Kubernetes with Argo CD

`deploy/` has a Helm chart (Traefik, cert-manager) and the Argo CD app. CI publishes the image
`ghcr.io/kaans/inventree-mcp:<commit>` for every commit on `main`. Host, addresses and issuer are in
`deploy/charts/inventree-mcp/values.yaml`. The route lets in only
[Anthropic's addresses](https://platform.claude.com/docs/en/api/ip-addresses) to `/mcp`, and everyone to valid-looking
upload links.

```bash
kubectl create namespace inventree-mcp
deploy/create-secret.sh <kube context> mcp.env      # the Secret, straight into the cluster, never in git
kubectl apply -f deploy/argocd/project.yaml -f deploy/argocd/application.yaml
# then sync the app in Argo CD
```

The token to enter in Claude:

```bash
kubectl -n inventree-mcp get secret inventree-mcp -o jsonpath='{.data.INVENTREE_MCP_AUTH_TOKEN}' | base64 -d
```

To deploy a change: push to `main`, wait for CI, sync. After a changed Secret:
`kubectl -n inventree-mcp rollout restart deploy/inventree-mcp`.

## Tools

| Area | Tools |
| --- | --- |
| Overview & search | `inventory_overview`, `search_parts`, `get_part`, `find_similar_parts` |
| Structure | `list_categories`, `create_category`, `list_locations`, `create_location` (nested paths like `Workshop/Shelf A/Box 3` are created automatically) |
| Parts | `create_part`, `update_part`, `set_part_image`, `add_related_part` (e.g. a PCB and the finished product), `add_attachment` (links and files from the internet), `upload_attachment` (files on the server's machine), `list_attachments` |
| Parameters | `set_part_parameters` and `list_part_parameters` (one part or many), `list_parameter_templates`, `create_parameter_template` (InvenTree allows this to staff users only; without it, values for existing templates are still set and the others reported) |
| Stock | `list_stock`, `add_stock`, `adjust_stock` (count / add / remove / transfer) |
| Companies & offers | `list_companies`, `upsert_company` (description, website, logo), `add_supplier_part`, `set_price_breaks`, `update_availability` |
| Distributors | `distributor_status`, `search_distributor`, `lookup_distributor_part`, `import_part_from_distributor`, `refresh_supplier_parts` |
| Distributor discovery | `search_distributor_by_parameters` (e.g. `{"capacitance": "100nF", "voltage": ">=25V", "package": "0603\|0805"}`), `list_distributor_filters`, `find_distributor_alternatives` |
| Projects | `list_projects`, `create_project`, `add_parts_to_project`, `remove_parts_from_project`, `project_status` |
| Bill of materials | `set_bom` for any part, such as a kit (removing lines needs the right to delete) |
| Anything else | `inventree_api`, a raw REST call (build orders, purchase orders, settings…) |

### Searching distributors by properties and for alternatives

| Distributor | Search by properties | Similar parts / substitutes |
| --- | --- | --- |
| DigiKey | Native parametric filters. The category is detected from English keywords. `list_distributor_filters` shows the parameter names and values. | DigiKey's own substitute list (Direct = drop-in, Similar), plus a search for products with the same key parameters (value, package, ratings). If there are too few matches, compound values are widened first, then the least important parameter is dropped. |
| Mouser, Pollin | Keyword search, then filtered locally. This can miss matches. For Pollin, German keywords work best. | Keyword search ranked by value-aware similarity |
| LCSC | Not possible: lcsc.com blocks automated keyword searches. Lookups by C-number still work. | – |

Filter values understand units and ranges: `10k` = `10 kOhms`, `100nF` = `0.1 µF`, `>=25V`, `<=1%`, `1k..10k`,
`0603|0805`, and German notation such as `2,1 mm` or `220.000 Ω`.

### Example prompts

- "Import LCSC C6186 into Electronics/ICs/Power and put the 10 I have in Drawer B1."
- "I need a 3.3V LDO for a new board. What do I already have that would work?"
- "Find a 10µF 0805 ceramic capacitor with at least 16V at DigiKey, cheapest in stock."
- "My 1N4148W is out of stock everywhere. What can I use instead?"
- "Create a project 'Weather station' with an ESP32-C3, a BME280, 4× 10k 0603 and 6× 100nF 0603. Reuse what
  I have and tell me what to order and what it costs for 3 boards."
- "Refresh prices and availability for all my Mouser parts and tell me what changed."
- "Add Reichelt as a distributor with logo and description, and add their offer for part 12."
- "Attach footprints/R_0603.kicad_mod and models/R_0603.step to part 12."

## How projects are modelled

InvenTree has no separate "project" object for BOMs, so a project is an **assembly part** in the top-level
category `Projects` (change it with `INVENTREE_PROJECT_CATEGORY`). Its BOM lines are the components it
needs. This means the standard InvenTree features work with your projects too: build orders to consume
stock when you build one, BOM export, and pricing.

## Development

```bash
uv sync
uv run inventree-mcp        # stdio MCP server
```

The code is in `src/inventree_mcp/`:

- `server.py`: the tools
- `http_server.py`: HTTP mode and its access token
- `client.py`: the REST client
- `similarity.py`: part matching
- `uploads.py`: the rules for uploading local files
- `distributors/`: Mouser, DigiKey, LCSC and Pollin connectors

**Tests.** `uv run pytest` runs the unit tests and the tool tests, which talk to a mocked InvenTree
(`httpx.MockTransport`), so no server is needed. The symlink tests are skipped on Windows unless
developer mode allows creating symlinks.

It was tested against InvenTree 1.7.5 (API v570).

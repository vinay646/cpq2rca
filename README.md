# CPQ to RCA Migration Tool — Phase 1 (Extract, Explain, Assess)

**Streamforce Solutions**

Connects (read-only) to a Salesforce CPQ org, extracts the CPQ configuration to JSON with IDs and
relationships intact, explains every rule in plain English with a business example, scores its migration
complexity against Revenue Cloud Advanced (RCA), and produces the client-facing deliverables.

| Output | What it is |
|---|---|
| `extract/*.json` + `manifest.json` | Source records per object, original IDs, field list, checksums, load order, transaction counts |
| `extract/_schema.json`, `extract/_automation.json` | Custom fields on quote, product and order objects; Flows, Apex triggers and validation rules on CPQ objects |
| `extract/txn__*.json` | Active contracts, subscriptions and assets; quotes not yet ordered (changed in the last 12 months) with their lines, opportunities and account names. Skip with `--no-transactions` |
| `analysis.json` | Explained items, findings, custom-field and twin-field inventory, dependency graph, cut-over readiness |
| `load/` | Revenue Cloud load files (dry run): one Place Sales Transaction body per contract order, owned-asset orders, renewal and open-quote bodies, `lookups.csv` (target values to fill in), `xref.csv` (CPQ source of every line), `manifest.json` with dry-check results, `README.txt` with the load steps |
| `Reconciliation.xlsx`, `reconciliation.json` | After the load: `cpq2rca reconcile` compares Revenue Cloud orders, lines, assets and quotes with the load files |
| `CPQ_Configuration_Document.docx` | Branded business-readable configuration document |
| `CPQ_Inventory_and_Assessment.xlsx` | Inventory + assessment; the *Configuration Items* sheet has blank Phase 2 review columns (Approved RCA target, Decision, Owner, Review status) to seed the mapping workbook |

## Quick start

```bash
pip install -e .                       # Python 3.10+
cpq2rca run --source sample --out runs/demo     # synthetic "Northwind Cloud" org
cpq2rca serve --runs runs                        # http://127.0.0.1:8080
pytest -q
```

## Running on GitHub

Two GitHub Actions workflows are included:

| Workflow | Trigger | What it does |
|---|---|---|
| **CI** (`.github/workflows/ci.yml`) | every push / PR | Runs the tests on Python 3.10 and 3.12, then does a demo run on the sample org and uploads the Word, Excel and JSON outputs as a build artifact |
| **CPQ Assessment** (`.github/workflows/cpq-assessment.yml`) | manual (*Actions → CPQ Assessment → Run workflow*) | Logs in to a client org and runs extract, explain and assess, then uploads all the deliverables as an artifact that is kept for 14 days |

**One-time setup for live orgs:**

1. Create a GitHub **environment** called `cpq-clients` (*Settings → Environments*). Add required reviewers if you want approval before each run.
2. Get an SFDX auth URL for a read-only CPQ user. Locally, run `sf org login web -a acme`, then `sf org display -o acme --verbose --json`, and copy `sfdxAuthUrl`.
3. Add that value as an environment secret, e.g. `SFDX_AUTH_URL` (or one per client: `SFDX_AUTH_URL_ACME`, etc.).
4. Optional, for AI polish: add the secret `ANTHROPIC_API_KEY` and the variable `CPQ2RCA_AI_MODEL`.
5. Run the workflow with a run name and the secret name. Download the results from the run page under *Artifacts*.

The repository should be **private**. Run outputs contain client data and are git-ignored, so they never get committed.

## Connecting to a real org

| Source | How |
|---|---|
| Salesforce CLI (recommended) | `sf org login web -a client-sbx` then `cpq2rca run --source sf:client-sbx --out runs/client` |
| Access token | `SF_INSTANCE_URL=... SF_ACCESS_TOKEN=... cpq2rca run --source token --out runs/client` |
| Client-supplied export | Folder of `<SObject>.json` files: `--source folder:/path` |
| OAuth flows in code | `SalesforceConnector.client_credentials(...)` / `.password_flow(...)` |

The user needs read access to the SBQQ (and optional sbaa) objects. Only describe and SOQL queries are issued
(REST and Tooling API). For the automation inventory (Flows, Apex triggers, validation rules) the user also needs
**View Setup and Configuration**; without it that part is reported as incomplete and the rest of the run continues.
Fields that do not exist in the org's CPQ package version are skipped and logged in the manifest.

## Client overview

Every run also writes two short documents for the client (company logo), shown on the **Overview** page, the first
stop of the review order:

- `How_Your_CPQ_Org_Works.docx` (about two pages): what the org sells, how a quote works step by step (start,
  configure, price, approve, send, after the sale), what makes the org work the way it does, what runs behind the
  scenes, and what is worth tidying up. Built only from the extract and analysis, in plain words: no API names or
  formulas, and features the org does not use are left out.
- `Migration_At_A_Glance.docx` (one page): effort, what happens to each item, what the tool does automatically,
  what needs the team, the biggest risks and the next steps.

## Step-by-step guide

Click **Guide** (top right of the app) for the step-by-step guide with screenshots, or **Download as Word** on
that page. Every step on Migration steps has a **How to do this step** link to its part of the guide. The content is in
`cpq2rca/user_guide.py`; screenshots in `cpq2rca/web/static/guide/` come from the synthetic sample org.

## Guided order in the app

Opening a run takes you to **Migration steps**. Its **Do this next** box names the one step to work on now. The steps
come in two phases:

- **Phase 1: Configuration migration**
  1. Review the CPQ assessment (Dashboard, Findings, Configuration, Fields, in that order), then mark it reviewed
  2. Review the migration mapping
  3. Connect the Revenue Cloud org
  4. Products and bundles
  5. Product rules
  6. Pricing
  7. Approvals and quote documents (mark reviewed)
- **Phase 2: Data migration** (starts when phase 1 is done)
  1. Accounts and opportunities
  2. Contracts, subscriptions, assets, orders and open quotes
  3. Reconcile

Every review page ends with a bar showing the review order and a **Next** button.

## If a load stops part-way

A catalog load that stops half-way (a timeout, an API limit, a rejected record) never needs a rollback just to
continue. Fix the cause and click **Create in Revenue Cloud** again: products created earlier are kept, and only
their missing parts are added (selling-model option, price book entry, component groups and components, catalog
category link). The catalog and categories are reused, so nothing is duplicated. The plan lists these products as
**Resume**, with what will be added. Then click **Verify against CPQ**.

## Verify against CPQ

After **Create in Revenue Cloud**, click **Verify against CPQ (read-only)** on the step, or run
`cpq2rca verify catalog|rules --out RUN --target sf:ALIAS`. A load step counts as done only when a verify run after
the load passed.

- **Catalog**: every active CPQ product is in Revenue Cloud with the same name, family, product type, selling model
  and standard price, and is in a catalog category. Every bundle option has the same group, quantity, min and max,
  required, selected-by-default and price-included settings, and every group has the same min and max options.
  Products the org already had (same product code) are shown, not failed: the tool never changes them.
- **Product rules**: every bundle with translated rules has its constraint model, active, with all its product
  associations, and the model text in the org holds every translated rule. Rules left for manual rebuild are listed.

`Verify_Catalog.xlsx` and `Verify_Rules.xlsx` (company logo) list every check with the CPQ value and the Revenue Cloud
value, failed checks first. The command line prints counts and check names only, never product codes or values.

## Approvals and quote documents

- **Approval check.** The extraction lists standard Salesforce approval processes on the CPQ and quote objects
  (`ProcessDefinition`). It reads their entry criteria, steps, approvers and actions through the Metadata API (read
  only; needs View Setup and Configuration plus Modify Metadata or Customize Application). Advanced Approvals
  (`sbaa`) rules are covered too. Each one is explained in plain English, with its Revenue Cloud rebuild: a flow
  approval process on the Quote object.
- **Quote document template.** `documents/Quote_Document_Template.docx` (company logo in the header) is built from
  the CPQ quote template's sections and the active quote terms in print order. Conditional terms are wrapped in
  `{{#Show_Term_N}}` sections, and CPQ merge fields are converted to tokens. `documents/template_plan.json` and the
  Approvals & docs page list every token with the Revenue Cloud field it comes from, to set up the document's data
  mapper. Upload the file in the Document Template Designer and check it there.

## Migration mapping in the app

Each run has a **Mapping** page (also step 2 on Migration steps). Every CPQ configuration item and custom field is
listed with the tool's suggested Revenue Cloud target. For each row, set the approved target, a decision (Migrate,
Rebuild by hand, Do not migrate, Decide later), an owner, a review status (Proposed, In review, Approved) and comments.
You can filter, search and change selected rows in bulk. Every change is kept with who made it and when, in
`RUN/mapping.json`.

- **Download for client review** gives an Excel workbook (company logo, yellow columns to fill in, drop-down lists).
  **Import** reads it back; only rows that differ from the app are changed.
- The loads follow the mapping. Price rules, product rules, option constraints, configuration attributes, discount
  schedules and block prices marked **Do not migrate** are not created, and custom fields marked so are not added to
  Revenue Cloud or the pricing context. Bundles are still created by the catalog load (removing one would orphan its
  options), so for them the decision is a note.
- Mapping does not lock the other steps, so rehearsals can run while the review goes on.

## Testing with your own orgs in the app

1. Start the app on your computer: `./start-app.sh` (Mac/Linux) or double-click `start-app.cmd` (Windows). The first
   start installs everything into `.venv`; then it opens http://127.0.0.1:8080.
2. **Connect orgs** (top right): connect the **CPQ org (source)** and the **Revenue Cloud org (target)**, each by
   - **Log in with Salesforce**: opens Salesforce's login page in your browser (needs the Salesforce CLI `sf`), or
   - pasting the **SFDX auth URL** (the same value as the GitHub secrets `SFDX_AUTH_URL` / `SFDX_AUTH_URL_RCA`), or
   - an org the Salesforce CLI is already logged in to.

   Each org gets a read-only check: login, sandbox or production, CPQ objects readable (source) or Revenue Cloud
   objects present (target), and whether Revenue Settings can be switched from the app.
3. **Start a rehearsal**: extracts the CPQ org and opens Migration steps with the Revenue Cloud org already chosen.

Connections are saved in `~/.cpq2rca/connections.json` (`CPQ2RCA_HOME` moves it), never in a run folder; **Forget**
removes one. A pasted SFDX auth URL (a long-lived login) goes to the system keychain - Windows Credential Manager, macOS
Keychain or the Linux Secret Service - and the file keeps only the org details. Where there is no keychain (a bare
server) it stays in the file, readable by your user only. Logins saved by an earlier version move into the keychain the
next time they are used. Browser logins are kept by the Salesforce CLI itself. The page is not available to testers in tester mode.

## Pricing in the web UI

Migration steps → Pricing walks through four stages, each shown with its state:

1. **Create**: discount tiers, the custom fields the price rules read (Revenue Cloud fields + pricing context), and
   the procedure copy with the price rules and decision tables.
2. **Test prices**: sample quotes priced through the org's procedure and the copy, each line checked against CPQ.
3. **Activate the copy**.
4. **Use it for quotes**: Revenue Settings names the copy; every quote in the org is then priced by it.
   **Use the original for quotes** switches back at any time.

Read-only checks: which procedure quotes use, the pricing context (each rule field's tag and the quote field that
fills it), and the renewal price increase step. Buttons that change the org need the step's confirmation box.
Revenue Settings has no API, so the server running the app needs `pip install 'cpq2rca[browser]'` and
`python -m playwright install chromium`; without them the app says so and changes nothing. Rollback switches quotes
back to the org's procedure before deleting the copy, and stops if it cannot read Revenue Settings. The switch reads
the setting before and after a page reload and keeps screenshots in `runs/<run>/pricing/revenue_settings/`.

**Procedure plans?** (read-only, `cpq2rca pricing check-plans`): whether the org has procedure plans, which choose
a pricing procedure through records (an API) instead of the Revenue Settings page, how many are set up, and whether
one already points at a pricing procedure or the copy. Result in `pricing/procedure_plans.json`.

## Web UI security

`cpq2rca serve` listens on `127.0.0.1` by default, so only your own machine can reach it. Run outputs contain
client data, so to share it on a network you must set a password:

```bash
CPQ2RCA_WEB_PASSWORD='choose-a-strong-one' cpq2rca serve --host 0.0.0.0
```

Without the password it refuses to start on a non-local host. The browser asks for the password (any username
works). The built-in server is plain HTTP, so put it behind an HTTPS reverse proxy when it is reachable beyond
your machine. Starting a run never overwrites an existing one: if the name is taken, a number is added.
Job status is kept in each run folder, so it survives a restart.

## Tester mode: "Connect Salesforce org"

Let other people (testers, prospects) connect their own org from the web UI. They sign in on Salesforce's own login
page (OAuth 2.0 web server flow with PKCE) and only ever see their own runs.

**1. Create the app in Salesforce (once).** In an org you control, create a Connected App, or an External Client App
if your org no longer allows new Connected Apps, with:

- **Callback URL:** `https://<your-server>/oauth/callback` (Salesforce only accepts `http://` for localhost)
- **OAuth scopes:** *Manage user data via APIs (api)* and *Perform requests at any time (refresh_token, offline_access)*
- **Require PKCE:** on. **Require secret for web server flow:** optional (set `SF_OAUTH_CLIENT_SECRET` if on)

Copy the consumer key (and secret). New apps can take a few minutes before logins work. The app must be usable by
users of **other** orgs. A Connected App is by default; a local External Client App is not and must be packaged.
Some client orgs block apps that their admin has not installed or approved. If a tester sees an "app blocked" or
"OAUTH_APPROVAL_ERROR" message, their admin needs to allow the app in their org.

**2. Start the server:**

```bash
export SF_OAUTH_CLIENT_ID='3MVG9...'                       # consumer key
export SF_OAUTH_CLIENT_SECRET='...'                         # only if the app requires it
export SF_OAUTH_CALLBACK_URL='https://cpq.example.com/oauth/callback'
export CPQ2RCA_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"   # keep it stable
export CPQ2RCA_ALLOWED_USERS='ana@acme.com,@globex.com,00D5g000000AbCd'   # who may connect
export CPQ2RCA_WEB_PASSWORD='admin-password'                # your admin login at /admin
cpq2rca serve --host 0.0.0.0 --port 8080                     # behind an HTTPS reverse proxy
```

| Variable | Purpose |
|---|---|
| `SF_OAUTH_CLIENT_ID` | Turns tester mode on |
| `SF_OAUTH_CLIENT_SECRET` | Only if the app requires a secret |
| `SF_OAUTH_CALLBACK_URL` | Must match the app's callback URL exactly |
| `CPQ2RCA_SECRET_KEY` | Signs session cookies. Without it, testers must reconnect after every restart |
| `CPQ2RCA_ALLOWED_USERS` | Usernames or emails, `@domains` or org IDs allowed to connect. **If unset, nobody can connect** (default-deny); `*` lets any Salesforce user connect |
| `CPQ2RCA_WEB_PASSWORD` | Admin password for `/admin`; admins see every run and can use all sources |
| `CPQ2RCA_TESTER_AI` | `true` to let testers use AI polish (uses your API key) |

**What testers can do:** connect a sandbox, production or My Domain org, and run against their connected org or the
sample org. They cannot use server folders, server CLI logins or pasted tokens. Each run is tied to the tester's
Salesforce org and user, so they see their runs again whenever they reconnect, and other testers' runs are not
visible to them. Runs made from the command line are visible only to the admin.

**Tokens** stay in server memory and are never sent to the browser. They are revoked on *Disconnect*, and a restart
clears them, so testers simply connect again. Their run results stay on the server's disk in `runs/`; delete
those folders when testing ends.

## What it covers

Products, price books, bundles (features, options, option constraints, configuration attributes), product rules
(error conditions, actions, configuration rules, lookup queries), summary variables, price rules (conditions,
actions, lookups), discount schedules and tiers, block prices, contracted prices, costs, MDQ dimensions, Quote
Calculator Plugin (hook, field and SOQL analysis), custom actions (the standard buttons the CPQ package installs,
such as Save, Calculate and Add Products, are retired: counted but left out of items and effort), guided selling, search filters, quote templates,
quote terms and their conditions, CPQ translations (grouped by language), Advanced Approvals, and record counts for
quotes, quote lines, contracts, subscriptions and assets.

Beyond CPQ configuration it also inventories:

- **Custom fields** on Product, Quote, Quote Line, Opportunity, Opportunity Product, Order, Order Product, Contract,
  Subscription and Asset, with the RCA object each must be recreated on and which CPQ logic uses it.
- **Twin fields**: same-named custom fields that CPQ copies automatically (product to quote line, quote line to
  opportunity/order product, subscription and asset, quote to opportunity/order). RCA has no such sync.
- **Automation on CPQ objects**: record-triggered Flows and Process Builder processes, Apex triggers and validation
  rules. Logic here is often missed in migrations, and it stops running when quoting moves to RCA objects.
- **Active vs. total** subscriptions, assets and contracts, and quotes created in the last 12 months, so the
  transactional scope is not overstated by ended records.
- **Cut-over readiness**: a decision for every active contract (migrate automatically, migrate with review,
  renew in Revenue Cloud, contract record only, fix data first) with the reasons (multi-year price steps, usage,
  evergreen, inactive or missing products, amendment or renewal quotes in progress); subscription lines with
  amendments collapsed to today's quantities; an action for every unordered quote (close before cut-over or
  recreate, recreate after contracts migrate, order in CPQ first, archive); and a recommended cut-over option
  (A: migrate at renewal, B: one-time cut-over, C: hybrid). Revenue Cloud can only amend, renew and cancel
  assets created by activating an order, so the plan rebuilds each contract as one activated order. Shown in
  the Word document (section 3), the Excel workbook (Contract Readiness, Contract Lines, Open Quotes, Owned
  Assets) and the web UI (Cut-over). "Active" and "ends within 90 days" are measured from the extract date.

- **RCA target fields**: for each RCA object the CPQ data moves to (Product2, selling-model options, price book
  entries, component groups, related components, attributes, price adjustment schedules and tiers, contract item
  prices, cost book entries, Quote, Quote Line Item, Asset, Asset State Period), every field Revenue Cloud requires,
  the fields this migration recommends, which fields can only be set once, the allowed picklist values, and the CPQ
  field that supplies each value. Config records are checked for blanks in those fields. It also lists the Product
  Selling Models the products need (from CPQ subscription settings), and custom fields that duplicate a standard
  RCA field. See "RCA schema" below.

For a folder source, add `_schema.json` and `_automation.json` to include these (see `cpq2rca/sample_data`).

**Approach scoring:**

- **Direct:** there is an RCA equivalent.
- **Adapt:** there is an equivalent, but it needs restructuring.
- **Redesign:** there is no equivalent.
- **Retire:** the item is inactive or unused.

Effort rates are in `explain.EFFORT` and cover configuration only. Calibrate them after the first real migration.

**Findings:**

- broken lookups
- rules that never run
- rules with no conditions
- inactive products inside bundles
- unused summary variables and discount schedules
- price or product rules that share an evaluation order
- likely duplicate rules
- QCP and approvals redesign
- in-flight subscriptions (active vs. total)
- custom automation on CPQ objects to rebuild, and validation rules to recreate
- custom fields to recreate on RCA objects, twin-field pairs, and twin fields with mismatched types
- CPQ records with blanks in fields RCA requires, required RCA fields with no CPQ equivalent, Product Selling
  Models to create, and custom fields that match a standard RCA field

## Load files and reconciliation

Every run writes `load/` from the cut-over readiness. Nothing connects to the target org.

- **Orders**: one body per contract to migrate for `POST /connect/rev/sales-transaction/actions/place`
  (Revenue Cloud Winter '27): a Draft order (`OrderReferenceNumber = CPQ-<contract number>`) with one order
  item per subscription line, amendments folded in, the CPQ net price per pricing term as the unit price
  (`pricingPref: Skip`), the start date of the original line, and the selling model's rules (term lines get a
  billing frequency and end date, evergreen lines a billing frequency, one-time lines neither). Activating the
  order is what creates assets Revenue Cloud can amend, renew and cancel. Owned one-time assets get one order
  per account.
- **Quotes**: renewal quotes for contracts ending within 90 days, and open quotes to load only if they are still
  open at cut-over (repriced: `pricingPref: System`). Open amendment and renewal quotes become manual steps
  (the place API cannot create them): redo them with the amend / renew actions on the new assets.
- **Tokens**: values only the target org knows are written as `{{PricebookEntry:LIC-CORE|Term Annual|USD}}`,
  `{{ProductSellingModel:Term Annual}}` and `{{Pricebook2:...}}` and listed in `lookups.csv`. Account, product
  and contract ids are kept (same-org migration); for a separate target org build with `same_org=False`.
- **Dry check**: unknown fields, required fields and picklist values against the Revenue Cloud schema, the
  selling-model rules, quantities, dates and the 1,000-lines-per-transaction limit. Each file is `ready`,
  `review`, `standby` or `blocked`.

Before loading, check the Revenue Cloud org (read-only):

```bash
cpq2rca resolve --out runs/<run> --target sf:<rca-org-alias>
```

It detects whether the target is the CPQ org itself or a separate org (separate: accounts are matched by name,
products by product code, and the Contract is not linked), checks that the price book, selling models
(matched by name or by type, term and unit), products and price book entries exist, fills in
`load/lookups.csv`, writes `load/resolved/` with every file whose values all resolved (ready to post), and
lists required custom fields the target adds on Order, OrderItem, Quote and QuoteLineItem, and compares
every CPQ product with the Revenue Cloud catalog by product code (missing, inactive, selling model missing,
no price book entry with the needed selling model, or ready; products on live business first). Output:
`Target_Check.xlsx` and `target_check.json`. In the GitHub workflow, set the optional `rca_auth_secret` input
to the secret holding the Revenue Cloud org's SFDX auth URL; reconciliation then runs against that org too.

After loading and activating (rehearse in a sandbox first):

```bash
cpq2rca reconcile --out runs/<run> --target sf:<rca-org-alias>
```

It reads Order, OrderItem, Product2, Asset, Quote and QuoteLineItem (read-only) and reports each order as
Not loaded / Draft (not activated) / Match / Mismatch, with every difference (missing or extra product,
quantity, unit price x quantity, end date), asset quantities per account and product, and which quotes exist.
Lines and assets are matched by product code. The GitHub workflow runs it against the same org after every
assessment ("Nothing loaded yet" until a load has happened).

## Catalog load into Revenue Cloud (with rollback)

In the web app, open a run and click **Migration steps**: the migration as ordered steps (assess, connect
the Revenue Cloud org, catalog, product rules, pricing, contracts, reconcile) with each step's status and
buttons to check the org, plan, create and roll back the catalog. Choose the Revenue Cloud org at the top:
the **practice org** (offline, inside the run folder: safe to try everything), your connected Salesforce
org, or (admin / local) a Salesforce CLI alias. Create and roll back ask for confirmation.

![Migration steps page](docs/images/migration-steps.png)

```bash
cpq2rca catalog plan     --out runs/<run> --target sf:<rca-org-alias>   # read-only: Catalog_Load_Plan.xlsx
cpq2rca catalog apply    --out runs/<run> --target sf:<rca-org-alias>   # creates the records
cpq2rca catalog rollback --out runs/<run> --target sf:<rca-org-alias>   # deletes what the tool created
```

After the load the price book decision table (`Price_Book_Entry_Decision_Table_v2`) is refreshed, as new products
fail in the configurator until it is. Creates, in order: Product Selling Models the target lacks, a product catalog *CPQ Migrated Products* with one
category per CPQ product family (every new product is linked to its category: a product without a category does
not appear in product search, Quick Add or Browse Catalogs), product attributes for the bundles' CPQ
configuration attributes (picklist with its values, attribute definition named after the field without
`__c`, one product classification per bundle with its classification attributes; an attribute definition
with the same developer name already in the org is reused, never changed), products (CPQ bundles as Type Bundle,
based on their classification,
configurable), the selling-model option, a standard price book entry at the CPQ list price, and for bundles
one component group per CPQ feature and one related component per CPQ option. Products whose code already
exists in the target are left untouched (and reused as bundle components). Every created product carries
`ExternalId = cpq2rca:<CPQ id>` and every group `Code = cpq2rca:<CPQ id>`: rollback finds them by that
marker in the org and deletes components, groups, price book entries, options and products, then the
selling models this run folder's ledgers created, if nothing uses them any more. In the GitHub workflow, set
`catalog_action` (needs `rca_auth_secret`). Product rules, option constraints, price rules, discount
schedules and block prices are not loaded yet.

## Product rules into Revenue Cloud (constraint models, with rollback)

```bash
cpq2rca rules plan     --out runs/<run>                               # translation + CML, no org needed
cpq2rca rules apply    --out runs/<run> --target sf:<rca-org-alias>   # creates and activates the models
cpq2rca rules rollback --out runs/<run> --target sf:<rca-org-alias>   # deactivates and deletes them
```

One constraint model per CPQ bundle; bundles that share component products share one model, because Revenue
Cloud allows a product in only one active model (load the catalog first: the model's product and component
associations point at the records the catalog load created). Option constraints (exclusion, dependency),
validation rules, alert rules and selection rules (add, remove) on bundle components are translated to CML;
conditions on component product codes, component quantities, summary variables that sum component
quantity and configuration attributes (read as the product attribute's CML variable) are supported; show /
hide / enable / disable actions become CML `rule(..., "hide"|"disable", ...)`. Filter rules, quote-scope rules
and conditions on quote / quote line fields are listed for manual rebuild with the reason.
Output: `rules/Product_Rules_Plan.xlsx`, one `.cml` file per model, and the web **Product rules** page.
Creating follows the Salesforce Labs recipe (ExpressionSet with UsageType Constraint, context definition,
Type and Port associations, model text, activation through the constraint-version resource, which is what
compiles the model: a syntax problem shows up as an activation error). Created sets carry
`Description = cpq2rca:<CPQ bundle id>`; rollback (and catalog rollback, which runs it first) removes them.
Always try each rule in the Revenue Cloud configurator after creating.

## Pricing into Revenue Cloud (discount tiers with rollback, price-rule design)

```bash
cpq2rca pricing plan     --out runs/<run>                               # design + decision-table CSVs
cpq2rca pricing apply    --out runs/<run> --target sf:<rca-org-alias>   # creates the discount tiers
cpq2rca pricing rollback --out runs/<run> --target sf:<rca-org-alias>
```

- **Discount schedules** become Price Adjustment Tier records (load the catalog first) on a Volume price
  adjustment schedule: Range schedules on the org's Range schedule (the shipped *Standard Price Adjustment
  Tier* first, which the Volume Discount element reads), Slab schedules on a Slab schedule (created if the org
  has none; a Tier Discount element must read it). CPQ upper bounds are exclusive, Revenue Cloud's inclusive,
  so whole-number upper bounds drop by one. A schedule with any decimal bound (usage or storage quantities)
  cannot be converted exactly (adjacent tiers would overlap) and is listed for manual rebuild. Tiers get the product's selling model and an effective date of
  2000-01-01. The schedule is left inactive (tier writes fail on an active schedule; inactive schedules still
  price, per Salesforce Labs' measurement). The tier decision tables are refreshed after create and rollback.
  Rollback deletes tiers on products the tool created and schedules it created.
- **Price rules** get a design, in CPQ evaluation order: the pricing-procedure element (Price Adjustment
  Matrix, Formula Based Pricing, Decision Table Lookups, Manual Discount, Aggregate Price), when it applies,
  what it sets, where it goes, and a decision-table CSV (lookup-object rows, or the rule's condition row).
  Configurator-time and header-level rules are marked Manual. The tool does not edit the pricing procedure:
  clone the active one, add the elements, simulate, then activate the clone.
- **Pricing procedure copy:** `apply` also creates `CPQ2RCA_PricingProcedure`, an **inactive** copy of the org's
  active pricing procedure (the original is never changed). Each price rule that sets a line discount or price
  becomes a list group (an Advanced List Filter for its conditions + a Formula Based Pricing step writing the
  pricing tag, e.g. `ItemDiscountPercentage`), inserted before the first manual-discount group so the standard
  discount step applies it. CPQ fields map to tags (`Product Code` -> `ItemProductCode`, `Discount (%)` ->
  `ItemDiscountPercentage`, ...); custom fields need an entry in `runs/<run>/pricing/tag_map.json`, e.g.
  `{"Employee_Count__c": "EmployeeCount"}`. Rules with lookups, summary variables or unmapped fields are reported
  as manual with the reason. Rollback deletes the copy.
- **Lookup price rules -> decision tables:** a rule that reads a CPQ lookup object (e.g. `SBQQ__LookupData__c`)
  and sets the line discount becomes a CSV decision table `CPQ2RCA_Lookup_<n>` (rows from the extract, CPQ product
  ids converted to the loaded Revenue Cloud products, rows for products not loaded are skipped), uploaded into
  version 1, activated and registered on the active pricing recipe as a Price Adjustment Matrix table. The copy gets
  a list group with the rule's conditions and a Price Adjustment Matrix step that writes the row's value to the
  line discount (zero price adjustment, like CPQ setting the field). A rule that sets the list (or special) unit price
  becomes Override rows: the line is priced at the row's value and later discounts apply on top; the line's List
  Price field still shows the price book value. Minimum-only tiers ("employees >= Min") match
  every lower tier, so each row also gets the next tier as an upper bound: the highest tier reached wins. Tested
  fields with no tag mapping are matched to a pricing-context tag of the same name (`Employee_Count__c` ->
  `EmployeeCount`) and reported. Rollback removes the tables, their recipe mappings and the uploaded files.
- **Test price:** `cpq2rca pricing test --target ...` (workflow `pricing_action=test`) prices sample lines (one
  per added rule, 12- and 36-month terms) through the org's procedure and the copy with Salesforce headless pricing,
  and checks each line against the discount the CPQ formula gives. Salesforce prices only with an active procedure,
  so the copy is switched on for the test and off again; quotes keep using the procedure in Revenue Settings.
  Full result: `pricing/procedure_test.json`.
- **Activate:** `cpq2rca pricing activate|deactivate --target ...` (workflow `pricing_action`) switches the copy's
  version on or off. Quotes use it only once Revenue Settings (or a procedure plan) names it. The price test leaves
  an already active copy active; rollback deactivates before deleting.
- **Custom fields in the pricing context:** pricing apply first adds every custom CPQ field the price rules read
  (conditions, formulas, lookup inputs), at the same level as in CPQ: the field on Quote + Order or QuoteLineItem +
  OrderItem (Tooling API; read/edit through the permission set `CPQ2RCA_Migrated_Fields`, assigned to the running
  user — assign it to sales users too and add the field to the quote line editor), an attribute and tag of the same
  name on the pricing context, and the bindings in QuoteEntitiesMapping and OrderEntitiesMapping (one row at a time:
  a whole-mapping PATCH drops sibling bindings). A custom field resolves only to a context attribute of exactly its
  name at the same level; a same-name match on the other level (a quote-line field vs a header attribute) is
  refused. Rollback keeps these additions (Salesforce blocks deleting from an active context, and the context cannot
  be deactivated while the org's procedure uses it); apply reuses them. `pricing check-context` reports, read-only,
  each field's tag, level and the quote field that fills it.
- **Revenue Settings:** `cpq2rca pricing use-copy|use-original|settings --target ...` (workflow `pricing_action`)
  sets or reads the procedure quotes and orders use (Setup > Revenue Settings > Set Up Salesforce Pricing). The
  setting has no API, so the Setup page is driven in headless Chromium (Playwright) after a frontdoor login with the
  run's session; the value is read back after a reload, and a failed switch puts the previous procedure back.
  Screenshots: `pricing/revenue_settings/`. Rollback switches quotes back to the org's procedure before it deletes
  the copy, and keeps the copy if it cannot.
- **Known org difference:** some orgs refuse, at create, the lookup inputs of the copied Price Revision step
  (`ValidStartDate`, `ValidEndDate`, `Region`). The copy drops them and lists each change; check renewal price
  revision in the copy before activating it.
- **Block prices** are listed for manual rebuild.

Output: `pricing/Pricing_Plan.xlsx`, `pricing/decision_tables/*.csv` and the web **Pricing design** page.

## RCA schema

Which RCA fields are required comes from `cpq2rca/knowledge/rca_schema.json`. It is built from the Revenue Cloud
describe snapshot (Winter '27, API 68.0) and ERD in Salesforce Labs'
[Revenue Cloud Foundations](https://github.com/SalesforceLabs/revenue-cloud-foundations) repository (Apache-2.0;
see `cpq2rca/knowledge/NOTICE`). Each field is ranked:

| Importance | Meaning |
|---|---|
| Required | Must be supplied when the record is inserted |
| Recommended | Optional in the schema, but needed for the migrated data to behave as it did in CPQ |
| Set once (create-only) | Cannot be changed after insert, so it must be right on the first load |
| Defaulted | Required, but Salesforce fills a default (e.g. owner) |
| Optional | Everything else |

The CPQ-to-RCA field map and the recommended list are in `cpq2rca/rca_fields.py`. To refresh the schema for a new
Revenue Cloud release:

```bash
git clone --depth 1 https://github.com/SalesforceLabs/revenue-cloud-foundations /tmp/rcf
python tools/build_rca_schema.py /tmp/rcf
pytest tests/test_rca_fields.py
```

The test fails if a mapped field no longer exists in the new schema.

## Optional AI polish

`--ai` (or the checkbox in the UI) rewrites rule summaries and examples with Claude. It sends only the
structured explanation, never transaction data. Set `ANTHROPIC_API_KEY` and `CPQ2RCA_AI_MODEL`. If a call
fails, the deterministic text is kept.

## Layout

```
cpq2rca/catalog.py        CPQ object catalog, refs, suggested RCA targets, load order
cpq2rca/connectors/       salesforce.py (REST, OAuth), mock.py (folder)
cpq2rca/extract.py        Phase 1 extract
cpq2rca/explain.py        rule explainer + complexity scoring
cpq2rca/assess.py         findings, custom fields, graph, summary
cpq2rca/rca_fields.py     RCA required/recommended fields, CPQ field map, selling models
cpq2rca/transactions.py   transaction detail extract + cut-over readiness
cpq2rca/loadfiles.py      Revenue Cloud load files (dry run) + dry check
cpq2rca/reconcile.py      post-load reconciliation (read-only against the target org)
cpq2rca/target.py         Revenue Cloud org check + lookup resolution (read-only)
cpq2rca/knowledge/        rca_schema.json (from Salesforce Labs Revenue Cloud Foundations) + NOTICE
tools/build_rca_schema.py rebuilds rca_schema.json for a new Revenue Cloud release
cpq2rca/report/           docx and xlsx generators, branding (report/logo.png, bundled in the package)
cpq2rca/web/              Flask UI (oauth.py: tester login)
cpq2rca/sample_data/      synthetic CPQ org with deliberate issues
```

## Known limits / next steps

- RCA targets are suggestions. Required fields come from a standard Revenue Cloud build; the target org may add
  its own required custom fields or validation rules. Validate against the target org during mapping (Phase 2).
- Uses REST query paging. Add Bulk API 2.0 before extracting large transactional volumes. The transaction detail
  is skipped (with a warning) for any object above 50,000 records; the counts are still taken.
- Contract net value is the sum of net price x quantity of the active lines (all years of a multi-year deal); it
  is a reconciliation baseline, not ARR.
- Not yet tested against a live org. Run it first on a client sandbox and compare its counts with SOQL.
- Next phases: generate the mapping workbook, then the transform engine, a loader with a cross-reference table,
  and pricing-parity tests.

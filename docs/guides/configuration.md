# Configuration Guide

This guide provides a detailed reference for the `connection.conf` file, which is essential for connecting the `fluvo` tool to your Odoo instance.

## The Connection File

All commands that need to communicate with an Odoo server (e.g., `import`, `export`, `migrate`) require connection details. These are stored in a standard INI-formatted configuration file.

By default, the tool looks for this file at `conf/connection.conf`, but you can specify a different path using the `--config` command-line option.

### File Format and Example

The configuration file must contain a `[Connection]` section with the necessary key-value pairs.


```{code-block} ini
:caption: conf/connection.conf
[Connection]
hostname = localhost
port = 8069
database = my_odoo_db
login = admin
password = my_admin_password
uid = 2
protocol = jsonrpc
```

### Configuration Keys

#### `hostname`
* **Required**: Yes
* **Description**: The IP address or domain name of your Odoo server.
* **Example**: `hostname = odoo.mycompany.com`

#### `port`
* **Required**: Yes
* **Description**: The port your Odoo server is running on. This is typically `8069` for standard Odoo instances.
* **Example**: `port = 8069`

#### `database`
* **Required**: Yes
* **Description**: The name of the Odoo database you want to connect to.
* **Example**: `database = my_production_db`

#### `login`
* **Required**: Yes
* **Description**: The username (login email) of the Odoo user that the tool will use to connect.
* **Example**: `login = admin`

#### `password`
* **Required**: Yes
* **Description**: The password for the specified Odoo user.
* **Example**: `password = my_secret_password`

#### `uid`
* **Required**: Yes
* **Description**: The database ID of the Odoo user identified by the `login` parameter. This is required for making RPC calls.
* **Well-known IDs**:
  * `1`: The default administrator user in Odoo versions prior to 12.0.
  * `2`: The default administrator user in Odoo versions 12.0 and newer.
* **Example**: `uid = 2`

#### `protocol`
* **Required**: No
* **Description**: The RPC protocol to use for communication with Odoo. The choice of protocol can significantly impact performance.
* **Default**: `xmlrpc`
* **Available Options**:
  * `xmlrpc` - XML-RPC over HTTP (default, compatible with all Odoo versions)
  * `xmlrpcs` - XML-RPC over HTTPS (secure)
  * `jsonrpc` - JSON-RPC over HTTP (**recommended for Odoo 10+**, ~30% faster)
  * `jsonrpcs` - JSON-RPC over HTTPS (secure, recommended for production)
  * `json2` - JSON-2 API over HTTP (Odoo 19+ only, requires API key)
  * `json2s` - JSON-2 API over HTTPS (Odoo 19+ only, requires API key)

* **Performance Note**: JSON-RPC is approximately 30% faster than XML-RPC due to more efficient parsing and smaller payload sizes. For Odoo 10 and newer, using `jsonrpc` or `jsonrpcs` is recommended.

* **Odoo 19+ Note**: Odoo 19 introduces the new JSON-2 API which will replace XML-RPC and JSON-RPC in Odoo 20. JSON-2 requires an API key instead of a password. Generate an API key from your Odoo user preferences (Account Security section) and use it in the `password` field.

* **Example**: `protocol = jsonrpcs`

#### Overriding Protocol via CLI

You can override the protocol setting from your config file using the `--protocol` CLI option:

```bash
# Use JSON-RPC for better performance
fluvo import --protocol jsonrpc --connection-file conf/connection.conf ...

# Use JSON-2 for Odoo 19+
fluvo import --protocol json2 --connection-file conf/connection.conf ...
```

#### `user_agent`
* **Required**: No
* **Description**: The `User-Agent` header sent on RPC requests. Mainly needed when your Odoo server sits behind a **Web Application Firewall** (e.g. Cloudflare) that challenges non-browser clients — see the caveat below.
* **Default**: a browser-like User-Agent (so the `json2` connector works out of the box behind Cloudflare).
* **Example**: `user_agent = Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36`
* You can also set it without editing the config via the `FLUVO_USER_AGENT` environment variable. Precedence: config key → env var → built-in browser-like default.

````{admonition} Cloudflare / WAF caveat for json2
:class: warning

If your Odoo is fronted by Cloudflare (or similar bot protection), the `json2`
endpoint can return an opaque **HTTP 403** ("Just a moment…") even with a valid
API key, because the firewall challenges the HTTP client's User-Agent. Fluvo
defaults to a browser-like User-Agent to avoid this; if your edge still blocks it,
set a `user_agent` your WAF allows (XML-RPC and JSON-RPC are unaffected).

**Positional-argument calls (`json2` model introspection).** The `json2`
connector maps *positional* method arguments to parameter names by first fetching
the model's schema over a separate `GET /doc-bearer/<model>.json` request. Some
WAF configurations challenge that `GET` path even when the RPC `POST` itself is
allowed, so a positional call such as
`model.search_read([('x', '=', 1)], ['name'])` would otherwise fail before ever
reaching Odoo.

Fluvo makes this transparent: when the `/doc-bearer/` GET is blocked, it falls
back to the built-in Odoo 19 ORM signatures so positional calls to the standard
methods (`search`, `search_read`, `read`, `write`, `create`, `fields_get`, …) keep
working — no code change needed. It logs a one-line warning the first time it
happens.

If you script against the connection directly and call a **custom** model method
positionally (one fluvo can't know the signature of), either pass its arguments by
keyword or set a `user_agent` your edge allows on the `/doc-bearer/` path:

```python
model.your_custom_method(arg_by_keyword=value)   # skips introspection entirely
```

See [#213](https://github.com/GetFluvo/fluvo/issues/213).
````

```{admonition} Unknown keys are ignored
:class: note

Any key in `[Connection]` that isn't a recognised connection parameter (e.g. an
inline note, or an old credential kept for reference) is **ignored** rather than
causing an error, so your config file can safely hold extra fields.
```

---


```{admonition} Tip
:class: note

On premise, it's advised to use a dedicated API user with the minimal access rights required for the models related to the import, rather than using the main administrator account.
```

### Real world Example

Below is a real world example of connection to a cloud hosted odoo instance on [opaas](https://www.opaas.cloud/).

```{code-block} ini
:caption: conf/connection.conf
[Connection]
hostname = test.yourinstance.opa.as
database = bvnem-test
login = admin
password = secret_password
protocol = jsonrpcs
port = 443
uid = 2
```

---

## Selecting a Connection by Name (Registry)

Instead of passing a file path to every command, a project can name its
connections once in a `fluvo-connections.toml`. The file contains no secrets,
so it is safe to commit. Each entry either points at an existing connection file
or describes the connection inline. An inline entry gives the password as the
name of an environment variable (`password_env`) or as a command that prints it
(`password_cmd`), never as the password itself.

```toml
schema = 1

[connections.test]
file = "conf/test.conf"

[connections.prod]
hostname = "erp.example.com"
database = "prod"
login = "migration@example.com"
protocol = "jsonrpcs"
port = 443
password_env = "FLUVO_PROD_PASSWORD"
```

The same table can live in `pyproject.toml` under `[tool.fluvo]` (with
`schema = 1`) and `[tool.fluvo.connections.<name>]`.

Every command that talks to Odoo accepts `--connection <name>` in place of
`--connection-file <path>`. Give one or the other, not both. Fluvo looks for the
registry in this order:

1. `--registry <path>`
2. `$FLUVO_REGISTRY`
3. `./fluvo-connections.toml`
4. `[tool.fluvo]` in `./pyproject.toml`

It never searches parent or home directories.

```bash
fluvo compare --connection test --against-connection prod \
    --model res.company --key name --fields email,phone
```

`compare --against-connection` takes either a registry name or the path to a
connection file. An existing file path is always used as a file. `auditfile
stage` still takes `--connection-file`, because it writes that path into the
`flows.yml` it generates.

### Where the Secret Comes From

An inline entry names exactly one secret source. There are two routes.

**From an environment variable (`password_env` / `api_key_env`).** Fluvo reads
the variable at run time. This suits a run that addresses one environment: a
secrets manager can wrap the whole command and inject that environment's
secrets.

```bash
<manager> run <project>/<environment> -- fluvo import --connection test ...
```

**From a command (`password_cmd` / `api_key_cmd`).** The value is a command, as
a list of its arguments. Fluvo runs it and uses what it prints as the secret.

```toml
[connections.prod]
hostname = "erp.example.com"
database = "prod"
login = "deploy@example.com"
api_key_cmd = ["<manager>", "run", "<project>/prod", "--", "printenv", "ODOO_API_KEY"]
```

Use this route when one run needs two environments, such as a comparison of
test against production. A wrapped run can inject only one environment's
secrets, and many managers use the same variable names in every environment.
Copying the production key into the test environment would give everyone with
test access that key. With `*_cmd`, each connection fetches its own secret:

```toml
[connections.test]
# ...
api_key_cmd = ["<manager>", "run", "<project>/test", "--", "printenv", "ODOO_API_KEY"]
```

How fluvo runs the command:

- The list is run as is, never through a shell, so quoting and `;` have no
  special meaning.
- It is run only for the connections the command actually uses, at most once
  per run, and before any connection to Odoo.
- Surrounding whitespace is trimmed from what it prints. The terminal stays
  attached, so the manager can ask for an unlock.
- A non-zero exit, a missing program, empty output, or no answer within two
  minutes stops the run with a connection error. The error never contains the
  command's output.
- `fluvo connections list` and `show` display the command but never run it, so
  `secret_set` is `null` for these entries.

Any tool that prints a secret works, for example a password store or a
vault CLI. A `*_cmd` entry runs a program named in the registry, so treat a
registry from a checkout you do not trust as you would its code.

### Listing the Connections

`fluvo connections list` shows every connection in the registry. `fluvo
connections show <name>` shows one. Add `--json` for output that other tools can
read:

```bash
fluvo connections show prod --json
```

```json
{
  "key": "prod",
  "hostname": "erp.example.com",
  "port": 443,
  "database": "prod",
  "protocol": "jsonrpcs",
  "login": "migration@example.com",
  "source": {"registry": "/work/project/fluvo-connections.toml", "key": "prod"},
  "secret_env": "FLUVO_PROD_PASSWORD",
  "secret_set": true
}
```

Neither command ever prints a password or API key. For an inline entry,
`secret_env` names the environment variable and `secret_set` says whether it is
set, so a script can check that a run will authenticate before it starts. For a
`file =` entry, `source.file` is the connection file, the fields come from that
file, and `secret_set` says whether it has a password. A broken entry is
reported with an `error` field; it does not stop the listing.

### One Registry, Every Environment Branch

Some projects keep one branch per environment (for example `test`, `uat` and
`prod`) and promote commits from one branch to the next. Each branch then has
its own copy of `pyproject.toml`, and those copies can differ.

Keep the same connection table, with every environment's name, in each branch:

```toml
[tool.fluvo]
schema = 1

[tool.fluvo.connections.test]
hostname = "test.example.com"
database = "test"
login = "deploy@example.com"
password_env = "FLUVO_TEST_PASSWORD"

[tool.fluvo.connections.uat]
hostname = "uat.example.com"
database = "uat"
login = "deploy@example.com"
password_env = "FLUVO_UAT_PASSWORD"

[tool.fluvo.connections.prod]
hostname = "erp.example.com"
database = "prod"
login = "deploy@example.com"
password_env = "FLUVO_PROD_PASSWORD"
```

The table holds no secrets, so promoting it between branches is safe. A run
picks its environment only by name. Fluvo never looks at which branch is checked
out, so a run on the `test` branch can still reach production with
`--connection prod`. A comparison of test against production works from any
branch:

```bash
fluvo compare --connection test --against-connection prod --catalogue config --output-dir cfg-diff
```

Whether a run can reach an environment depends only on whether its secret
variable is set where the run happens. Set the production password only on the
machines that may reach production.

## Managing Multiple Environments

Most projects target more than one Odoo instance — a local sandbox, a test/UAT
server, and production. The recommended convention is **one connection file per
environment**, named with the environment as a prefix:

```text
conf/
├── local_connection.conf
├── test_connection.conf
└── prod_connection.conf
```

You select the environment simply by pointing `--connection-file` at the matching
file:

```bash
# Import against the test server
fluvo import --connection-file conf/test_connection.conf --file data/products.csv --model product.product

# Same data, against production
fluvo import --connection-file conf/prod_connection.conf --file data/products.csv --model product.product
```

### What the prefix does: isolated recovery files

Fluvo derives the **environment name** from the connection filename — it strips a
trailing `_connection` or `_conn` suffix, so `prod_connection.conf` → `prod`,
`test_connection.conf` → `test`, and a bare `uat.conf` → `uat`.

That environment name is then used to **keep each environment's fail/recovery files
separate**. When an import produces a [fail file](importing_data.md), it is written
into an environment subfolder next to your data rather than alongside it:

```text
data/
├── products.csv
├── test/
│   └── product_product_fail.csv   # from test_connection.conf
└── prod/
    └── product_product_fail.csv   # from prod_connection.conf
```

This means a `--fail` recovery run for production never picks up rows that failed
against test (or vice-versa) — each environment retries only its own failures. The
subfolder is created automatically; if the connection file has no recognisable
prefix, fail files stay in the data directory as before.

```{admonition} Tip
:class: note

Keep credentials out of version control: commit a `conf/*.conf.example` template and
add the real `conf/*_connection.conf` files to your `.gitignore`.
```

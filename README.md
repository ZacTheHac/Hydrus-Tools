# Hydrus-Tools
A collection of tools I have written to perform complex actions in Hydrus via the API


# Hydrus URL Migrator - Hydrus_migrate_urls.py

A Python CLI utility for searching, migrating, replacing, or deleting known URLs on files in **Hydrus Network** via the Hydrus Client API. It supports both standard host-domain matching (including subdomains) and regular expressions, features dry runs with anomaly/outlier detection, and writes detailed JSON logs for auditing and rollbacks.

## Requirements & Setup

* **Python 3.10+**
* **[`requests`](https://pypi.org/project/requests/) library**:
```bash
pip install requests

```


* **Hydrus Client API Key**: Generate an access key in Hydrus under **services → review → local → client api**.
* **Search / Fetch files Permission (`ID 3`)**: Required for actually getting the files, even on dry runs.
* **Import and Edit URLs (`ID 0`)**: Required for live runs of migrations, additions, deletions, and rollbacks (dry runs can run without it and warn you beforehand).



---

## Command-Line Flags

| Flag | Type (Default) | Description |
| --- | --- | --- |
| `--api-url` | `str` (`http://127.0.0.1:45869`) | Base URL for the Hydrus Client API. |
| `--api-key` | `str` | 64-character Hydrus Client API access key. If omitted, you will be prompted interactively. |
| `--old-domain` | `str` | Old domain (e.g. `oldsite.com`) or regular expression (e.g. `(?P<baddomain>^https?://*DOMAIN*\.net/(posts/)?-)(?P<https>https?:/)(/)?(?P<origurl>.*$)`) to match against known URLs. |
| `--new-domain` | `str` | Replacement domain (e.g., `newsite.com`) or regex substitution string (e.g. `\g<https>/\g<origurl>`). Not needed in `delete` mode. |
| `--regex` | flag (`False`) | Forces treating `--old-domain` as a regular expression and `--new-domain` as a regex substitution. Mutually exclusive with `--domain`. |
| `--domain` | flag (`False`) | Forces standard host-domain matching/replacement even if the input looks like a regex. Mutually exclusive with `--regex`. |
| `--mode` | `add`, `replace`, `delete` | `add`: associate transformed URLs alongside existing ones. `replace`: add transformed URLs and remove matching old URLs. `delete`: remove matching old URLs without adding replacements. |
| `--dry-run` | flag (`False`) | Simulates changes, checks anomalies, writes a dry-run JSON log, and prompts to preview (`print`) or execute (`yes, run`) without modifying Hydrus first. |
| `--log-file` | `str` (hydrus_url_migration_*timestamp*.json) | Custom path for the JSON output log (`hydrus_url_migration_[DRYRUN_]YYYYMMDD_HHMMSS.json` or `hydrus_url_ROLLBACK_YYYYMMDD_HHMMSS.json`). |
| `--batch-size` | `int` (`500`) | Number of file IDs per `/get_files/file_metadata` request. |
| `--rollback` | `LOG_FILE` | Path to a previous **live** migration JSON log to revert (re-adds removed URLs and removes added URLs). |
| `--verbose` | flag (`False`) | Prints per-file status lines (`[DRY RUN]`, `[UPDATED]`, `[REVERTED]`, `[ERROR]`) and automatically prints anomaly details instead of using the compact in-place progress tracker. |

---

## How to Use It

1. **Have a source that moved to a new domain name**: for many reasons, a website may change their domain name, or multiple sites may use the same structure and have repeat data, so you want URLs to apply to either. Pass that info as `--old-domain oldsite.com --new-domain newsite.com`
2. **Start with `--dry-run`**: Whenever possible, run with `--dry-run` first. No changes are written to Hydrus until you explicitly type `yes, run` at the confirmation prompt.
3. **Interactive prompts fill in missing arguments**: Any required options not passed on the CLI (such as `--api-key`, `--mode`, `--old-domain`, or `--new-domain`) will be requested interactively. If neither `--regex` nor `--domain` is passed, the script inspects `--old-domain` and auto-enables regex or domain mode, or asks when ambiguous.
4. **In-place progress vs. `--verbose`**:
	* **Default**: Clears and redraws a compact progress block showing current file progress and percentage, ETA, running tally of URLs added/removed, average URLs added/removed per modified file (1 decimal place, e.g., `1.5`), and error count. During the anomaly check, if outliers are found, it asks whether you want to print them.
	* **Verbose (`--verbose`)**: Prints every file update/error line as it runs and prints all outlier details automatically.


5. **Previewing & executing**: After a dry run with changes, you can type `print` to inspect all planned per-file URL changes, type `yes, run` to apply them and save a live log. Entering anything else cancels.
6. **Rolling back a live run**: Pass the **live** migration JSON log (not a `DRYRUN_` log or a `ROLLBACK_` log) to `--rollback`. You can type `print` to preview the rollback changes and must type `yes, rollback` to apply the reversal.

---

## Example Commands

### 1. Simple Domain Addition

Finds files with known URLs on `oldsite.com` (including subdomains like `static.oldsite.com`) and adds `newsite.org` URLs alongside the existing ones:

```bash
python Hydrus_migrate_urls.py \
  --api-key "YOUR_64_CHAR_API_KEY" \
  --old-domain "oldsite.com" \
  --new-domain "newsite.org" \
  --mode add \
  --dry-run

```

### 1. Domain Addition (No subdomains)

Finds files with known URLs on `oldsite.com` (**EX**cluding subdomains like `static.oldsite.com`) and adds `newsite.org` URLs alongside the existing ones:

```bash
python Hydrus_migrate_urls.py \
  --api-key "YOUR_64_CHAR_API_KEY" \
  --regex \
  --old-domain "^(?P<http>https?://)(oldsite\.com)(?P<rest>.*)" \
  --new-domain "\g<http>newsite.com\g<rest>" \
  --mode add \
  --dry-run

```

### 2. Malformed URL Replacement

Uses named capture groups to fix malformed URLs (such as `http:/domain.net/...` mis-parsed onto a host as `https://domain.net/http:/domain.net/...`) and replaces them with the cleaned URL while removing the old one:

```bash
python Hydrus_migrate_urls.py \
  --api-key "YOUR_64_CHAR_API_KEY" \
  --regex \
  --old-domain "(?P<baddomain>^https?://domain\.net/(posts/)?-)(?P<https>https?:/)(/)?(?P<origurl>.*$)" \
  --new-domain "\g<https>/\g<origurl>" \
  --mode replace \
  --dry-run

```

### 3. Deleting Matching URLs Only

Removes URLs matching `deadsite.example` without adding any replacement URLs:

```bash
python Hydrus_migrate_urls.py \
  --api-key "YOUR_64_CHAR_API_KEY" \
  --old-domain "deadsite.example" \
  --mode delete \
  --dry-run

```

### 4. Rolling Back a Live Migration

Reverts a previously applied live run using its generated JSON log file:

```bash
python Hydrus_migrate_urls.py \
  --api-key "YOUR_64_CHAR_API_KEY" \
  --rollback "hydrus_url_migration_20261214_023000.json"

```

---

## Important Details & Edge Cases

* **Subdomain behavior**: Non-regex domain matching (`--domain` or default domain mode) matches `old_domain` **and** any subdomain (`*.old_domain`), preserving subdomains on replacement (e.g., `img.old.com` → `img.new.com`). If you only want the exact apex domain without subdomains, use `--regex` (e.g., `^https?://old\.com`).
* **Hydrus v697+ regex search compatibility**: Older Hydrus client API versions (< `697`) lowercased regex search predicates (Hydrus issue `#2122`). The script queries `/api_version` and automatically skips regex search-query workarounds when `hydrus_version >= 697`, while still applying local Python regex matching/substitution.
* **Duplicate URLs & case sensitivity**: In `add` and `replace` modes, a transformed URL is only queued for addition if the exact string is not already in `known_urls` or `urls_to_add`. Keep in mind URL casing differences if Hydrus normalizes or stores variants.
* **Anomaly / outlier check**: After processing, the script computes the average URLs added/removed per modified file and flags files whose counts differ from the half-up rounded average—helpful for catching overly broad regexes or unexpected multi-URL matches before going live.
* **Backups**: Always back up your Hydrus database before running live migrations or rollbacks on large libraries.
* **Expected API URL**: The script always assumes that the Hydrus API can be reached at `http://127.0.0.1:45869`. If it is running remotely, on a different port, or otherwise inaccessible via that url, you must pass `--api-url` via the command line, as it is not queried automatically.

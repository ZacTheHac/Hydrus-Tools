# Hydrus URL Migrator - Hydrus_migrate_urls.py
<details>
<summary>A Python CLI utility for searching, migrating, replacing, or deleting known URLs on files in **Hydrus Network** via the Hydrus Client API. It supports both standard host-domain matching (including subdomains) and regular expressions, features dry runs with anomaly/outlier detection, and writes detailed JSON logs for auditing and rollbacks.</summary>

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
</details>

&nbsp;
&nbsp;
&nbsp;
&nbsp;
---
---
&nbsp;
&nbsp;
&nbsp;
&nbsp;

# Hydrus Regex Tagger - hydrus_regex_tagger.py

<details>
<summary>A CLI utility for **Hydrus Network** that derives structured tags from existing tags using regex capture groups or wildcard matching, resolves sibling replacements, detects anomalies (shape outliers, low-occurrence tags, and namespace clashes), supports interactive tag editing with anomaly re-checks, opens search pages in the Hydrus GUI, and writes JSON audit logs with rollback support.</summary>

---

## Getting Started

### Prerequisites

* **Python 3.10+**
* **`requests`** (`pip install requests`)
* **Hydrus Client API Key**: Generate an access key in Hydrus under **services → review → local → client api**.
* **Permission `2` (Edit File Tags)** is required to apply tags or run rollbacks (otherwise the script runs in dry-run-only mode).
* **Permission `4` (Manage Pages)** is required to open GUI search pages.

## Command-Line Flags

| Flag | Input Type | Default | Group / Stand-In | Description |
| --- | --- | --- | --- | --- |
| `--access-key` | `string` (64-hex token) | Prompted | Auth | 64-character Hydrus Client API access key (needs edit-tags for writes/rollbacks; manage-pages for GUI tabs). |
| `--search-tag` | `string` (tag / wildcard / regex) | Prompted | **Source A** (mutually exclusive with `--hashes`) | Hydrus search query to retrieve files (supports wildcards and regex-style queries). |
| `--hashes` | `file path` (to a newline-delimited SHA256 list) | `hashes.txt` | **Source B** (mutually exclusive with `--search-tag`) | Path to a text file containing newline-separated SHA256 hashes (`#` comments and blank lines ignored). |
| `--tag-pattern` | `regex` | Prompted / derived | **Matcher** (pairs with `--tag-template`) | Regex to match against explicit tags on files to capture groups for substitution into `--tag-template`. |
| `--tag-template` | `string` (regex substituition template) | Prompted | **Substituition** (pairs with `--tag-pattern`) | Substitution pattern (e.g., `comic:\g<comic>` or `page:\g<2>`) rendered from matched tag groups. |
| `--target-tag-service` | `string` (service name) | `my tags` | Target | Name of the local Hydrus tag service where tags are added or rolled back. |
| `--api-url` | `url` | `http://127.0.0.1:45869` | Connection | Base URL for the Hydrus Client API. |
| `--apply` | `boolean` flag | `false` | Execution mode | Skips the interactive dry-run confirmation and applies all proposed tags immediately (still blocked without permission `2`). |
| `--rollback` | `file path` (JSON log) | None | **Undo** | Path to a previous run's JSON audit log to revert tags added during that run. |

*If omitted, the script interactively prompts for the missing steps (and supports pasting SHA256 hashes inline until a blank line).

---


## Ready-to-Use Examples

### 1. Named Regex Capture Groups (Comic & Page)

Extracts `comic` and `page` from `title` tags and normalizes leading zeros on page numbers:

```bash
python hydrus_regex_tagger.py \
  --search-tag "title:*page*" \
  --tag-pattern 'title:(?P<comic>.+) ?: ?page ?0*(?P<page>\d+).*' \
  --tag-template 'comic:\g<comic>' \
  --tag-template 'page:\g<page>' \
  --access-key "YOUR_64_CHAR_KEY" \
  --target-tag-service "my tags"

```

### 2. Simple Wildcard Source Query + Group Templates

Uses a wildcard search query and positional template groups (`\g<0>`, `\g<1>`, `\g<2>`) to get roughly the same effect as above, but with little regex to extract the `comic`, `creator`, and `page` tags:

```bash
python hydrus_regex_tagger.py \
  --search-tag "title:*by*page*" \
  --tag-template 'comic:\g<0>' \
  --tag-template 'creator:\g<1>' \
  --tag-template 'page:\g<2>' \
  --access-key "YOUR_64_CHAR_KEY"

```

### 3. Hash-File Dry Run (Default Interactive Flow)

```bash
python hydrus_regex_tagger.py \
  --hashes hashes.txt \
  --target-tag-service "my tags" \
  --access-key "YOUR_64_CHAR_KEY"

```

### 4. Non-Interactive Apply (`--apply`) - Only way to skip the dry run verification before applying. Only use if you're ABSOLUTELY certain.

```bash
python hydrus_regex_tagger.py \
  --hashes hashes.txt \
  --tag-pattern 'title:(?P<comic>.+) ?: ?page ?0*(?P<page>\d+).*' \
  --tag-template 'comic:\g<comic>' \
  --tag-template 'page:\g<page>' \
  --apply \
  --access-key "YOUR_64_CHAR_KEY"

```

---

## Workflow, Anomaly Checks & Apply Prompts

1. **Preliminary search & metadata fetch:** Regex-style queries are converted to a conservative Hydrus wildcard predicate first, then filtered with `--tag-pattern` in Python.
2. **Sibling resolution & deduplication:** When the key has permission `2`, proposed tags are resolved through sibling chains (`ideal_tag`). Tags already present as explicit tags are skipped; files that matched and already have all rendered tags explicitly are noted and offered as a separate GUI page so you can clean up source tags even when `0` new tags need to be added.
3. **Anomaly detection:**
	* **Unmatched files** (for non-preliminary-regex source modes).
	* **Output Tags outliers** (rendered namespace signatures differing from the common outputs).
	* **Low DB occurrence tags** (fewer than `10` files in Hydrus).
	* **Namespace clashes** (proposed `namespage:value` differs from existing tags in `namespace:` on that file, grouped strictly by namespace).


4. **GUI page integration:** Prompts separately for new-tag files, already-explicit files, and individual anomaly buckets (`ALL`, unmatched, shape, low DB count, and each `ns_clash:<ns>`), creating `page_type=6` pages via `system:hash is in ...` predicates so refreshed pages remain queryable.
5. **Apply choices (dry-run end):**
* `yes, run` — applies only non-anomalous operations (`clean`).
* `Yes, run all weirdos` — applies all proposed operations, including anomalously-flagged files (`all`).
* `edit tags` — lets you pick recurring anomalous proposed tags (or via look-up on proposed tags), apply replacements, re-run anomaly detection, and re-offer Hydrus pages before deciding.
* Anything else — exits without modifying Hydrus.



---

## Rollbacks & Audit Logs

Every run writes a JSON record to `hydrus_tag_logs/hydrus_tag_run_<UTC_TIMESTAMP>.json` (relative to the script directory).

To revert tags added by a non-dry-run log:

```bash
python hydrus_regex_tagger.py \
  --rollback hydrus_tag_logs/hydrus_tag_run_20261218T000000Z.json \
  --target-tag-service "my tags" \
  --access-key "YOUR_64_CHAR_KEY"

```

* Rollbacks send `ACTION_DELETE` (`1`) for each operation's `added_tags` on the recorded `target_tag_service` and write a new `rollback` JSON log.
* Logs with `"dry_run": true` are skipped because no tags were written.

---

## Important Details & Edge Cases

* **Duplicate replacements drop files from active ops:** If replacing a tag produces one already present on the file, deduplication can leave a file with `0` remaining new tags—reducing the active count even if only a few occurrences were rewritten.
* **Empty `clean` runs:** If `yes, run` results in `0` non-anomalous files (for example, everything still has a namespace clash), nothing is applied; use `Yes, run all weirdos` if you intentionally want to push those through.
* **Outer quotes & casing:** Accidental surrounding single/double quotes are stripped on inputs, and SHA256 hashes are lowercased.
* **Permission enforcement:** Missing permission `2` forces dry-run-only mode and ignores `--apply`; missing permission `4` skips GUI page prompts.
* **Template syntax:** Use Python `re` group expansion syntax (`\g<name>` or `\g<0>`). Invalid regexes or bad group references fail fast before writes.
</details>
import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Iterable
from urllib.parse import quote
import requests

#examples:
'''
python hydrus_regex_tagger.py \
  --access-key "YOUR_64_CHAR_KEY" \
  --tag-pattern "^title:(?P<comic>.+?) by (?P<artist>.+?) page (?P<page>\d+)$" \
  --tag-template 'comic:\g<comic>' \
  --tag-template 'creator:\g<artist>' \
  --tag-template 'page:\g<page>'
  ''' #parses a title like "title:comic name by artist page 45" into comic:comic name, creator:artist, and page:45 tags

#rollbacks: python hydrus_regex_tagger.py --access-key "YOUR_64_CHAR_KEY" --rollback hydrus_tag_logs/hydrus_tag_run_20261214T091900Z.json

DEFAULT_API_URL = "http://127.0.0.1:45869"
DEFAULT_TARGET_TAG_SERVICE = "my tags"
DEFAULT_HASHES_FILE = "hashes.txt"
LOG_DIR = Path("hydrus_tag_logs")

# Hydrus /add_tags/add_tags action enum: 0 = add, 1 = delete/remove
ACTION_ADD = 0
ACTION_DELETE = 1

# Hydrus basic permission IDs: 2 = Edit File Tags
PERM_EDIT_TAGS = 2

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REGEX_LOOKAHEAD_RE = re.compile(
	r"(\^\S|\$\b|\(\?P?<|\.\*|\.\+?\?|\\d|\\w|\\s|\[[^\]]+\])"
)


class HydrusClient:
	def __init__(self, base_url: str, access_key: str, timeout: int = 30) -> None:
		self.base_url = base_url.rstrip("/")
		self.access_key = access_key.strip()
		self.timeout = timeout
		self.session = requests.Session()
		self.session.headers.update(
			{
				"Hydrus-Client-API-Access-Key": self.access_key,
				"Accept": "application/json",
			}
		)

	def _get(self, path: str, params: dict[str, str] | None = None) -> dict:
		url = f"{self.base_url}{path}"
		resp = self.session.get(url, params=params, timeout=self.timeout)
		self._raise_helpful(resp, path)
		return resp.json()

	def _post(self, path: str, payload: dict) -> dict:
		url = f"{self.base_url}{path}"
		resp = self.session.post(url, json=payload, timeout=self.timeout)
		self._raise_helpful(resp, path)
		return resp.json() if resp.content else {}

	@staticmethod
	def _raise_helpful(resp: requests.Response, path: str) -> None:
		if resp.status_code == 401:
			raise RuntimeError(
				f"Hydrus API returned 401 Unauthorized on {path}. Check your access key."
			)
		if resp.status_code == 403:
			raise RuntimeError(
				f"Hydrus API returned 403 Forbidden on {path}. "
				f"Verify the access key has required permissions: {resp.text}"
			)
		resp.raise_for_status()

	def verify_api_and_key(self) -> dict:
		try:
			ver_data = self._get("/api_version")
		except requests.RequestException as exc:
			raise RuntimeError(
				f"Cannot reach Hydrus Client API at {self.base_url}. "
				f"Ensure Hydrus is running and Client API is enabled under services -> edit. ({exc})"
			) from exc

		key_info = self._get("/verify_access_key")
		permits_everything = bool(key_info.get("permits_everything", False))
		basic_perms = set(key_info.get("basic_permissions", []))

		if not permits_everything and PERM_EDIT_TAGS not in basic_perms:
			raise RuntimeError(
				f"Access key '{key_info.get('name', 'unknown')}' lacks 'Edit File Tags' "
				f"(permission {PERM_EDIT_TAGS}). Found basic_permissions={sorted(basic_perms)}."
			)

		return {
			"api_version": ver_data.get("version"),
			"key_name": key_info.get("name"),
			"permits_everything": permits_everything,
			"basic_permissions": sorted(basic_perms),
			"human_description": key_info.get("human_description", ""),
		}

	def verify_tag_service(self, service_name: str) -> dict:
		services_data = self._get("/get_services")
		services = services_data.get("services", {})
		for service_key, info in services.items():
			if isinstance(info, dict) and info.get("name") == service_name:
				return {"service_key": service_key, "name": info.get("name"), "type": info.get("type")}
		available = [
			info.get("name")
			for info in services.values()
			if isinstance(info, dict) and "name" in info
		]
		raise ValueError(
			f"Tag service '{service_name}' not found in Hydrus. Available services: {available}"
		)

	def search_file_ids(self, search_predicates: list[str]) -> list[int]:
		encoded_tags = quote(json.dumps(search_predicates), safe="")
		url = f"{self.base_url}/get_files/search_files?tags={encoded_tags}"
		resp = self.session.get(url, timeout=self.timeout)
		self._raise_helpful(resp, "/get_files/search_files")
		return resp.json().get("file_ids", [])

	def fetch_metadata(
		self,
		*,
		file_ids: list[int] | None = None,
		hashes: list[str] | None = None,
		batch_size: int = 250,
	) -> list[dict]:
		items = file_ids if file_ids is not None else (hashes or [])
		param_name = "file_ids" if file_ids is not None else "hashes"
		results: list[dict] = []

		for idx in range(0, len(items), batch_size):
			chunk = items[idx : idx + batch_size]
			encoded = quote(json.dumps(chunk), safe="")
			url = f"{self.base_url}/get_files/file_metadata?{param_name}={encoded}"
			resp = self.session.get(url, timeout=self.timeout)
			self._raise_helpful(resp, "/get_files/file_metadata")
			results.extend(resp.json().get("metadata", []))

		return results

	def apply_tag_action(
		self,
		hashes: list[str],
		service_name: str,
		tags: list[str],
		action: int,
	) -> None:
		if not hashes or not tags:
			return
		payload = {
			"hashes": hashes,
			"service_names_to_actions_to_tags": {
				service_name: {
					str(action): tags,
				}
			},
		}
		self._post("/add_tags/add_tags", payload)


def prompt_if_missing(value: str | None, prompt_text: str, *, required: bool = True) -> str:
	if value is not None and value.strip() != "":
		return value.strip()
	while True:
		entered = input(prompt_text).strip()
		if entered or not required:
			return entered
		print("Input cannot be empty. Please try again.")


def prompt_templates_if_missing(templates: list[str] | None) -> list[str]:
	if templates:
		cleaned = [t.strip() for t in templates if t and t.strip()]
		if cleaned:
			return cleaned

	print(
		"Enter one or more tag templates (e.g., comic:\\g<comic>). "
		"Press Enter on an empty line to finish:"
	)
	collected: list[str] = []
	while True:
		line = input(f"  template[{len(collected) + 1}]: ").strip()
		if not line:
			if collected:
				return collected
			print("At least one tag template is required.")
			continue
		collected.append(line)


def parse_hash_lines(raw_text: str) -> list[str]:
	valid_hashes: list[str] = []
	invalid_lines: list[str] = []
	for line in raw_text.splitlines():
		item = line.strip().lower()
		if not item or item.startswith("#"):
			continue
		if SHA256_RE.match(item):
			valid_hashes.append(item)
		else:
			invalid_lines.append(item)
	if invalid_lines:
		raise ValueError(
			f"Found non-SHA256 hash lines ({len(invalid_lines)}): {invalid_lines[:5]}"
		)
	return valid_hashes


def looks_like_regex_search(text: str) -> bool:
	return bool(REGEX_LOOKAHEAD_RE.search(text))


def resolve_source(
	script_dir: Path,
	cli_hashes: str | None,
	user_source_input: str,
) -> tuple[str, list[int] | None, list[str] | None]:
	"""
	Returns (source_mode_label, file_ids, hashes).
	Rules:
	  - If --hashes is passed, load hashes from that file path.
	  - If user_source_input is blank, load hashes.txt in script_dir.
	  - If user_source_input is a file in script_dir (or existing path), load hashes from it.
	  - If user_source_input is newline-separated SHA256 hashes, use those hashes directly.
	  - Otherwise treat user_source_input as a Hydrus search query (normal vs regex).
	"""
	if cli_hashes:
		path = Path(cli_hashes)
		if not path.is_absolute():
			path = script_dir / path
		if not path.exists():
			raise FileNotFoundError(f"Hashes file not found: {path}")
		hashes = parse_hash_lines(path.read_text(encoding="utf-8"))
		return f"file:{path.name}", None, hashes

	raw = user_source_input.strip()

	# 1. Blank -> hashes.txt in same folder as script
	if raw == "":
		default_path = script_dir / DEFAULT_HASHES_FILE
		if not default_path.exists():
			raise FileNotFoundError(
				f"Source was left blank, but '{default_path}' does not exist."
			)
		hashes = parse_hash_lines(default_path.read_text(encoding="utf-8"))
		return f"file:{DEFAULT_HASHES_FILE}", None, hashes

	# 2. Existing file in same folder (or path)
	candidate_file = script_dir / raw
	if "\n" not in raw and candidate_file.is_file():
		hashes = parse_hash_lines(candidate_file.read_text(encoding="utf-8"))
		return f"file:{raw}", None, hashes

	# 3. Pasted list of SHA256 hashes (single or multi-line)
	lines = [ln.strip().lower() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")]
	if lines and all(SHA256_RE.match(ln) for ln in lines):
		return "inline_hashes", None, lines

	# 4. Otherwise treat as Hydrus search query (normal tag vs regex predicate)
	if looks_like_regex_search(raw):
		# Hydrus regex tag search uses system:tag matches "<regex>"
		predicate = raw if raw.startswith("system:tag ") else f'system:tag matches "{raw}"'
		return "search_regex", [predicate], None  # type: ignore[list-item]

	return "search_normal", [raw], None  # type: ignore[list-item]


def extract_all_tags(file_meta: dict) -> set[str]:
	tags: set[str] = set()
	for service_data in file_meta.get("tags", {}).values():
		for bucket_name in ("storage_tags", "display_tags"):
			bucket = service_data.get(bucket_name, {})
			if isinstance(bucket, dict):
				for tag_list in bucket.values():
					if isinstance(tag_list, list):
						tags.update(tag_list)
	return tags


def derive_tags_for_file(
	existing_tags: Iterable[str],
	compiled_pattern: re.Pattern[str],
	templates: list[str],
) -> list[str]:
	existing_set = set(existing_tags)
	added: list[str] = []
	seen: set[str] = set()

	for tag in existing_set:
		match = compiled_pattern.match(tag)
		if not match:
			continue
		for tpl in templates:
			rendered = match.expand(tpl).strip()
			if rendered and rendered not in existing_set and rendered not in seen:
				seen.add(rendered)
				added.append(rendered)

	return added


def write_json_log(log_record: dict, script_dir: Path) -> Path:
	log_dir = script_dir / LOG_DIR
	log_dir.mkdir(parents=True, exist_ok=True)
	ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
	log_path = log_dir / f"hydrus_tag_run_{ts}.json"
	log_path.write_text(json.dumps(log_record, indent=2), encoding="utf-8")
	return log_path


def run_rollback(client: HydrusClient, log_file: Path, script_dir: Path) -> None:
	path = log_file if log_file.is_absolute() else (script_dir / log_file)
	if not path.exists():
		raise FileNotFoundError(f"Log file not found: {path}")

	record = json.loads(path.read_text(encoding="utf-8"))
	if record.get("dry_run", True):
		print("Warning: This log file was from a DRY RUN (no tags were ever applied to Hydrus).")
		return

	service_name = record["target_tag_service"]
	client.verify_tag_service(service_name)

	operations = record.get("operations", [])
	if not operations:
		print("Log contains no applied tag operations to roll back.")
		return

	undone_entries: list[dict] = []
	for op in operations:
		file_hash = op["hash"]
		tags_to_remove = op["added_tags"]
		if not tags_to_remove:
			continue
		client.apply_tag_action([file_hash], service_name, tags_to_remove, ACTION_DELETE)
		undone_entries.append({"hash": file_hash, "removed_tags": tags_to_remove})

	rollback_record = {
		"action": "rollback",
		"rolled_back_from": str(path),
		"timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
		"target_tag_service": service_name,
		"reverted_count": len(undone_entries),
		"reverted_operations": undone_entries,
	}
	out_log = write_json_log(rollback_record, script_dir)
	print(f"Rollback complete: reverted {len(undone_entries)} files. Rollback log: {out_log}")


def parse_args() -> argparse.Namespace:
	parser = argparse.ArgumentParser(
		description="Regex-based tag generator for Hydrus Network Client API with JSON audit logs."
	)
	parser.add_argument("--tag-pattern", dest="tag_pattern", help="Regex pattern to match existing tags.")
	parser.add_argument(
		"--tag-template",
		dest="tag_templates",
		action="append",
		help="Replacement template (repeatable, e.g. --tag-template 'comic:\\g<comic>').",
	)
	parser.add_argument("--hashes", dest="hashes_file", help="Path to hashes file.")
	parser.add_argument(
		"--api-url",
		dest="api_url",
		default=DEFAULT_API_URL,
		help=f"Hydrus Client API base URL (default: {DEFAULT_API_URL}).",
	)
	parser.add_argument("--access-key", dest="access_key", help="64-character Hydrus API access key.")
	parser.add_argument(
		"--target-tag-service",
		dest="target_tag_service",
		default=DEFAULT_TARGET_TAG_SERVICE,
		help=f"Target local tag service name (default: {DEFAULT_TARGET_TAG_SERVICE}).",
	)
	parser.add_argument(
		"--apply",
		action="store_true",
		help="Actually apply tags in Hydrus (default is dry-run preview).",
	)
	parser.add_argument(
		"--rollback",
		dest="rollback_log",
		help="Path to a previous run JSON log file to undo added tags.",
	)
	return parser.parse_args()


def main() -> None:
	args = parse_args()
	script_dir = Path(__file__).resolve().parent
	dry_run = not args.apply

	api_url = prompt_if_missing(args.api_url, f"Hydrus API URL [{DEFAULT_API_URL}]: ", required=False) or DEFAULT_API_URL
	access_key = prompt_if_missing(args.access_key, "Hydrus 64-char API access key: ")
	target_service = (
		prompt_if_missing(
			args.target_tag_service,
			f"Target tag service [{DEFAULT_TARGET_TAG_SERVICE}]: ",
			required=False,
		)
		or DEFAULT_TARGET_TAG_SERVICE
	)

	client = HydrusClient(api_url, access_key)
	api_status = client.verify_api_and_key()
	print(
		f"Verified Hydrus API v{api_status['api_version']} | "
		f"Key '{api_status['key_name']}' authorized."
	)

	if args.rollback_log:
		run_rollback(client, Path(args.rollback_log), script_dir)
		return

	client.verify_tag_service(target_service)

	pattern_str = prompt_if_missing(args.tag_pattern, "Tag regex pattern: ")
	try:
		compiled_pattern = re.compile(pattern_str)
	except re.error as exc:
		raise ValueError(f"Invalid regular expression '{pattern_str}': {exc}") from exc

	templates = prompt_templates_if_missing(args.tag_templates)

	if args.hashes_file:
		source_mode, predicates, hashes = resolve_source(script_dir, args.hashes_file, "")
	else:
		print(
			"Source input: [Enter] = hashes.txt | <filename> = file in script folder | "
			"<hashes> = paste SHA256 hashes | <query> = Hydrus search or regex"
		)
		source_raw = input("Source: ")
		source_mode, predicates, hashes = resolve_source(script_dir, None, source_raw)

	if predicates is not None:
		if source_mode == "search_regex":
			print(f"Running regex search predicate: {predicates[0]}")
		else:
			print(f"Running normal tag search: {predicates[0]}")
		file_ids = client.search_file_ids(predicates)
		print(f"Found {len(file_ids)} matching file IDs.")
		metadata_list = client.fetch_metadata(file_ids=file_ids)
	else:
		print(f"Resolving metadata for {len(hashes or [])} hashes ({source_mode})...")
		metadata_list = client.fetch_metadata(hashes=hashes or [])

	planned_ops: list[dict] = []
	for meta in metadata_list:
		file_hash = meta.get("hash")
		if not file_hash:
			continue
		existing = extract_all_tags(meta)
		new_tags = derive_tags_for_file(existing, compiled_pattern, templates)
		if new_tags:
			planned_ops.append(
				{
					"hash": file_hash,
					"added_tags": new_tags,
					"existing_tag_count": len(existing),
				}
			)

	if not planned_ops:
		print("No matching tags produced any new tags to add.")
		return

	for op in planned_ops:
		prefix = "[DRY RUN]" if dry_run else "[APPLY]"
		print(f"{prefix} {op['hash']} -> + {op['added_tags']}")

	if not dry_run:
		for op in planned_ops:
			client.apply_tag_action([op["hash"]], target_service, op["added_tags"], ACTION_ADD)
		print(f"Applied tags to {len(planned_ops)} files on '{target_service}'.")
	else:
		print(f"Dry run only ({len(planned_ops)} files matched). Re-run with --apply to write changes.")

	log_record = {
		"action": "add_tags",
		"timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
		"dry_run": dry_run,
		"api_url": api_url,
		"key_name": api_status["key_name"],
		"target_tag_service": target_service,
		"source_mode": source_mode,
		"tag_pattern": pattern_str,
		"tag_templates": templates,
		"total_files_matched": len(planned_ops),
		"operations": planned_ops,
	}
	log_path = write_json_log(log_record, script_dir)
	print(f"Saved JSON log: {log_path}")


if __name__ == "__main__":
	try:
		main()
	except Exception as exc:
		print(f"Error: {exc}", file=sys.stderr)
		sys.exit(1)
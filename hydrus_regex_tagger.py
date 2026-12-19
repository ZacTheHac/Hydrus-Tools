import argparse
import datetime as dt
import difflib
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable
from urllib.parse import quote
import requests

#examples:
"""
python hydrus_regex_tagger.py \
  --access-key "YOUR_64_CHAR_KEY" \
  --tag-pattern "title:(?P<comic>.+) by (?P<artist>.+) page 0*(?P<page>\d+)" \
  --tag-template 'comic:\g<comic>' \
  --tag-template 'creator:\g<artist>' \
  --tag-template 'page:\g<page>'
""" #parses a title like "title:comic name by artist page 45" into comic:comic name, creator:artist, and page:45 tags
"""
python hydrus_regex_tagger.py \
  --access-key "YOUR_64_CHAR_KEY" \
  --search-tag "title:*by*page*" \
  --tag-template 'comic:\g<0>' \
  --tag-template 'creator:\g<1>' \
  --tag-template 'page:\g<2>'
""" #the same as above, but without requiring regex (To search. the templates still need a LITTLE.)
"""
python hydrus_regex_tagger.py \
	--access-key "YOUR_64_CHAR_KEY" \
	--rollback hydrus_tag_logs/hydrus_tag_run_20261214T091900Z.json
""" #undoes all changes done by the run logged in hydrus_tag_run_20261214T091900Z.json

DEFAULT_API_URL = "http://127.0.0.1:45869"
DEFAULT_TARGET_TAG_SERVICE = "my tags"
DEFAULT_HASHES_FILE = "hashes.txt"
LOG_DIR = Path("hydrus_tag_logs")
LOW_DB_COUNT_THRESHOLD = 10
COMMON_ANOMALY_TAG_MIN_FILES = 3

# Hydrus /add_tags/add_tags action enum: 0 = add, 1 = delete/remove
ACTION_ADD = 0
ACTION_DELETE = 1

# Hydrus basic permission IDs: 2 = Edit File Tags, 4 = Manage Pages (neccesary to open a page on the client)
PERM_EDIT_TAGS = 2
PERM_MANAGE_PAGES = 4

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REGEX_SEARCH_RE = re.compile(
	r"(\^\S|\$\b|\(\?P?<|\(\?:|\(\?=|\(\?!|\.\*|\.\+?\?|\\d|\\D|\\w|\\W|\\s|\\S|\[[^\]]+\]|\{\d+,?\d*\})"
)
WILDCARD_RE = re.compile(r"\*")


def strip_accidental_outer_quotes(text: str) -> str:
	cleaned = text.strip()
	if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
		return cleaned[1:-1].strip()
	return cleaned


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
		self._tag_count_cache: dict[str, int] = {}
		self._sibling_cache: dict[str, str | None] = {}
		self._ancestor_cache: dict[str, set[str]] = {}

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
		can_edit_tags = permits_everything or (PERM_EDIT_TAGS in basic_perms)
		can_manage_pages = permits_everything or (PERM_MANAGE_PAGES in basic_perms)

		return {
			"api_version": ver_data.get("version"),
			"key_name": key_info.get("name"),
			"permits_everything": permits_everything,
			"basic_permissions": sorted(basic_perms),
			"can_edit_tags": can_edit_tags,
			"human_description": key_info.get("human_description", ""),
			"can_manage_pages": can_manage_pages,
		}

	def verify_tag_service(self, service_name: str) -> dict:
		services_data = self._get("/get_services")
		services = services_data.get("services", {})
		for service_key, info in services.items():
			if isinstance(info, dict) and info.get("name") == service_name:
				return {
					"service_key": service_key,
					"name": info.get("name"),
					"type": info.get("type"),
				}
		available = [
			info.get("name")
			for info in services.values()
			if isinstance(info, dict) and "name" in info
		]
		raise ValueError(
			f"Tag service '{service_name}' not found in Hydrus. Available services: {available}"
		)

	def get_default_local_file_service_key(self) -> str | None:
		services_data = self._get("/get_services")
		services = services_data.get("services", {})
		if not isinstance(services, dict):
			return None
		for service_key, info in services.items():
			if not isinstance(info, dict):
				continue
			if info.get("type") == 2 and isinstance(service_key, str) and service_key.strip():
				return service_key.strip()
		return None

	def search_file_ids(self, search_predicates: list[str]) -> list[int]:
		encoded_tags = quote(json.dumps(search_predicates), safe="")
		url = f"{self.base_url}/get_files/search_files?tags={encoded_tags}"
		resp = self.session.get(url, timeout=self.timeout)
		self._raise_helpful(resp, "/get_files/search_files")
		return resp.json().get("file_ids", [])

	def get_tag_file_count(self, tag: str) -> int:
		if tag in self._tag_count_cache:
			return self._tag_count_cache[tag]
		file_ids = self.search_file_ids([tag])
		count = len(file_ids)
		self._tag_count_cache[tag] = count
		return count

	def get_direct_sibling(self, tag: str) -> str | None:
		"""
		Queries /add_tags/get_siblings_and_parents for `tag` and returns the
		resolved `ideal_tag` if one exists and differs from `tag`, otherwise None.
		"""
		if tag in self._sibling_cache:
			return self._sibling_cache[tag]

		data = self._get(
			"/add_tags/get_siblings_and_parents",
			params={"tags": json.dumps([tag])},
		)

		replacement: str | None = None
		if isinstance(data, dict):
			tags_map = data.get("tags")
			entry = None
			if isinstance(tags_map, dict):
				entry = tags_map.get(tag) or tags_map.get(json.dumps([tag]))

			if isinstance(entry, dict):
				# Direct ideal_tag on entry (fallback)
				direct_ideal = entry.get("ideal_tag")
				if (
					isinstance(direct_ideal, str)
					and direct_ideal.strip()
					and direct_ideal.strip() != tag
				):
					replacement = direct_ideal.strip()
				else:
					# Per-service dicts: {service_hex_id: {'ideal_tag': '...', ...}}
					for service_info in entry.values():
						if not isinstance(service_info, dict):
							continue
						ideal = service_info.get("ideal_tag")
						if isinstance(ideal, str) and ideal.strip() and ideal.strip() != tag:
							replacement = ideal.strip()
							break

		self._sibling_cache[tag] = replacement
		return replacement

	def resolve_sibling_chain(self, tag: str, max_hops: int = 10) -> str:
		"""
		Follows sibling mappings until no further sibling exists (with cycle guard).
		"""
		current = tag
		visited: set[str] = {current}
		for _ in range(max_hops):
			nxt = self.get_direct_sibling(current)
			if not nxt or nxt in visited:
				break
			visited.add(nxt)
			current = nxt
		return current

	def get_tag_ancestors(self, tag: str) -> set[str]:
		"""
		Queries /add_tags/get_siblings_and_parents for `tag` (cached per tag) and
		returns all ancestor (parent) tags across tag services.
		"""
		if tag in self._ancestor_cache:
			return set(self._ancestor_cache[tag])

		data = self._get(
			"/add_tags/get_siblings_and_parents",
			params={"tags": json.dumps([tag])},
		)

		ancestors_found: set[str] = set()
		if isinstance(data, dict):
			tags_map = data.get("tags")
			entry = None
			if isinstance(tags_map, dict):
				entry = tags_map.get(tag) or tags_map.get(json.dumps([tag]))

			if isinstance(entry, dict):
				for service_info in entry.values():
					if not isinstance(service_info, dict):
						continue
					ancestors = service_info.get("ancestors")
					if isinstance(ancestors, list):
						for anc in ancestors:
							if isinstance(anc, str) and anc.strip():
								ancestors_found.add(anc.strip())

		self._ancestor_cache[tag] = ancestors_found
		return set(ancestors_found)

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

	def create_new_page(
		self,
		*,
		page_type: int = 6,
		page_name: str | None = None,
		tags: list[str] | None = None,
		hashes: list[str] | None = None,
		file_service_key: str | None = None,
		tag_service_key: str | None = None,
		focus_page: bool = True,
	) -> str | None:
		effective_tags: list[str] = list(tags) if tags else []
		if hashes:
			unique_hashes = list(dict.fromkeys(h.strip() for h in hashes if h and h.strip()))
			if unique_hashes:
				effective_tags.append(f"system:hash is in {', '.join(unique_hashes)}")

		payload: dict = {
			"page_type": page_type,
			"focus_page": focus_page,
		}
		if page_name:
			payload["page_name"] = page_name
		if effective_tags:
			payload["tags"] = effective_tags
		if file_service_key:
			payload["file_service_key"] = file_service_key
		if tag_service_key:
			payload["tag_service_key"] = tag_service_key

		data = self._post("/manage_pages/new_page", payload)
		if isinstance(data, dict):
			page_key = data.get("page_key")
			if isinstance(page_key, str) and page_key.strip():
				return page_key.strip()
		return None


def prompt_if_missing(value: str | None, prompt_text: str, *, required: bool = True) -> str:
	if value is not None and value.strip() != "":
		return strip_accidental_outer_quotes(value)
	while True:
		entered = strip_accidental_outer_quotes(input(prompt_text))
		if entered or not required:
			return entered
		print("Input cannot be empty. Please try again.")


def prompt_templates_if_missing(templates: list[str] | None) -> list[str]:
	if templates:
		cleaned = [strip_accidental_outer_quotes(t) for t in templates if t and t.strip()]
		if cleaned:
			return cleaned

	print(
		"Step 3 - Enter one or more tag templates (e.g., comic:\\g<comic>). "
		"Press Enter on an empty line to finish:"
	)
	collected: list[str] = []
	while True:
		line = strip_accidental_outer_quotes(input(f"  template[{len(collected) + 1}]: "))
		if not line:
			if collected:
				return collected
			print("At least one tag template is required.")
			continue
		collected.append(line)


def looks_like_regex_search(text: str) -> bool:
	return bool(REGEX_SEARCH_RE.search(strip_accidental_outer_quotes(text)))


def looks_like_wildcard_search(text: str) -> bool:
	cleaned = strip_accidental_outer_quotes(text)
	if looks_like_regex_search(cleaned):
		return False
	return bool(WILDCARD_RE.search(cleaned))


def _consume_group(expr: str, start: int) -> int:
	"""Return index immediately after the matching ')' for a '(' at `start`."""
	n = len(expr)
	depth = 1
	j = start + 1
	in_class = False
	while j < n and depth > 0:
		c = expr[j]
		if c == "\\" and j + 1 < n:
			j += 2
			continue
		if c == "[":
			in_class = True
		elif c == "]" and in_class:
			in_class = False
		elif not in_class:
			if c == "(":
				depth += 1
			elif c == ")":
				depth -= 1
		j += 1
	return j


def _consume_char_class(expr: str, start: int) -> int:
	"""Return index immediately after the closing ']' for a '[' at `start`."""
	n = len(expr)
	j = start + 1
	if j < n and expr[j] == "^":
		j += 1
	if j < n and expr[j] == "]":
		j += 1
	while j < n and expr[j] != "]":
		if expr[j] == "\\" and j + 1 < n:
			j += 2
			continue
		j += 1
	return j + 1 if j < n else n


def _consume_quantifier(expr: str, pos: int) -> tuple[int, bool]:
	"""
	If `expr[pos:]` starts with a regex quantifier (*, +, ?, or {m,n}),
	return (next_index_after_quantifier_and_modifier, is_zero_allowed).
	Otherwise return (pos, False).
	"""
	n = len(expr)
	if pos >= n:
		return pos, False

	ch = expr[pos]
	zero_allowed = False
	next_pos = pos

	if ch in ("*", "?"):
		zero_allowed = True
		next_pos = pos + 1
	elif ch == "+":
		zero_allowed = False
		next_pos = pos + 1
	elif ch == "{":
		close_brace = expr.find("}", pos + 1)
		if close_brace != -1:
			brace_body = expr[pos + 1 : close_brace]
			# Match {n}, {,m}, {n,}, or {n,m}
			if re.fullmatch(r"\d*,\d*|\d+", brace_body):
				if (
					brace_body.startswith(",")
					or brace_body.startswith("0,")
					or brace_body == "0"
				):
					zero_allowed = True
				next_pos = close_brace + 1
			else:
				return pos, False
		else:
			return pos, False
	else:
		return pos, False

	# Consume optional lazy ('?') or possessive ('+') modifier
	if next_pos < n and expr[next_pos] in ("?", "+"):
		next_pos += 1

	return next_pos, zero_allowed


def regex_to_hydrus_wildcard_search(regex_expr: str) -> str:
	"""
	Converts a regex into a Hydrus wildcard predicate by turning groups/patterns
	into '*' while preserving literal text and handling optional quantifiers (*, ?, {0,n}).
	Example:
	  '^title:(?P<comic>.+) by (?P<artist>.+) page 0*(?P<page>\\d+)$'
	  -> 'title:* by * page *'
	"""
	expr = strip_accidental_outer_quotes(regex_expr)
	if expr.startswith("^"):
		expr = expr[1:]
	if expr.endswith("$"):
		expr = expr[:-1]

	out: list[str] = []
	i = 0
	n = len(expr)

	while i < n:
		ch = expr[i]

		if ch == "|":
			out.append("*")
			i += 1
			continue

		if ch == "(":
			after_group = _consume_group(expr, i)
			after_quant, _ = _consume_quantifier(expr, after_group)
			out.append("*")
			i = after_quant
			continue

		if ch == "[":
			after_class = _consume_char_class(expr, i)
			after_quant, _ = _consume_quantifier(expr, after_class)
			out.append("*")
			i = after_quant
			continue

		if ch == "\\":
			if i + 1 < n:
				esc_ch = expr[i + 1]
				after_quant, zero_allowed = _consume_quantifier(expr, i + 2)
				if esc_ch.lower() in ("d", "w", "s") or zero_allowed:
					out.append("*")
				else:
					out.append(esc_ch)
				i = after_quant
			else:
				i += 1
			continue

		if ch == ".":
			after_quant, _ = _consume_quantifier(expr, i + 1)
			out.append("*")
			i = after_quant
			continue

		# Any other character (literal or stray quantifier like '*' or '?')
		after_quant, zero_allowed = _consume_quantifier(expr, i + 1)
		if ch in ("*", "?", "+") or zero_allowed:
			out.append("*")
		else:
			out.append(ch)
		i = after_quant

	collapsed: list[str] = []
	for token in "".join(out):
		if token == "*" and collapsed and collapsed[-1] == "*":
			continue
		collapsed.append(token)

	result = "".join(collapsed).strip()
	return result or "*"


def wildcard_to_regex(wildcard_expr: str) -> str:
	"""
	Converts a Hydrus wildcard tag (e.g. 'title:*by*page*') into an anchored regex
	where '*' becomes '.*?' and literal '?' is escaped by re.escape().
	"""
	raw = strip_accidental_outer_quotes(wildcard_expr)
	parts: list[str] = ["^"]
	literal_buf: list[str] = []

	for ch in raw:
		if ch == "*":
			if literal_buf:
				parts.append(re.escape("".join(literal_buf)))
				literal_buf.clear()
			parts.append(".*?")
		else:
			literal_buf.append(ch)

	if literal_buf:
		parts.append(re.escape("".join(literal_buf)))

	parts.append("$")
	return "".join(parts)


def get_source_as_regex(source_query: str | None) -> str | None:
	"""
	If source_query is a regex or wildcard search, returns its regex form.
	Otherwise returns None.
	"""
	if not source_query:
		return None
	cleaned = strip_accidental_outer_quotes(source_query)
	if not cleaned:
		return None
	if looks_like_regex_search(cleaned):
		return cleaned
	if looks_like_wildcard_search(cleaned):
		return wildcard_to_regex(cleaned)
	return None


def resolve_tag_pattern_and_compile(
	cli_tag_pattern: str | None,
	source_query_for_fallback: str | None,
) -> tuple[str, re.Pattern[str], str]:
	"""
	Returns (pattern_str, compiled_regex, derivation_source).
	derivation_source is one of:
	  'explicit', 'from_source_regex', 'from_source_wildcard', 'prompted'.
	"""
	cleaned_source = (
		strip_accidental_outer_quotes(source_query_for_fallback)
		if source_query_for_fallback
		else None
	)
	fallback_regex = get_source_as_regex(cleaned_source)

	if cli_tag_pattern is not None and cli_tag_pattern.strip() != "":
		pattern_str = strip_accidental_outer_quotes(cli_tag_pattern)
		derivation_source = "explicit"
	elif fallback_regex:
		entered = input(
			f"Step 2 - Tag match regex (--tag-pattern) [Enter to use {fallback_regex}]: "
		).strip()
		if entered:
			pattern_str = strip_accidental_outer_quotes(entered)
			derivation_source = "prompted"
		else:
			pattern_str = fallback_regex
			if cleaned_source and looks_like_regex_search(cleaned_source):
				derivation_source = "from_source_regex"
			else:
				derivation_source = "from_source_wildcard"
			print(f"Using regex form of source search as --tag-pattern: {pattern_str}")
	else:
		pattern_str = prompt_if_missing(
			None,
			"Step 2 - Tag match regex (--tag-pattern): ",
			required=True,
		)
		derivation_source = "prompted"

	try:
		compiled = re.compile(pattern_str)
	except re.error as exc:
		raise ValueError(f"Invalid regular expression '{pattern_str}': {exc}") from exc

	return pattern_str, compiled, derivation_source


def build_search_predicate(query_text: str) -> tuple[str, str]:
	cleaned = strip_accidental_outer_quotes(query_text)
	if looks_like_regex_search(cleaned):
		preliminary_wildcard = regex_to_hydrus_wildcard_search(cleaned)
		return "search_regex_preliminary", preliminary_wildcard
	return "search_standard", cleaned


def _extract_hashes_from_chunk(chunk_text: str) -> tuple[list[str], list[str]]:
	"""
	Extracts SHA256 hashes from a line or pasted block.
	Handles whitespace/newline-separated hashes and checks any non-hash tokens.
	"""
	valid: list[str] = []
	invalid: list[str] = []

	for line in chunk_text.splitlines():
		stripped_line = strip_accidental_outer_quotes(line).lower()
		if not stripped_line or stripped_line.startswith("#"):
			continue
		tokens = stripped_line.split()
		for tok in tokens:
			if SHA256_RE.match(tok):
				valid.append(tok)
			else:
				invalid.append(tok)

	return valid, invalid


def parse_hash_lines(raw_text: str) -> list[str]:
	valid_hashes, invalid_lines = _extract_hashes_from_chunk(raw_text)
	if invalid_lines:
		raise ValueError(
			f"Found non-SHA256 hash entries ({len(invalid_lines)}): {invalid_lines[:5]}"
		)
	return valid_hashes


def _collect_interactive_hashes(first_raw: str) -> list[str]:
	"""
	Keeps asking for additional SHA256 hashes one line at a time until a blank
	line is submitted, preventing multi-line pastes from spilling into later prompts.
	"""
	collected: list[str] = []
	invalid: list[str] = []

	first_valid, first_invalid = _extract_hashes_from_chunk(first_raw)
	collected.extend(first_valid)
	invalid.extend(first_invalid)

	print(
		f"Hash input mode ({len(collected)} hash(es) so far). "
		"Paste/enter more SHA256 hashes, then press Enter on a blank line when finished:"
	)
	while True:
		line = input(f"  hash[{len(collected) + 1}]: ")
		if not line.strip():
			break
		line_valid, line_invalid = _extract_hashes_from_chunk(line)
		collected.extend(line_valid)
		invalid.extend(line_invalid)

	if invalid:
		raise ValueError(
			f"Found non-SHA256 hash entries ({len(invalid)}): {invalid[:5]}"
		)
	return collected


def resolve_source(
	script_dir: Path,
	cli_hashes: str | None,
	cli_search_tag: str | None,
) -> tuple[str, list[str] | None, list[str] | None, str | None]:
	"""
	Resolves source first (prompting if --hashes and --search-tag are both omitted).
	Returns (source_mode_label, search_predicates, hashes, effective_search_query).
	"""
	if cli_hashes:
		path = Path(strip_accidental_outer_quotes(cli_hashes))
		if not path.is_absolute():
			path = script_dir / path
		if not path.exists():
			raise FileNotFoundError(f"Hashes file not found: {path}")
		hashes = parse_hash_lines(path.read_text(encoding="utf-8"))
		return f"file:{path.name}", None, hashes, None

	if cli_search_tag and cli_search_tag.strip():
		cleaned = strip_accidental_outer_quotes(cli_search_tag)
		mode, predicate = build_search_predicate(cleaned)
		return mode, [predicate], None, cleaned

	print(
		"Step 1 - Source input: [Enter] = hashes.txt | <filename> = file in script folder | "
		"<hash> = paste SHA256 hashes (blank line ends) | <query> = Hydrus search (* wildcards or regex)"
	)
	first_raw = input("Source: ")
	trimmed_first = strip_accidental_outer_quotes(first_raw)

	# 1. Blank -> hashes.txt in same folder as script
	if trimmed_first == "":
		default_path = script_dir / DEFAULT_HASHES_FILE
		if not default_path.exists():
			raise FileNotFoundError(
				f"Source was left blank, but '{default_path}' does not exist."
			)
		hashes = parse_hash_lines(default_path.read_text(encoding="utf-8"))
		return f"file:{DEFAULT_HASHES_FILE}", None, hashes, None

	# 2. Existing file in same folder
	candidate_file = script_dir / trimmed_first
	if "\n" not in trimmed_first and candidate_file.is_file():
		hashes = parse_hash_lines(candidate_file.read_text(encoding="utf-8"))
		return f"file:{trimmed_first}", None, hashes, None

	# 3. SHA256 hash detected -> keep reading until a blank line is entered
	first_tokens = trimmed_first.lower().split()
	if first_tokens and any(SHA256_RE.match(tok) for tok in first_tokens):
		hashes = _collect_interactive_hashes(first_raw)
		return "inline_hashes", None, hashes, None

	# 4. Otherwise treat as Hydrus search query (standard/wildcard or regex-to-wildcard)
	mode, predicate = build_search_predicate(trimmed_first)
	return mode, [predicate], None, trimmed_first


def _collect_tags_from_bucket(bucket: object) -> set[str]:
	found: set[str] = set()
	if isinstance(bucket, dict):
		for status_key, tag_list in bucket.items():
			if str(status_key) == "2":
				continue
			if isinstance(tag_list, (list, set, tuple)):
				for t in tag_list:
					if isinstance(t, str) and t.strip():
						found.add(t.strip())
	elif isinstance(bucket, (list, set, tuple)):
		for t in bucket:
			if isinstance(t, str) and t.strip():
				found.add(t.strip())
	return found


def extract_explicit_and_all_tags(file_meta: dict) -> tuple[set[str], set[str]]:
	"""
	Returns (explicit_tags, all_reported_tags) from file metadata.
	`explicit_tags` = tags in `storage_tags` (actually stored on the file).
	`all_reported_tags` = `storage_tags` + `display_tags` (includes implied/display tags).
	"""
	explicit_tags: set[str] = set()
	all_tags: set[str] = set()

	tags_obj = file_meta.get("tags", {})
	if not isinstance(tags_obj, dict):
		return explicit_tags, all_tags

	for service_data in tags_obj.values():
		if not isinstance(service_data, dict):
			continue
		stored = _collect_tags_from_bucket(service_data.get("storage_tags"))
		displayed = _collect_tags_from_bucket(service_data.get("display_tags"))
		explicit_tags.update(stored)
		all_tags.update(stored)
		all_tags.update(displayed)

	return explicit_tags, all_tags


def derive_tags_for_file(
	explicit_tags: Iterable[str],
	compiled_pattern: re.Pattern[str],
	templates: list[str],
) -> tuple[list[str], list[str]]:
	"""
	Matches `compiled_pattern` against explicit tags on the file and renders templates.
	Returns (matched_source_tags, rendered_tags).
	"""
	matched_sources: list[str] = []
	rendered_all: list[str] = []
	seen_rendered: set[str] = set()

	for tag in sorted(set(explicit_tags)):
		match = compiled_pattern.match(tag)
		if not match:
			continue
		matched_sources.append(tag)
		for tpl in templates:
			try:
				rendered = match.expand(tpl).strip()
			except re.error as exc:
				raise ValueError(
					f"Template '{tpl}' failed against match for tag '{tag}': {exc}"
				) from exc
			if rendered and rendered not in seen_rendered:
				seen_rendered.add(rendered)
				rendered_all.append(rendered)

	return matched_sources, rendered_all


def resolve_proposed_tags_for_file(
	client: HydrusClient,
	file_hash: str,
	rendered_tags: list[str],
	explicit_tags: set[str],
	all_reported_tags: set[str],
	*,
	can_edit_tags: bool,
) -> tuple[list[str], list[str], list[dict]]:
	"""
	Resolves siblings ONLY on the rendered tags we plan to apply, then keeps any
	tag not already explicitly in `storage_tags` (even if only implied via display_tags
	or sibling/parent relationships).
	Returns (final_tags, implied_only_added, substitutions).
	"""
	final_tags: list[str] = []
	implied_only_added: list[str] = []
	substitutions: list[dict] = []
	seen_final: set[str] = set()

	for raw_tag in rendered_tags:
		ideal_tag = (
			client.resolve_sibling_chain(raw_tag) if can_edit_tags else raw_tag
		)
		if ideal_tag != raw_tag:
			substitutions.append(
				{
					"hash": file_hash,
					"original_tag": raw_tag,
					"sibling_tag": ideal_tag,
				}
			)

		if ideal_tag in seen_final:
			continue
		seen_final.add(ideal_tag)

		# Only skip if already explicitly stored on the file
		if ideal_tag in explicit_tags:
			continue

		final_tags.append(ideal_tag)
		if ideal_tag in all_reported_tags or raw_tag in all_reported_tags:
			implied_only_added.append(ideal_tag)

	return final_tags, implied_only_added, substitutions


def tag_shape_signature(tags: list[str]) -> tuple[str, ...]:
	namespaces: list[str] = []
	for t in sorted(tags):
		if ":" in t:
			namespaces.append(t.split(":", 1)[0])
		else:
			namespaces.append("<unnamespaced>")
	return tuple(namespaces)


def detect_anomalies(
	client: HydrusClient,
	unmatched_hashes: list[str],
	planned_ops: list[dict],
	file_existing_tags: dict[str, set[str]] | None = None,
	*,
	low_count_threshold: int = LOW_DB_COUNT_THRESHOLD,
) -> dict:
	"""
	Detects:
	  - Files that failed to match --tag-pattern (when source_mode is not a preliminary regex search)
	  - Matched files whose rendered tag structure differs from the majority output shape
	  - Proposed tags that appear in fewer than `low_count_threshold` files in Hydrus DB
	  - Namespace clashes where a proposed tag enters a namespace that already has
	    different tags on the file (ignoring cases where the file already has the
	    proposed tag itself), grouped by namespace
	"""
	existing_by_hash = file_existing_tags or {}

	shape_counts: Counter[tuple[str, ...]] = Counter(
		tag_shape_signature(op["rendered_tags"]) for op in planned_ops
	)
	bulk_shape = shape_counts.most_common(1)[0][0] if shape_counts else ()

	outlier_ops: list[dict] = []
	if len(planned_ops) >= 2 and bulk_shape:
		for op in planned_ops:
			sig = tag_shape_signature(op["rendered_tags"])
			if sig != bulk_shape:
				outlier_ops.append(
					{
						"hash": op["hash"],
						"matched_tags": op.get("matched_tags", []),
						"rendered_tags": op["rendered_tags"],
						"added_tags": op["added_tags"],
						"expected_shape": list(bulk_shape),
						"actual_shape": list(sig),
					}
				)

	unique_proposed_tags: list[str] = []
	seen_tags: set[str] = set()
	for op in planned_ops:
		for t in op["added_tags"]:
			if t not in seen_tags:
				seen_tags.add(t)
				unique_proposed_tags.append(t)

	low_count_tags: list[dict] = []
	tag_db_counts: dict[str, int] = {}
	for t in unique_proposed_tags:
		db_count = client.get_tag_file_count(t)
		tag_db_counts[t] = db_count
		if db_count < low_count_threshold:
			low_count_tags.append({"tag": t, "db_file_count": db_count})

	clashes_by_ns: dict[str, list[dict]] = {}
	total_clash_entries = 0
	for op in planned_ops:
		file_hash = op.get("hash")
		if not file_hash:
			continue
		file_tags = existing_by_hash.get(file_hash, set())
		for proposed in op.get("added_tags", []):
			if ":" not in proposed:
				continue
			if proposed in file_tags:
				continue
			ns, _ = proposed.split(":", 1)
			prefix = f"{ns}:"
			conflicting_existing = sorted(
				t for t in file_tags if t.startswith(prefix) and t != proposed
			)
			if conflicting_existing:
				clashes_by_ns.setdefault(ns, []).append(
					{
						"hash": file_hash,
						"matched_tags": op.get("matched_tags", []),
						"proposed_tag": proposed,
						"existing_tags": conflicting_existing,
					}
				)
				total_clash_entries += 1

	grouped_namespace_clashes: dict[str, list[dict]] = {
		ns: clashes_by_ns[ns] for ns in sorted(clashes_by_ns.keys())
	}

	return {
		"unmatched_count": len(unmatched_hashes),
		"unmatched_hashes": unmatched_hashes,
		"bulk_shape": list(bulk_shape),
		"outlier_count": len(outlier_ops),
		"outlier_ops": outlier_ops,
		"low_count_threshold": low_count_threshold,
		"low_count_tag_count": len(low_count_tags),
		"low_count_tags": low_count_tags,
		"proposed_tag_db_counts": tag_db_counts,
		"namespace_clash_count": total_clash_entries,
		"namespace_clashes_by_namespace": grouped_namespace_clashes,
	}


def display_anomalies(anomalies: dict) -> None:
	unmatched = anomalies["unmatched_hashes"]
	outliers = anomalies["outlier_ops"]
	low_count_tags = anomalies["low_count_tags"]
	threshold = anomalies["low_count_threshold"]
	clashes_by_ns = anomalies.get("namespace_clashes_by_namespace", {})
	total_clashes = anomalies.get("namespace_clash_count", 0)

	if not unmatched and not outliers and not low_count_tags and not total_clashes:
		print("Anomaly check: No anomalies detected.")
		return

	print("\n=== ANOMALIES DETECTED ===")
	if unmatched:
		print(f"- Unmatched files ({len(unmatched)}): no tag matched --tag-pattern.")
		for h in unmatched[:10]:
			print(f"    {h}")
		if len(unmatched) > 10:
			print(f"    ... and {len(unmatched) - 10} more.")

	if outliers:
		print(
			f"- Output shape outliers ({len(outliers)}): rendered tag structure differs from "
			f"majority structure {anomalies['bulk_shape']}."
		)
		for item in outliers[:10]:
			matched_label = ", ".join(item.get("matched_tags") or []) or item["hash"]
			print(
				f"    [{matched_label}] -> rendered {item['rendered_tags']} "
				f"(shape {item['actual_shape']} vs bulk {item['expected_shape']})"
			)
		if len(outliers) > 10:
			print(f"    ... and {len(outliers) - 10} more.")

	if low_count_tags:
		print(
			f"- Low DB occurrence tags ({len(low_count_tags)}): proposed tag appears in "
			f"less than {threshold} files in Hydrus."
		)
		for item in low_count_tags[:15]:
			print(f"    '{item['tag']}' -> {item['db_file_count']} file(s) in DB")
		if len(low_count_tags) > 15:
			print(f"    ... and {len(low_count_tags) - 15} more.")

	if clashes_by_ns:
		print(
			f"- Namespace clashes ({total_clashes} across {len(clashes_by_ns)} namespace(s)):"
		)
		for ns, entries in clashes_by_ns.items():
			print(f"    [{ns}] ({len(entries)} file(s)):")
			for item in entries[:10]:
				matched_label = ", ".join(item.get("matched_tags") or []) or item["hash"]
				print(
					f"      [{matched_label}]: proposing '{item['proposed_tag']}', "
					f"already has {item['existing_tags']}"
				)
			if len(entries) > 10:
				print(f"      ... and {len(entries) - 10} more in '{ns}'.")

	print("==========================\n")


def collect_anomaly_buckets(anomalies: dict, matched_ops: list[dict]) -> dict[str, list[str]]:
	"""
	Returns ordered unique hashes grouped by anomaly type:
	  - "all": union of all anomaly hashes
	  - "unmatched": unmatched files
	  - "shape": output shape outliers
	  - "low_count": files with proposed tags below DB count threshold
	  - "ns_clash:<ns>": files with namespace clashes for `<ns>`
	"""
	buckets: dict[str, list[str]] = {}
	seen_by_bucket: dict[str, set[str]] = {}

	def _add(bucket_name: str, h: str | None) -> None:
		if not h:
			return
		seen = seen_by_bucket.setdefault(bucket_name, set())
		if h not in seen:
			seen.add(h)
			buckets.setdefault(bucket_name, []).append(h)

	for h in anomalies.get("unmatched_hashes", []):
		_add("unmatched", h)
		_add("all", h)

	for item in anomalies.get("outlier_ops", []):
		h = item.get("hash")
		_add("shape", h)
		_add("all", h)

	low_tags = {
		entry.get("tag")
		for entry in anomalies.get("low_count_tags", [])
		if entry.get("tag")
	}
	if low_tags:
		for op in matched_ops:
			if any(t in low_tags for t in op.get("added_tags", [])):
				h = op.get("hash")
				_add("low_count", h)
				_add("all", h)

	for ns, entries in anomalies.get("namespace_clashes_by_namespace", {}).items():
		key = f"ns_clash:{ns}"
		for entry in entries:
			h = entry.get("hash")
			_add(key, h)
			_add("all", h)

	return buckets


def collect_anomaly_hashes(anomalies: dict, matched_ops: list[dict]) -> list[str]:
	seen: set[str] = set()
	ordered: list[str] = []

	def _add(h: str | None) -> None:
		if h and h not in seen:
			seen.add(h)
			ordered.append(h)

	for h in anomalies.get("unmatched_hashes", []):
		_add(h)

	for item in anomalies.get("outlier_ops", []):
		_add(item.get("hash"))

	for entries in anomalies.get("namespace_clashes_by_namespace", {}).values():
		for entry in entries:
			_add(entry.get("hash"))

	low_tags = {
		entry.get("tag")
		for entry in anomalies.get("low_count_tags", [])
		if entry.get("tag")
	}
	if low_tags:
		for op in matched_ops:
			if any(t in low_tags for t in op.get("added_tags", [])):
				_add(op.get("hash"))

	return ordered


def _normalize_tag_for_similarity(tag: str) -> str:
	body = tag.split(":", 1)[1] if ":" in tag else tag
	return re.sub(r"[^a-z0-9]+", " ", body.lower()).strip()


def find_matching_proposed_tags(
	query: str,
	ops_with_new_tags: list[dict],
	*,
	cutoff: float = 0.6,
) -> list[tuple[str, int, str]]:
	"""
	Returns `(tag, file_count, match_kind)` for proposed tags that match `query`
	exactly (case-insensitive) or are close by normalized similarity/substring.
	"""
	cleaned_q = strip_accidental_outer_quotes(query).strip()
	if not cleaned_q:
		return []

	counts: Counter[str] = Counter()
	for op in ops_with_new_tags:
		for t in set(op.get("added_tags", [])):
			if isinstance(t, str) and t.strip():
				counts[t.strip()] += 1

	q_lower = cleaned_q.lower()
	exact = [(t, c, "exact") for t, c in counts.items() if t.lower() == q_lower]
	if exact:
		return sorted(exact, key=lambda item: (-item[1], item[0]))

	q_norm = _normalize_tag_for_similarity(cleaned_q)
	scored: list[tuple[float, str, int, str]] = []
	for tag, count in counts.items():
		t_lower = tag.lower()
		if q_lower in t_lower or t_lower in q_lower:
			scored.append((0.9, tag, count, "substring"))
			continue
		t_norm = _normalize_tag_for_similarity(tag)
		if not q_norm or not t_norm:
			continue
		if q_norm in t_norm or t_norm in q_norm:
			scored.append((0.8, tag, count, "similar"))
			continue
		ratio = difflib.SequenceMatcher(None, q_norm, t_norm).ratio()
		if ratio >= cutoff:
			scored.append((ratio, tag, count, "similar"))

	scored.sort(key=lambda item: (-item[0], -item[2], item[1]))
	return [(tag, count, kind) for _, tag, count, kind in scored[:8]]


def suggest_similar_clashing_tag(proposed_tag: str, clash_candidates: Counter[str]) -> str | None:
	"""
	Returns the most common clashing tag in the same namespace if it looks like a
	clean version / sub-portion / close edit of `proposed_tag`.
	"""
	prop_norm = _normalize_tag_for_similarity(proposed_tag)
	if not prop_norm:
		return None

	best_tag: str | None = None
	best_score = 0.0

	for candidate, _ in clash_candidates.most_common():
		if candidate == proposed_tag:
			continue
		cand_norm = _normalize_tag_for_similarity(candidate)
		if not cand_norm:
			continue
		is_subportion = (cand_norm in prop_norm) or (prop_norm in cand_norm)
		ratio = difflib.SequenceMatcher(None, prop_norm, cand_norm).ratio()
		score = max(ratio, 0.75 if is_subportion else 0.0)
		if (is_subportion or ratio >= 0.65) and score > best_score:
			best_score = score
			best_tag = candidate

	return best_tag


def find_common_anomalous_tags(
	ops_with_new_tags: list[dict],
	anomalies: dict,
	*, #the rest of the arguments are non-positional and must be called by name.
	min_files: int = COMMON_ANOMALY_TAG_MIN_FILES,
) -> list[dict]:
	"""
	Finds proposed tags that are flagged as anomalous (low DB count or namespace clash)
	and appear across at least `min_files` proposed operations, along with suggested
	similar clashing tags when available.
	"""
	tag_file_counts: Counter[str] = Counter()
	for op in ops_with_new_tags:
		for t in set(op.get("added_tags", [])):
			tag_file_counts[t] += 1

	low_count_set = {
		entry["tag"]
		for entry in anomalies.get("low_count_tags", [])
		if entry.get("tag")
	}

	clash_counts_by_proposed: dict[str, Counter[str]] = {}
	for entries in anomalies.get("namespace_clashes_by_namespace", {}).values():
		for entry in entries:
			prop = entry.get("proposed_tag")
			if not prop:
				continue
			c = clash_counts_by_proposed.setdefault(prop, Counter())
			for existing in entry.get("existing_tags", []):
				c[existing] += 1

	anomalous_candidate_tags = set(low_count_set) | set(clash_counts_by_proposed.keys())
	common_items: list[dict] = []

	for tag, count in tag_file_counts.most_common():
		if tag not in anomalous_candidate_tags or count < min_files:
			continue
		reasons: list[str] = []
		if tag in low_count_set:
			reasons.append("low DB count")
		clash_counter = clash_counts_by_proposed.get(tag, Counter())
		if clash_counter:
			reasons.append(f"namespace clash ({sum(clash_counter.values())}x)")
		suggestion = suggest_similar_clashing_tag(tag, clash_counter)
		common_items.append(
			{
				"tag": tag,
				"file_count": count,
				"reasons": reasons,
				"suggestion": suggestion,
			}
		)

	return common_items


def apply_tag_replacements_to_ops(
	ops_with_new_tags: list[dict],
	replacements: dict[str, str],
	file_present_tags: dict[str, set[str]],
) -> tuple[list[dict], int, list[dict]]:
	"""
	Applies user-specified tag replacements to `ops_with_new_tags`, deduplicating and
	skipping any replacement tag already present on the file.
	Returns (updated_ops, replaced_occurrence_count, dropped_ops).
	"""
	if not replacements:
		return ops_with_new_tags, 0, []

	normalized_replacements = {
		k.strip(): v.strip()
		for k, v in replacements.items()
		if isinstance(k, str) and k.strip()
	}

	updated_ops: list[dict] = []
	dropped_ops: list[dict] = []
	replaced_count = 0

	for op in ops_with_new_tags:
		file_hash = op.get("hash", "")
		present = file_present_tags.get(file_hash, set())
		new_added: list[str] = []
		seen: set[str] = set()

		for t in op.get("added_tags", []):
			key = t.strip()
			if key in normalized_replacements:
				replacement_tag = normalized_replacements[key]
				replaced_count += 1
				if not replacement_tag or replacement_tag in present:
					continue
				target = replacement_tag
			else:
				target = t

			if target not in seen:
				seen.add(target)
				new_added.append(target)

		copied = dict(op)
		copied["added_tags"] = new_added
		copied["rendered_tags"] = new_added
		if new_added:
			updated_ops.append(copied)
		else:
			dropped_ops.append(copied)

	return updated_ops, replaced_count, dropped_ops


def interactive_edit_common_anomalous_tags(
	ops_with_new_tags: list[dict],
	anomalies: dict,
	file_present_tags: dict[str, set[str]],
) -> tuple[list[dict], dict[str, str]]:
	"""
	Interactive loop letting the user pick recurring anomalous proposed tags and type
	their replacement tag (using suggested similar clashing tags if desired).
	"""
	candidates = find_common_anomalous_tags(ops_with_new_tags, anomalies)
	if not candidates:
		print(
			f"No anomalous proposed tags appear across {COMMON_ANOMALY_TAG_MIN_FILES}+ files to edit."
		)
		return ops_with_new_tags, {}

	print("\n=== EDIT COMMON ANOMALOUS TAGS ===")
	for idx, item in enumerate(candidates, start=1):
		reason_text = ", ".join(item["reasons"])
		sugg_text = (
			f" | suggested clashing tag: '{item['suggestion']}'"
			if item.get("suggestion")
			else ""
		)
		print(
			f"  [{idx}] '{item['tag']}' ({item['file_count']} files; {reason_text}){sugg_text}"
		)
	print("  Enter number(s) separated by commas (or 'done' / blank to finish).")

	chosen_indices: list[int] = []
	while True:
		pick = strip_accidental_outer_quotes(input("Select tag number(s) to replace: ")).strip()
		pick_lower = pick.lower()
		if not pick or pick_lower in ("done", "q", "cancel"):
			return ops_with_new_tags, {}
		parsed_ok = True
		chosen_indices.clear()
		for part in pick.split(","):
			tok = part.strip()
			if not tok.isdigit():
				parsed_ok = False
				break
			num = int(tok)
			if num < 1 or num > len(candidates):
				parsed_ok = False
				break
			if num not in chosen_indices:
				chosen_indices.append(num)
		if parsed_ok and chosen_indices:
			break

		matches = find_matching_proposed_tags(pick, ops_with_new_tags)
		if not matches:
			print(
				f"Please enter valid numbers between 1 and {len(candidates)}, "
				f"a tag close to a proposed tag, or 'done'."
			)
			continue

		print("Matched proposed tag(s):")
		for idx, (tag, count, kind) in enumerate(matches, start=1):
			print(f"  [{idx}] '{tag}' ({count} file(s), {kind})")
		sel = input(
			"Pick match number(s) to replace (or Enter / 'back' to return): "
		).strip().lower()
		if not sel or sel in ("back", "cancel"):
			continue

		target_tags: list[str] = []
		for part in sel.split(","):
			tok = part.strip()
			if tok.isdigit():
				m_num = int(tok)
				if 1 <= m_num <= len(matches):
					t_val = matches[m_num - 1][0]
					if t_val not in target_tags:
						target_tags.append(t_val)
		if not target_tags:
			print("No valid match numbers selected.")
			continue

		direct_replacements: dict[str, str] = {}
		for old_tag in target_tags:
			entered = strip_accidental_outer_quotes(
				input(f"Replacement for '{old_tag}' [type tag or Enter/'skip' to keep]: ")
			)
			if not entered or entered.lower() == "skip":
				continue
			direct_replacements[old_tag] = entered

		if not direct_replacements:
			print("No tag replacements entered.")
			continue

		updated_ops, replaced_count, dropped_ops = apply_tag_replacements_to_ops(
			ops_with_new_tags,
			direct_replacements,
			file_present_tags,
		)
		print(
			f"Updated {replaced_count} proposed tag occurrence(s) across {len(updated_ops)} file(s) "
			f"({len(dropped_ops)} file(s) had no remaining new tags after deduplication)."
		)
		return updated_ops, direct_replacements

	replacements: dict[str, str] = {}
	for num in chosen_indices:
		item = candidates[num - 1]
		old_tag = item["tag"].strip()
		suggestion = item.get("suggestion")
		if suggestion:
			prompt_msg = (
				f"Replacement for '{old_tag}' "
				f"[Enter for '{suggestion}', or type tag / 'skip']: "
			)
		else:
			prompt_msg = f"Replacement for '{old_tag}' [type tag or Enter/'skip' to keep]: "

		entered = strip_accidental_outer_quotes(input(prompt_msg))
		if entered.lower() == "skip":
			continue
		if not entered:
			if suggestion:
				replacements[old_tag] = suggestion
			continue
		replacements[old_tag] = entered

	if not replacements:
		print("No tag replacements entered.")
		return ops_with_new_tags, {}

	updated_ops, replaced_count, dropped_ops = apply_tag_replacements_to_ops(
		ops_with_new_tags,
		replacements,
		file_present_tags,
	)
	print(
		f"Updated {replaced_count} proposed tag occurrence(s) across {len(updated_ops)} file(s) "
		f"({len(dropped_ops)} file(s) had no remaining new tags after deduplication)."
	)
	return updated_ops, replacements


def offer_client_pages(
	client: HydrusClient,
	*,
	can_manage_pages: bool,
	source_mode: str,
	predicates: list[str] | None,
	ops_with_new_tags: list[dict],
	anomaly_hashes: list[str],
	already_explicit_hashes: list[str] | None = None,
	tag_service_key: str,
	file_service_key: str | None = None,
	anomalies: dict | None = None,
) -> None:
	if not can_manage_pages:
		print(f"Missing permissions to open pages: \"Manage Pages\" ID {PERM_MANAGE_PAGES}, otherwise I would show you the files to be edited/anomalous files.")
		return

	if ops_with_new_tags:
		ans = input("Open a page in Hydrus for files getting new tags? [Y/N]: ").strip().lower()
		if ans in ("y", "yes"):
			target_hashes = [op["hash"] for op in ops_with_new_tags if op.get("hash")]
			if source_mode == "search_standard" and predicates:
				client.create_new_page(
					page_type=6,
					page_name="regex tagger: new tags",
					tags=predicates,
					file_service_key=file_service_key,
					tag_service_key=tag_service_key,
					focus_page=True,
				)
				print(f"Opened search page in Hydrus for {predicates}.")
			else:
				client.create_new_page(
					page_type=6,
					page_name="regex tagger: new tags",
					hashes=target_hashes,
					file_service_key=file_service_key,
					tag_service_key=tag_service_key,
					focus_page=True,
				)
				print(
					f"Opened search page in Hydrus with system:hash predicate "
					f"for {len(target_hashes)} matched file(s)."
				)

	explicit_only_hashes = list(dict.fromkeys(already_explicit_hashes or []))
	if explicit_only_hashes:
		ans = (
			input(
				f"Open a page in Hydrus for {len(explicit_only_hashes)} matched file(s) "
				f"that already have all proposed tags explicitly? [Y/N]: "
			)
			.strip()
			.lower()
		)
		if ans in ("y", "yes"):
			client.create_new_page(
				page_type=6,
				page_name="regex tagger: already explicit",
				hashes=explicit_only_hashes,
				file_service_key=file_service_key,
				tag_service_key=tag_service_key,
				focus_page=True,
			)
			print(
				f"Opened search page in Hydrus for {len(explicit_only_hashes)} "
				f"already-explicit file(s) via system:hash."
			)

	if anomaly_hashes:
		buckets = collect_anomaly_buckets(anomalies or {}, ops_with_new_tags)
		prompts: list[tuple[str, str, list[str]]] = []
		if buckets.get("all"):
			prompts.append(("all", "ALL anomalies", buckets["all"]))
		if buckets.get("unmatched"):
			prompts.append(("unmatched", "unmatched file anomalies", buckets["unmatched"]))
		if buckets.get("shape"):
			prompts.append(("shape", "tag structure / shape anomalies", buckets["shape"]))
		if buckets.get("low_count"):
			prompts.append(("low_count", "low DB occurrence anomalies", buckets["low_count"]))
		for bucket_key, h_list in buckets.items():
			if bucket_key.startswith("ns_clash:") and h_list:
				ns = bucket_key.split(":", 1)[1]
				prompts.append((bucket_key, f"'{ns}' namespace clash anomalies", h_list))

		for _, label, h_list in prompts:
			ans = (
				input(f"Open a page in Hydrus for {label} ({len(h_list)} file(s))? [Y/N]: ")
				.strip()
				.lower()
			)
			if ans in ("y", "yes"):
				client.create_new_page(
					page_type=6,
					page_name=f"regex tagger: {label}",
					hashes=h_list,
					file_service_key=file_service_key,
					tag_service_key=tag_service_key,
					focus_page=True,
				)
				print(
					f"Opened search page in Hydrus for {label} "
					f"({len(h_list)} file(s) via system:hash)."
				)


def filter_non_anomalous_ops(ops_with_new_tags: list[dict], anomalies: dict) -> list[dict]:
	"""
	Filters `ops_with_new_tags` down to only clean/non-anomalous operations:
	  - Excludes files flagged as output-shape outliers
	  - Excludes files flagged with namespace clashes
	  - Strips any proposed tag flagged as a low-DB-occurrence anomaly
	"""
	outlier_hashes = {
		item.get("hash") for item in anomalies.get("outlier_ops", []) if item.get("hash")
	}
	clash_hashes: set[str] = set()
	for entries in anomalies.get("namespace_clashes_by_namespace", {}).values():
		for entry in entries:
			if entry.get("hash"):
				clash_hashes.add(entry["hash"])

	low_tags = {
		entry.get("tag")
		for entry in anomalies.get("low_count_tags", [])
		if entry.get("tag")
	}

	clean_ops: list[dict] = []
	for op in ops_with_new_tags:
		file_hash = op.get("hash")
		if not file_hash or file_hash in outlier_hashes or file_hash in clash_hashes:
			continue
		filtered_added = [t for t in op.get("added_tags", []) if t not in low_tags]
		if not filtered_added:
			continue
		cleaned_op = dict(op)
		cleaned_op["added_tags"] = filtered_added
		cleaned_op["rendered_tags"] = filtered_added
		clean_ops.append(cleaned_op)

	return clean_ops


def prompt_explicit_apply(
	num_clean_files: int,
	num_all_files: int,
	*,
	dry_run_only: bool,
) -> str:
	"""
	Returns:
	  - "clean" if user types "yes, run"
	  - "all" if user types "Yes, run all weirdos" (case-insensitive)
	  - "none" otherwise
	"""
	if dry_run_only:
		print(
			f"Dry run complete: {num_all_files} file(s) have new tags to add "
			f"({num_clean_files} non-anomalous).\n"
			f"Dry-run only mode is active because this API key lacks permission {PERM_EDIT_TAGS} "
			f"(Edit File Tags). Changes will NOT be applied."
		)
		return "none"

	print(
		f"Dry run complete: {num_all_files} file(s) have new tags to add "
		f"({num_clean_files} non-anomalous).\n"
		f'To apply ONLY non-anomalous changes, type: yes, run\n'
		f'To apply ALL proposed changes (including anomalies), type: Yes, run all weirdos\n'
		f'To fix recurring anomalous tags and re-check anomalies, type: edit tags\n'
		f'(Anything else will NOT apply changes.)'
	)
	response = input("Confirm apply: ").strip()
	if response == "yes, run":
		return "clean"
	if response.lower() == "yes, run all weirdos":
		return "all"
	if response.lower() == "edit tags":
		return "edit_tags"
	return "none"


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
		print("Warning: This log file was from a DRY RUN (no tags were applied to Hydrus).")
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
	parser.add_argument(
		"--search-tag",
		dest="search_tag",
		help="Hydrus query to find files (standard tag, wildcard like title:*by*page*, or regex).",
	)
	parser.add_argument(
		"--tag-pattern",
		dest="tag_pattern",
		help="Regex pattern matched against tags on each file to capture template groups.",
	)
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
		help="Apply tags immediately without dry-run confirmation prompt.",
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

	api_url = (
		prompt_if_missing(args.api_url, f"Hydrus API URL [{DEFAULT_API_URL}]: ", required=False)
		or DEFAULT_API_URL
	)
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

	dry_run_only = False
	if not api_status["can_edit_tags"]:
		dry_run_only = True
		print(
			f"Warning: Access key '{api_status['key_name']}' lacks permission {PERM_EDIT_TAGS} "
			f"(Edit File Tags). Entering DRY-RUN ONLY mode; no tags will be written to Hydrus."
		)

	if args.rollback_log:
		if dry_run_only:
			raise RuntimeError(
				f"Cannot roll back changes: access key '{api_status['key_name']}' lacks "
				f"permission {PERM_EDIT_TAGS} (Edit File Tags)."
			)
		run_rollback(client, Path(args.rollback_log), script_dir)
		return

	tag_service_info = client.verify_tag_service(target_service)
	tag_service_key = tag_service_info["service_key"]
	file_service_key = client.get_default_local_file_service_key()

	# 1. Resolve Source FIRST (prompting interactively if neither --hashes nor --search-tag is given)
	source_mode, predicates, hashes, effective_search_query = resolve_source(
		script_dir,
		args.hashes_file,
		args.search_tag,
	)

	# 2. Resolve --tag-pattern SECOND (falling back to regex form of regex/wildcard Source if blank)
	pattern_str, compiled_pattern, pattern_source = resolve_tag_pattern_and_compile(
		args.tag_pattern,
		effective_search_query,
	)

	# 3. Resolve tag templates THIRD
	templates = prompt_templates_if_missing(args.tag_templates)

	if predicates is not None:
		if source_mode == "search_regex_preliminary":
			print(
				f"Running preliminary Hydrus wildcard search '{predicates[0]}' "
				f"and filtering matches with regex in Python..."
			)
		else:
			print(f"Running standard Hydrus search: {predicates[0]}")
		file_ids = client.search_file_ids(predicates)
		print(f"Found {len(file_ids)} preliminary file IDs.")
		metadata_list = client.fetch_metadata(file_ids=file_ids)
	else:
		print(f"Resolving metadata for {len(hashes or [])} hashes ({source_mode})...")
		metadata_list = client.fetch_metadata(hashes=hashes or [])

	record_unmatched_as_anomaly = source_mode != "search_regex_preliminary"
	unmatched_hashes: list[str] = []
	matched_ops: list[dict] = []
	sibling_substitutions: list[dict] = []
	file_present_tags: dict[str, set[str]] = {}

	for meta in metadata_list:
		file_hash = meta.get("hash")
		if not file_hash:
			continue
		explicit_set, all_reported_set = extract_explicit_and_all_tags(meta)
		matched_sources, rendered_tags = derive_tags_for_file(
			explicit_set,
			compiled_pattern,
			templates,
		)
		if not matched_sources:
			if record_unmatched_as_anomaly:
				unmatched_hashes.append(file_hash)
			continue

		file_present_tags[file_hash] = explicit_set | all_reported_set

		added_tags, implied_only_added, file_subs = resolve_proposed_tags_for_file(
			client,
			file_hash,
			rendered_tags,
			explicit_set,
			all_reported_set,
			can_edit_tags=api_status["can_edit_tags"],
		)
		sibling_substitutions.extend(file_subs)

		post_sibling_tags = list(dict.fromkeys(
			(client.resolve_sibling_chain(t) if api_status["can_edit_tags"] else t)
			for t in rendered_tags
		))
		matched_ops.append(
			{
				"hash": file_hash,
				"matched_tags": matched_sources,
				"raw_rendered_tags": rendered_tags,
				"rendered_tags": post_sibling_tags,
				"added_tags": added_tags,
				"implied_only_tags_added": implied_only_added,
				"already_explicit_count": len(post_sibling_tags) - len(added_tags),
			}
		)

	if sibling_substitutions:
		print(f"Resolved {len(sibling_substitutions)} tag(s) to their sibling replacements.")

	total_rendered_tags = sum(len(op["rendered_tags"]) for op in matched_ops)
	ops_with_new_tags = [op for op in matched_ops if op["added_tags"]]
	already_explicit_ops = [
		op for op in matched_ops if op.get("rendered_tags") and not op.get("added_tags")
	]
	already_explicit_hashes = [
		op["hash"] for op in already_explicit_ops if op.get("hash")
	]
	total_added_tags = sum(len(op["added_tags"]) for op in ops_with_new_tags)

	print(
		f"Matched {len(matched_ops)} file(s): {total_rendered_tags} tag(s) rendered from templates, "
		f"{total_added_tags} new tag(s) to add across {len(ops_with_new_tags)} file(s)."
	)
	if already_explicit_ops:
		print(
			f"Note: {len(already_explicit_ops)} matched file(s) already have all rendered tags "
			f"explicitly (good candidates for cleaning up source match tags)."
		)

	anomalies = detect_anomalies(
		client,
		unmatched_hashes,
		ops_with_new_tags,
		file_present_tags,
		low_count_threshold=LOW_DB_COUNT_THRESHOLD,
	)
	display_anomalies(anomalies)

	anomaly_hashes = collect_anomaly_hashes(anomalies, matched_ops)
	offer_client_pages(
		client,
		can_manage_pages=api_status["can_manage_pages"],
		source_mode=source_mode,
		predicates=predicates,
		ops_with_new_tags=ops_with_new_tags,
		anomaly_hashes=anomaly_hashes,
		already_explicit_hashes=already_explicit_hashes,
		tag_service_key=tag_service_key,
		file_service_key=file_service_key,
		anomalies=anomalies,
	)

	if not matched_ops:
		print("No files matched --tag-pattern.")
		return

	for op in ops_with_new_tags:
		matched_label = ", ".join(op.get("matched_tags") or []) or op["hash"]
		notes: list[str] = []
		if op.get("already_explicit_count", 0) > 0:
			notes.append(f"{op['already_explicit_count']} already explicit")
		if op.get("implied_only_tags_added"):
			notes.append(f"was only implied: {op['implied_only_tags_added']}")
		suffix = f" ({'; '.join(notes)})" if notes else ""
		print(f"[PROPOSED] [{matched_label}] -> + {op['added_tags']}{suffix}")

	actually_applied = False
	clean_ops = filter_non_anomalous_ops(ops_with_new_tags, anomalies)
	apply_mode = "none"
	ops_to_apply: list[dict] = []
	applied_replacements: dict[str, str] = {}

	if not ops_with_new_tags:
		print("All rendered tags already exist on matched files; nothing new to add.")
	elif dry_run_only:
		if args.apply:
			print(
				f"Ignoring --apply: key '{api_status['key_name']}' lacks permission "
				f"{PERM_EDIT_TAGS} (Edit File Tags), so only dry-run mode is allowed."
			)
		prompt_explicit_apply(len(clean_ops), len(ops_with_new_tags), dry_run_only=True)
	elif args.apply:
		apply_mode = "all"
		ops_to_apply = ops_with_new_tags
	else:
		while True:
			clean_ops = filter_non_anomalous_ops(ops_with_new_tags, anomalies)
			choice = prompt_explicit_apply(
				len(clean_ops),
				len(ops_with_new_tags),
				dry_run_only=False,
			)
			if choice == "edit_tags":
				ops_with_new_tags, new_reps = interactive_edit_common_anomalous_tags(
					ops_with_new_tags,
					anomalies,
					file_present_tags,
				)
				if new_reps:
					applied_replacements.update(new_reps)
					print("Re-checking anomalies with updated proposed tags...")
					anomalies = detect_anomalies(
						client,
						unmatched_hashes,
						ops_with_new_tags,
						file_present_tags,
						low_count_threshold=LOW_DB_COUNT_THRESHOLD,
					)
					display_anomalies(anomalies)
					anomaly_hashes = collect_anomaly_hashes(anomalies, ops_with_new_tags)
					offer_client_pages(
						client,
						can_manage_pages=api_status["can_manage_pages"],
						source_mode=source_mode,
						predicates=predicates,
						ops_with_new_tags=ops_with_new_tags,
						anomaly_hashes=anomaly_hashes,
						tag_service_key=tag_service_key,
						file_service_key=file_service_key,
						anomalies=anomalies,
					)
				continue

			apply_mode = choice
			if apply_mode == "clean":
				ops_to_apply = clean_ops
			elif apply_mode == "all":
				ops_to_apply = ops_with_new_tags
			break

	actually_applied = bool(ops_to_apply) and apply_mode in ("clean", "all")
	applied_tag_count = sum(len(op["added_tags"]) for op in ops_to_apply)

	if actually_applied:
		for op in ops_to_apply:
			client.apply_tag_action([op["hash"]], target_service, op["added_tags"], ACTION_ADD)
		print(
			f"Applied {applied_tag_count} new tag(s) across {len(ops_to_apply)} file(s) "
			f"on '{target_service}' (mode: {apply_mode})."
		)
	elif apply_mode == "clean" and ops_with_new_tags:
		print(
			"No non-anomalous files remained after filtering; nothing applied. "
			'Use "Yes, run all weirdos" to apply remaining flagged ops.'
		)
	elif ops_with_new_tags:
		print("Changes NOT applied. Exiting cleanly without modifying Hydrus.")

	log_record = {
		"action": "add_tags",
		"timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
		"dry_run": not actually_applied,
		"apply_mode": apply_mode,
		"tag_replacements": applied_replacements,
		"dry_run_only_missing_permission": dry_run_only,
		"api_url": api_url,
		"key_name": api_status["key_name"],
		"target_tag_service": target_service,
		"source_mode": source_mode,
		"search_tag": effective_search_query,
		"preliminary_search_predicates": predicates,
		"tag_pattern": pattern_str,
		"tag_pattern_source": pattern_source,
		"tag_templates": templates,
		"sibling_substitutions": sibling_substitutions,
		"total_files_matched": len(matched_ops),
		"total_files_with_new_tags": len(ops_with_new_tags),
		"total_already_explicit_files": len(already_explicit_ops),
		"already_explicit_hashes": already_explicit_hashes,
		"total_clean_files_with_new_tags": len(clean_ops),
		"total_rendered_tags": total_rendered_tags,
		"total_added_tags": applied_tag_count if actually_applied else total_added_tags,
		"anomalies": anomalies,
		"operations": ops_to_apply if actually_applied else ops_with_new_tags,
	}
	log_path = write_json_log(log_record, script_dir)
	print(f"Saved JSON log: {log_path}")


if __name__ == "__main__":
	try:
		main()
	except Exception as exc:
		print(f"Error: {exc}", file=sys.stderr)
		sys.exit(1)
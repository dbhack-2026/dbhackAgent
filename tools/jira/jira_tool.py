#!/usr/bin/env python3
"""
jira_tool.py

A bounded Jira CLI designed for use from IntelliJ / GitHub Copilot Agent mode.

Primary workflow:
  1. Find unresolved Jira issues assigned to the current user.
  2. Inspect their descriptions locally.
  3. Match issues whose description contains configured terms (default: build AND dlt).
  4. Preview the exact changes (dry-run by default).
  5. With --apply:
       - add a label without replacing existing labels
       - set a custom field (default: "Deployment Ready") to "Yes"
       - add a comment, avoiding duplicate comments

Supports Jira Cloud REST v3 and Jira Server/Data Center REST v2.
Authentication is kept outside prompts/code via environment variables.

Examples:
  python jira_tool.py doctor

  python jira_tool.py process

  python jira_tool.py process --terms build dlt --match all

  python jira_tool.py process --apply

  python jira_tool.py process \
      --jql 'assignee = currentUser() AND resolution = EMPTY AND project = SAGA' \
      --label false-positive \
      --deployment-field 'Deployment Ready' \
      --deployment-value Yes \
      --apply

Exit codes:
  0 success
  1 configuration / authentication / Jira API failure
  2 some issues failed during apply
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import requests
    from requests import Response, Session
    from requests.auth import HTTPBasicAuth
except ImportError:
    print("Missing dependency: requests. Install with: python -m pip install requests", file=sys.stderr)
    raise SystemExit(1)


DEFAULT_JQL = "assignee = currentUser() AND resolution = EMPTY ORDER BY updated DESC"
DEFAULT_TERMS = ["build", "dlt"]
DEFAULT_LABEL = "false-positive"
DEFAULT_DEPLOYMENT_FIELD = "Deployment Ready"
DEFAULT_DEPLOYMENT_VALUE = "Yes"
DEFAULT_COMMENT = "Since this is an architecture change, it is not to be fixed."


class JiraError(RuntimeError):
    pass


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def normalize_base_url(url: str) -> str:
    return url.strip().rstrip("/")


def flatten_text(value: Any) -> str:
    """Flatten Jira plain text or Atlassian Document Format (ADF) to text."""
    out: List[str] = []

    def walk(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, str):
            out.append(node)
            return
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if isinstance(node, dict):
            if node.get("type") == "text" and isinstance(node.get("text"), str):
                out.append(node["text"])
            # Some Jira payloads contain plain-ish nested values.
            if isinstance(node.get("value"), str) and node.get("type") not in {"text"}:
                out.append(node["value"])
            content = node.get("content")
            if isinstance(content, list):
                for item in content:
                    walk(item)

    walk(value)
    return "\n".join(x for x in out if x).strip()


def adf_document(text: str) -> Dict[str, Any]:
    """Create a minimal Atlassian Document Format document."""
    paragraphs = text.splitlines() or [text]
    content: List[Dict[str, Any]] = []
    for line in paragraphs:
        para: Dict[str, Any] = {"type": "paragraph", "content": []}
        if line:
            para["content"].append({"type": "text", "text": line})
        content.append(para)
    return {"type": "doc", "version": 1, "content": content}


def terms_match(text: str, terms: Sequence[str], mode: str) -> Tuple[bool, List[str]]:
    found: List[str] = []
    for term in terms:
        # Word-ish matching avoids "dlt" matching unrelated longer identifiers,
        # while still matching build.gradle / DLT-related punctuation.
        pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)
        if pattern.search(text or ""):
            found.append(term)

    if mode == "all":
        return len(found) == len(terms), found
    return bool(found), found


@dataclass
class JiraConfig:
    base_url: str
    api_version: str
    verify: Any
    auth_mode: str


class JiraClient:
    def __init__(self, cfg: JiraConfig):
        self.cfg = cfg
        self.session = Session()
        self.session.headers.update({
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "local-jira-copilot-tool/1.0",
        })
        self._configure_auth()
        self.api_version = self._resolve_api_version(cfg.api_version)

    def _configure_auth(self) -> None:
        mode = self.cfg.auth_mode.lower()

        bearer = os.getenv("JIRA_BEARER_TOKEN")
        username = os.getenv("JIRA_USERNAME")
        api_token = os.getenv("JIRA_API_TOKEN") or os.getenv("JIRA_PASSWORD")

        if mode == "auto":
            if bearer:
                mode = "bearer"
            elif username and api_token:
                mode = "basic"
            elif env_bool("JIRA_USE_KERBEROS"):
                mode = "kerberos"
            else:
                raise JiraError(
                    "No Jira authentication configured. Set JIRA_BEARER_TOKEN, "
                    "or JIRA_USERNAME + JIRA_API_TOKEN, or JIRA_USE_KERBEROS=true."
                )

        if mode == "bearer":
            if not bearer:
                raise JiraError("JIRA_BEARER_TOKEN is required for bearer authentication.")
            self.session.headers["Authorization"] = f"Bearer {bearer}"
            return

        if mode == "basic":
            if not username or not api_token:
                raise JiraError("JIRA_USERNAME and JIRA_API_TOKEN are required for basic authentication.")
            self.session.auth = HTTPBasicAuth(username, api_token)
            return

        if mode == "kerberos":
            # Prefer requests-gssapi, then requests-kerberos.
            try:
                from requests_gssapi import HTTPSPNEGOAuth  # type: ignore
                self.session.auth = HTTPSPNEGOAuth()
                return
            except ImportError:
                pass
            try:
                from requests_kerberos import HTTPKerberosAuth, OPTIONAL  # type: ignore
                self.session.auth = HTTPKerberosAuth(mutual_authentication=OPTIONAL)
                return
            except ImportError as exc:
                raise JiraError(
                    "Kerberos auth requested but no provider is installed. "
                    "Install one approved by your enterprise, e.g. requests-gssapi."
                ) from exc

        raise JiraError(f"Unsupported JIRA_AUTH_MODE: {mode}")

    def _url(self, path: str, version: Optional[str] = None) -> str:
        v = version or self.api_version
        return f"{self.cfg.base_url}/rest/api/{v}/{path.lstrip('/')}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        version: Optional[str] = None,
        expected: Sequence[int] = (200,),
        **kwargs: Any,
    ) -> Response:
        url = self._url(path, version=version)
        try:
            response = self.session.request(
                method,
                url,
                verify=self.cfg.verify,
                timeout=(10, 60),
                **kwargs,
            )
        except requests.RequestException as exc:
            raise JiraError(f"{method} {url} failed: {exc}") from exc

        if response.status_code not in expected:
            body = response.text[:2000]
            raise JiraError(
                f"{method} {url} returned HTTP {response.status_code}. "
                f"Response: {body}"
            )
        return response

    def _resolve_api_version(self, requested: str) -> str:
        if requested in {"2", "3"}:
            return requested

        # Cloud prefers v3; Data Center typically exposes v2.
        for version in ("3", "2"):
            url = f"{self.cfg.base_url}/rest/api/{version}/myself"
            try:
                response = self.session.get(
                    url,
                    verify=self.cfg.verify,
                    timeout=(10, 30),
                    headers={"Accept": "application/json"},
                )
            except requests.RequestException:
                continue
            if response.status_code == 200:
                return version

        raise JiraError(
            "Could not auto-detect Jira REST API version. "
            "Set JIRA_API_VERSION=2 for Server/Data Center or 3 for Jira Cloud."
        )

    def myself(self) -> Dict[str, Any]:
        return self._request("GET", "myself").json()

    def fields(self) -> List[Dict[str, Any]]:
        payload = self._request("GET", "field").json()
        if not isinstance(payload, list):
            raise JiraError("Unexpected response from Jira field API.")
        return payload

    def find_field_by_name(self, name: str) -> Dict[str, Any]:
        matches = [f for f in self.fields() if str(f.get("name", "")).strip().lower() == name.strip().lower()]
        if not matches:
            raise JiraError(f'Custom field named "{name}" was not found.')
        if len(matches) > 1:
            ids = ", ".join(str(x.get("id")) for x in matches)
            raise JiraError(
                f'Multiple fields named "{name}" were found ({ids}). '
                "Use --deployment-field-id to choose the exact field."
            )
        return matches[0]

    def search_issues(
        self,
        jql: str,
        fields: Sequence[str],
        page_size: int = 100,
        max_issues: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Uses the classic POST /search shape because it is supported by Jira Cloud
        and Jira Data Center. Pagination is bounded by max_issues when supplied.
        """
        start_at = 0
        collected: List[Dict[str, Any]] = []

        while True:
            body = {
                "jql": jql,
                "startAt": start_at,
                "maxResults": page_size,
                "fields": list(fields),
            }
            response = self._request("POST", "search", json=body).json()
            issues = response.get("issues") or []
            if not isinstance(issues, list):
                raise JiraError("Unexpected Jira search response: missing issues list.")

            collected.extend(issues)
            if max_issues is not None and len(collected) >= max_issues:
                return collected[:max_issues]

            total = response.get("total")
            start_at += len(issues)

            if not issues:
                break
            if isinstance(total, int) and start_at >= total:
                break
            if len(issues) < page_size and total is None:
                break

        return collected

    def get_issue(self, key: str, fields: Sequence[str]) -> Dict[str, Any]:
        params = {"fields": ",".join(fields)}
        return self._request("GET", f"issue/{key}", params=params).json()

    def editmeta(self, key: str) -> Dict[str, Any]:
        return self._request("GET", f"issue/{key}/editmeta").json()

    def field_payload_for_value(
        self,
        issue_key: str,
        field_id: str,
        desired_value: str,
    ) -> Any:
        """
        Resolve the correct issue-edit representation using edit metadata:
        - Yes/No select -> {"id": "..."} when allowed values expose an ID
        - boolean -> True / False
        - number -> numeric
        - string/text -> desired string
        - fallback select -> {"value": desired_value}
        """
        meta = self.editmeta(issue_key)
        field_meta = (meta.get("fields") or {}).get(field_id)

        if not field_meta:
            raise JiraError(
                f"{field_id} is not editable for {issue_key}. "
                "The field may not be on the edit screen or you may lack permission."
            )

        allowed = field_meta.get("allowedValues") or []
        for option in allowed:
            label = str(
                option.get("value")
                or option.get("name")
                or option.get("displayName")
                or ""
            )
            if label.strip().lower() == desired_value.strip().lower():
                if option.get("id") is not None:
                    return {"id": str(option["id"])}
                if option.get("value") is not None:
                    return {"value": option["value"]}
                return option

        schema = field_meta.get("schema") or {}
        schema_type = str(schema.get("type", "")).lower()

        if schema_type == "boolean":
            value = desired_value.strip().lower()
            if value in {"yes", "true", "1"}:
                return True
            if value in {"no", "false", "0"}:
                return False
            raise JiraError(f'Cannot convert "{desired_value}" to boolean for {field_id}.')

        if schema_type == "number":
            try:
                return int(desired_value)
            except ValueError:
                try:
                    return float(desired_value)
                except ValueError as exc:
                    raise JiraError(f'Cannot convert "{desired_value}" to number for {field_id}.') from exc

        if schema_type in {"string", ""}:
            return desired_value

        # Common Jira single-select fallback.
        if schema_type == "option":
            return {"value": desired_value}

        # Safer than guessing array/user/version/etc.
        raise JiraError(
            f"Don't know how to set {field_id} (schema type={schema_type!r}) "
            f'to "{desired_value}". Inspect with: jira_tool.py inspect-field {issue_key} {field_id}'
        )

    def update_issue(
        self,
        key: str,
        *,
        add_label: Optional[str] = None,
        field_updates: Optional[Dict[str, Any]] = None,
    ) -> None:
        payload: Dict[str, Any] = {}

        if field_updates:
            payload["fields"] = field_updates

        if add_label:
            payload.setdefault("update", {})["labels"] = [{"add": add_label}]

        self._request("PUT", f"issue/{key}", json=payload, expected=(200, 204))

    def comments(self, key: str, max_results: int = 100) -> List[Dict[str, Any]]:
        response = self._request(
            "GET",
            f"issue/{key}/comment",
            params={"maxResults": max_results},
        ).json()
        comments = response.get("comments") or []
        return comments if isinstance(comments, list) else []

    def comment_exists(self, key: str, text: str) -> bool:
        wanted = " ".join(text.split()).strip().lower()
        for comment in self.comments(key):
            existing = " ".join(flatten_text(comment.get("body")).split()).strip().lower()
            if existing == wanted:
                return True
        return False

    def add_comment(self, key: str, text: str) -> None:
        body: Any = adf_document(text) if self.api_version == "3" else text
        self._request(
            "POST",
            f"issue/{key}/comment",
            json={"body": body},
            expected=(200, 201),
        )


def load_config(args: argparse.Namespace) -> JiraConfig:
    base_url = args.base_url or os.getenv("JIRA_BASE_URL")
    if not base_url:
        raise JiraError("JIRA_BASE_URL is required, e.g. https://jira.company.example")

    api_version = args.api_version or os.getenv("JIRA_API_VERSION", "auto")
    if api_version not in {"auto", "2", "3"}:
        raise JiraError("JIRA_API_VERSION must be auto, 2, or 3.")

    auth_mode = args.auth_mode or os.getenv("JIRA_AUTH_MODE", "auto")

    ca_bundle = os.getenv("JIRA_CA_BUNDLE")
    verify: Any = ca_bundle if ca_bundle else True

    return JiraConfig(
        base_url=normalize_base_url(base_url),
        api_version=api_version,
        verify=verify,
        auth_mode=auth_mode,
    )


def issue_summary(issue: Dict[str, Any]) -> str:
    fields = issue.get("fields") or {}
    return str(fields.get("summary") or "")


def issue_description(issue: Dict[str, Any]) -> str:
    fields = issue.get("fields") or {}
    return flatten_text(fields.get("description"))


def current_field_value(issue: Dict[str, Any], field_id: str) -> Any:
    fields = issue.get("fields") or {}
    return fields.get(field_id)


def value_looks_yes(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in {"yes", "true"}
    if isinstance(value, dict):
        candidate = value.get("value") or value.get("name") or value.get("displayName")
        return isinstance(candidate, str) and candidate.strip().lower() in {"yes", "true"}
    return False


def cmd_doctor(client: JiraClient, args: argparse.Namespace) -> int:
    me = client.myself()
    print(json.dumps({
        "ok": True,
        "base_url": client.cfg.base_url,
        "api_version": client.api_version,
        "user": {
            "displayName": me.get("displayName"),
            "accountId": me.get("accountId"),
            "name": me.get("name"),
            "emailAddress": me.get("emailAddress"),
        },
    }, indent=2))
    return 0


def cmd_fields(client: JiraClient, args: argparse.Namespace) -> int:
    needle = (args.name or "").strip().lower()
    results = []
    for field in client.fields():
        name = str(field.get("name") or "")
        if not needle or needle in name.lower():
            results.append({
                "id": field.get("id"),
                "name": name,
                "custom": field.get("custom"),
                "schema": field.get("schema"),
            })
    print(json.dumps(results, indent=2))
    return 0


def cmd_inspect_field(client: JiraClient, args: argparse.Namespace) -> int:
    field_id = args.field_id
    if not field_id:
        field = client.find_field_by_name(args.field_name)
        field_id = str(field["id"])
    meta = client.editmeta(args.issue)
    payload = (meta.get("fields") or {}).get(field_id)
    print(json.dumps({"issue": args.issue, "field_id": field_id, "metadata": payload}, indent=2))
    return 0


def resolve_deployment_field(
    client: JiraClient,
    args: argparse.Namespace,
) -> Dict[str, Any]:
    if args.deployment_field_id:
        for f in client.fields():
            if str(f.get("id")) == args.deployment_field_id:
                return f
        raise JiraError(f"Field ID {args.deployment_field_id} was not found.")
    return client.find_field_by_name(args.deployment_field)


def analyze_candidates(
    client: JiraClient,
    args: argparse.Namespace,
    deployment_field: Dict[str, Any],
) -> List[Dict[str, Any]]:
    deployment_field_id = str(deployment_field["id"])
    requested_fields = [
        "summary",
        "description",
        "labels",
        "status",
        deployment_field_id,
    ]

    issues = client.search_issues(
        args.jql,
        fields=requested_fields,
        max_issues=args.max_issues,
    )

    candidates: List[Dict[str, Any]] = []
    for issue in issues:
        desc = issue_description(issue)
        matched, found = terms_match(desc, args.terms, args.match)
        if not matched:
            continue

        fields = issue.get("fields") or {}
        labels = fields.get("labels") or []
        field_value = current_field_value(issue, deployment_field_id)

        candidates.append({
            "key": issue.get("key"),
            "summary": issue_summary(issue),
            "matched_terms": found,
            "status": (fields.get("status") or {}).get("name"),
            "label_present": args.label in labels,
            "deployment_ready_current": field_value,
            "deployment_ready_already_yes": value_looks_yes(field_value),
            "description_excerpt": desc[:500],
        })

    return candidates


def cmd_process(client: JiraClient, args: argparse.Namespace) -> int:
    deployment_field = resolve_deployment_field(client, args)
    deployment_field_id = str(deployment_field["id"])

    candidates = analyze_candidates(client, args, deployment_field)

    print(json.dumps({
        "mode": "APPLY" if args.apply else "DRY_RUN",
        "jql": args.jql,
        "terms": args.terms,
        "match": args.match,
        "matched_issue_count": len(candidates),
        "deployment_field": {
            "id": deployment_field_id,
            "name": deployment_field.get("name"),
        },
        "planned_changes": {
            "add_label": args.label,
            "set_deployment_ready": args.deployment_value,
            "comment": args.comment,
        },
        "issues": candidates,
    }, indent=2, default=str))

    if not args.apply:
        print(
            "\nDRY RUN ONLY. No Jira issue was changed.\n"
            "Review the list above, then rerun with --apply to perform the mutations.",
            file=sys.stderr,
        )
        return 0

    failures = 0
    for item in candidates:
        key = str(item["key"])
        try:
            add_label = None if item["label_present"] else args.label
            fields_to_set: Dict[str, Any] = {}

            if not item["deployment_ready_already_yes"]:
                desired_payload = client.field_payload_for_value(
                    key,
                    deployment_field_id,
                    args.deployment_value,
                )
                fields_to_set[deployment_field_id] = desired_payload

            if add_label or fields_to_set:
                client.update_issue(
                    key,
                    add_label=add_label,
                    field_updates=fields_to_set or None,
                )

            comment_added = False
            if args.comment and not client.comment_exists(key, args.comment):
                client.add_comment(key, args.comment)
                comment_added = True

            print(json.dumps({
                "issue": key,
                "status": "updated",
                "label_added": bool(add_label),
                "deployment_ready_changed": bool(fields_to_set),
                "comment_added": comment_added,
            }))
        except JiraError as exc:
            failures += 1
            print(json.dumps({
                "issue": key,
                "status": "failed",
                "error": str(exc),
            }), file=sys.stderr)

    return 2 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bounded Jira automation CLI for IntelliJ / GitHub Copilot."
    )
    parser.add_argument("--base-url", help="Jira base URL. Prefer JIRA_BASE_URL env var.")
    parser.add_argument(
        "--api-version",
        choices=["auto", "2", "3"],
        default=None,
        help="Jira REST API version. Default: JIRA_API_VERSION or auto.",
    )
    parser.add_argument(
        "--auth-mode",
        choices=["auto", "bearer", "basic", "kerberos"],
        default=None,
        help="Authentication mode. Default: JIRA_AUTH_MODE or auto.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Verify authentication and print the current Jira identity.")

    fields = sub.add_parser("fields", help="List Jira fields, optionally filtered by name.")
    fields.add_argument("--name", help="Case-insensitive substring filter.")

    inspect = sub.add_parser("inspect-field", help="Show edit metadata for a field on one issue.")
    inspect.add_argument("issue", help="Issue key, e.g. SAGA-467.")
    group = inspect.add_mutually_exclusive_group(required=True)
    group.add_argument("--field-id", help="Field ID, e.g. customfield_12345.")
    group.add_argument("--field-name", help='Field display name, e.g. "Deployment Ready".')

    process = sub.add_parser(
        "process",
        help="Find matching assigned/open issues; dry-run by default; mutate only with --apply.",
    )
    process.add_argument("--jql", default=DEFAULT_JQL)
    process.add_argument("--terms", nargs="+", default=DEFAULT_TERMS)
    process.add_argument("--match", choices=["all", "any"], default="all")
    process.add_argument("--label", default=DEFAULT_LABEL)
    process.add_argument("--deployment-field", default=DEFAULT_DEPLOYMENT_FIELD)
    process.add_argument("--deployment-field-id")
    process.add_argument("--deployment-value", default=DEFAULT_DEPLOYMENT_VALUE)
    process.add_argument("--comment", default=DEFAULT_COMMENT)
    process.add_argument("--max-issues", type=int, default=None)
    process.add_argument(
        "--apply",
        action="store_true",
        help="Actually update Jira. Without this flag the command is read-only.",
    )

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        cfg = load_config(args)
        client = JiraClient(cfg)

        if args.command == "doctor":
            return cmd_doctor(client, args)
        if args.command == "fields":
            return cmd_fields(client, args)
        if args.command == "inspect-field":
            return cmd_inspect_field(client, args)
        if args.command == "process":
            return cmd_process(client, args)

        parser.error(f"Unknown command: {args.command}")
        return 1
    except JiraError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
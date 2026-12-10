#!/usr/bin/env python3
"""
jira_tools.py

Generic Jira CLI primitives intended for GitHub Copilot Agent mode in IntelliJ.

Design:
- Small generic operations instead of workflow-specific automation.
- JSON output so Copilot can reason over results.
- Read operations execute immediately.
- Mutating operations are DRY-RUN by default and require --apply.
- Credentials are read from environment variables, never prompts/source.

Supported operations:
  doctor
  fields
  search
  get-issue
  get-description
  get-field
  set-field
  add-label
  remove-label
  add-comment
  transitions
  transition

Examples:
  python jira_tools.py search --jql 'assignee=currentUser() AND resolution=EMPTY'

  python jira_tools.py get-description SAGA-123

  python jira_tools.py get-field SAGA-123 --field-name "Deployment Ready"

  python jira_tools.py set-field SAGA-123 --field-name "Deployment Ready" --value Yes
  python jira_tools.py set-field SAGA-123 --field-name "Deployment Ready" --value Yes --apply

  python jira_tools.py add-label SAGA-123 --label false-positive --apply

  python jira_tools.py add-comment SAGA-123 --text "Architecture change; not to be fixed." --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

try:
    import requests
    from requests import Response, Session
    from requests.auth import HTTPBasicAuth
except ImportError:
    print("Missing dependency: requests. Install with: python -m pip install requests", file=sys.stderr)
    raise SystemExit(1)


class JiraError(RuntimeError):
    pass


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def normalize_base_url(url: str) -> str:
    return url.strip().rstrip("/")


def emit(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def flatten_text(value: Any) -> str:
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
            content = node.get("content")
            if isinstance(content, list):
                for item in content:
                    walk(item)

    walk(value)
    return "\n".join(x for x in out if x).strip()


def adf_document(text: str) -> Dict[str, Any]:
    content: List[Dict[str, Any]] = []
    for line in (text.splitlines() or [text]):
        para: Dict[str, Any] = {"type": "paragraph", "content": []}
        if line:
            para["content"].append({"type": "text", "text": line})
        content.append(para)
    return {"type": "doc", "version": 1, "content": content}


def normalize_for_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: normalize_for_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize_for_json(v) for v in value]
    return value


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
            "User-Agent": "copilot-jira-tools/2.0",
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
                raise JiraError("JIRA_BEARER_TOKEN is required.")
            self.session.headers["Authorization"] = f"Bearer {bearer}"
            return

        if mode == "basic":
            if not username or not api_token:
                raise JiraError("JIRA_USERNAME and JIRA_API_TOKEN are required.")
            self.session.auth = HTTPBasicAuth(username, api_token)
            return

        if mode == "kerberos":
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
                    "Kerberos authentication requested but no compatible provider is installed."
                ) from exc

        raise JiraError(f"Unsupported auth mode: {mode}")

    def _resolve_api_version(self, requested: str) -> str:
        if requested in {"2", "3"}:
            return requested

        for version in ("3", "2"):
            url = f"{self.cfg.base_url}/rest/api/{version}/myself"
            try:
                r = self.session.get(url, verify=self.cfg.verify, timeout=(10, 30))
            except requests.RequestException:
                continue
            if r.status_code == 200:
                return version

        raise JiraError(
            "Unable to auto-detect Jira REST version. Set JIRA_API_VERSION=2 or 3."
        )

    def _url(self, path: str) -> str:
        return f"{self.cfg.base_url}/rest/api/{self.api_version}/{path.lstrip('/')}"

    def request(
        self,
        method: str,
        path: str,
        *,
        expected: Sequence[int] = (200,),
        **kwargs: Any,
    ) -> Response:
        url = self._url(path)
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
            raise JiraError(
                f"{method} {url} returned HTTP {response.status_code}: "
                f"{response.text[:2000]}"
            )
        return response

    def myself(self) -> Dict[str, Any]:
        return self.request("GET", "myself").json()

    def fields(self) -> List[Dict[str, Any]]:
        payload = self.request("GET", "field").json()
        if not isinstance(payload, list):
            raise JiraError("Unexpected /field response.")
        return payload

    def field_by_name_or_id(
        self,
        field_name: Optional[str],
        field_id: Optional[str],
    ) -> Dict[str, Any]:
        all_fields = self.fields()

        if field_id:
            matches = [f for f in all_fields if str(f.get("id")) == field_id]
            if not matches:
                raise JiraError(f"Field ID {field_id} not found.")
            return matches[0]

        if not field_name:
            raise JiraError("Specify --field-name or --field-id.")

        matches = [
            f for f in all_fields
            if str(f.get("name", "")).strip().lower() == field_name.strip().lower()
        ]
        if not matches:
            raise JiraError(f'Field named "{field_name}" not found.')
        if len(matches) > 1:
            raise JiraError(
                f'Multiple fields named "{field_name}" found: '
                + ", ".join(str(x.get("id")) for x in matches)
                + ". Use --field-id."
            )
        return matches[0]

    def search(
        self,
        jql: str,
        fields: Sequence[str],
        max_issues: Optional[int] = None,
        page_size: int = 100,
    ) -> List[Dict[str, Any]]:
        start_at = 0
        results: List[Dict[str, Any]] = []

        while True:
            body = {
                "jql": jql,
                "startAt": start_at,
                "maxResults": page_size,
                "fields": list(fields),
            }
            data = self.request("POST", "search", json=body).json()
            issues = data.get("issues") or []

            if not isinstance(issues, list):
                raise JiraError("Unexpected Jira search response.")

            results.extend(issues)

            if max_issues is not None and len(results) >= max_issues:
                return results[:max_issues]

            if not issues:
                break

            start_at += len(issues)
            total = data.get("total")
            if isinstance(total, int) and start_at >= total:
                break
            if total is None and len(issues) < page_size:
                break

        return results

    def get_issue(self, key: str, fields: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        params = {}
        if fields:
            params["fields"] = ",".join(fields)
        return self.request("GET", f"issue/{key}", params=params).json()

    def editmeta(self, key: str) -> Dict[str, Any]:
        return self.request("GET", f"issue/{key}/editmeta").json()

    def transitions(self, key: str) -> List[Dict[str, Any]]:
        data = self.request("GET", f"issue/{key}/transitions").json()
        return data.get("transitions") or []

    def comments(self, key: str) -> List[Dict[str, Any]]:
        data = self.request(
            "GET",
            f"issue/{key}/comment",
            params={"maxResults": 100},
        ).json()
        return data.get("comments") or []

    def resolve_field_value(
        self,
        issue_key: str,
        field_id: str,
        raw_value: str,
    ) -> Any:
        """
        Convert a human value to the Jira REST representation using editmeta.
        Supports common Jira field types and avoids blindly guessing custom types.
        """
        meta = self.editmeta(issue_key)
        field_meta = (meta.get("fields") or {}).get(field_id)

        if not field_meta:
            raise JiraError(
                f"{field_id} is not editable for {issue_key}. "
                "It may not be on the edit screen or you may lack permission."
            )

        allowed = field_meta.get("allowedValues") or []

        # Try an allowed-value match first. This covers select lists, users,
        # versions, priorities, components and other option-backed fields.
        for option in allowed:
            candidates = [
                option.get("value"),
                option.get("name"),
                option.get("displayName"),
                option.get("key"),
                option.get("id"),
            ]
            if any(
                isinstance(x, (str, int)) and str(x).strip().lower() == raw_value.strip().lower()
                for x in candidates
            ):
                if option.get("id") is not None:
                    return {"id": str(option["id"])}
                if option.get("value") is not None:
                    return {"value": option["value"]}
                if option.get("name") is not None:
                    return {"name": option["name"]}
                return option

        schema = field_meta.get("schema") or {}
        schema_type = str(schema.get("type", "")).lower()
        items_type = str(schema.get("items", "")).lower()

        value_lower = raw_value.strip().lower()

        if schema_type == "boolean":
            if value_lower in {"yes", "true", "1", "y"}:
                return True
            if value_lower in {"no", "false", "0", "n"}:
                return False
            raise JiraError(f'Cannot parse "{raw_value}" as boolean.')

        if schema_type == "number":
            try:
                return int(raw_value)
            except ValueError:
                try:
                    return float(raw_value)
                except ValueError as exc:
                    raise JiraError(f'Cannot parse "{raw_value}" as number.') from exc

        if schema_type == "string":
            return raw_value

        if schema_type == "option":
            return {"value": raw_value}

        if schema_type == "array":
            # Accept JSON arrays when caller wants explicit complex values.
            try:
                parsed = json.loads(raw_value)
            except json.JSONDecodeError:
                parsed = None

            if isinstance(parsed, list):
                return parsed

            if items_type in {"string", ""}:
                return [raw_value]

            # Common option-array fallback.
            return [{"value": raw_value}]

        # Explicit JSON escape hatch for complex Jira fields.
        try:
            parsed = json.loads(raw_value)
            return parsed
        except json.JSONDecodeError:
            pass

        raise JiraError(
            f"Unsupported field schema for {field_id}: {json.dumps(schema)}. "
            "Use a JSON value with --value if appropriate, or inspect the field metadata."
        )

    def set_field(self, key: str, field_id: str, value: Any) -> None:
        self.request(
            "PUT",
            f"issue/{key}",
            json={"fields": {field_id: value}},
            expected=(200, 204),
        )

    def add_label(self, key: str, label: str) -> None:
        self.request(
            "PUT",
            f"issue/{key}",
            json={"update": {"labels": [{"add": label}]}},
            expected=(200, 204),
        )

    def remove_label(self, key: str, label: str) -> None:
        self.request(
            "PUT",
            f"issue/{key}",
            json={"update": {"labels": [{"remove": label}]}},
            expected=(200, 204),
        )

    def add_comment(self, key: str, text: str) -> None:
        body: Any = adf_document(text) if self.api_version == "3" else text
        self.request(
            "POST",
            f"issue/{key}/comment",
            json={"body": body},
            expected=(200, 201),
        )

    def transition(self, key: str, transition_id: str) -> None:
        self.request(
            "POST",
            f"issue/{key}/transitions",
            json={"transition": {"id": transition_id}},
            expected=(200, 204),
        )


def load_config(args: argparse.Namespace) -> JiraConfig:
    base_url = args.base_url or os.getenv("JIRA_BASE_URL")
    if not base_url:
        raise JiraError("JIRA_BASE_URL is required.")

    api_version = args.api_version or os.getenv("JIRA_API_VERSION", "auto")
    auth_mode = args.auth_mode or os.getenv("JIRA_AUTH_MODE", "auto")
    ca_bundle = os.getenv("JIRA_CA_BUNDLE")

    return JiraConfig(
        base_url=normalize_base_url(base_url),
        api_version=api_version,
        verify=ca_bundle if ca_bundle else True,
        auth_mode=auth_mode,
    )


def dry_run(action: str, payload: Dict[str, Any], apply: bool) -> bool:
    emit({
        "mode": "APPLY" if apply else "DRY_RUN",
        "action": action,
        **payload,
    })
    return not apply


def cmd_doctor(client: JiraClient, args: argparse.Namespace) -> int:
    me = client.myself()
    emit({
        "ok": True,
        "base_url": client.cfg.base_url,
        "api_version": client.api_version,
        "user": {
            "displayName": me.get("displayName"),
            "accountId": me.get("accountId"),
            "name": me.get("name"),
            "emailAddress": me.get("emailAddress"),
        },
    })
    return 0


def cmd_fields(client: JiraClient, args: argparse.Namespace) -> int:
    needle = (args.name or "").strip().lower()
    out = []
    for f in client.fields():
        name = str(f.get("name") or "")
        if not needle or needle in name.lower():
            out.append({
                "id": f.get("id"),
                "name": name,
                "custom": f.get("custom"),
                "schema": f.get("schema"),
            })
    emit(out)
    return 0


def cmd_search(client: JiraClient, args: argparse.Namespace) -> int:
    fields = args.fields or ["summary", "status", "assignee", "labels", "description"]
    issues = client.search(args.jql, fields=fields, max_issues=args.max_issues)

    out = []
    for issue in issues:
        f = issue.get("fields") or {}
        item: Dict[str, Any] = {
            "key": issue.get("key"),
            "summary": f.get("summary"),
            "status": (f.get("status") or {}).get("name") if isinstance(f.get("status"), dict) else f.get("status"),
            "labels": f.get("labels"),
        }
        if "description" in fields:
            item["description"] = flatten_text(f.get("description"))
        for requested in fields:
            if requested not in {"summary", "status", "labels", "description"}:
                item[requested] = normalize_for_json(f.get(requested))
        out.append(item)

    emit({
        "jql": args.jql,
        "count": len(out),
        "issues": out,
    })
    return 0


def cmd_get_issue(client: JiraClient, args: argparse.Namespace) -> int:
    issue = client.get_issue(args.issue, args.fields)
    if args.plain:
        f = issue.get("fields") or {}
        emit({
            "key": issue.get("key"),
            "summary": f.get("summary"),
            "description": flatten_text(f.get("description")),
            "status": (f.get("status") or {}).get("name") if isinstance(f.get("status"), dict) else f.get("status"),
            "labels": f.get("labels"),
        })
    else:
        emit(issue)
    return 0


def cmd_get_description(client: JiraClient, args: argparse.Namespace) -> int:
    issue = client.get_issue(args.issue, ["summary", "description"])
    fields = issue.get("fields") or {}
    emit({
        "key": args.issue,
        "summary": fields.get("summary"),
        "description": flatten_text(fields.get("description")),
    })
    return 0


def resolve_field(client: JiraClient, args: argparse.Namespace) -> Dict[str, Any]:
    return client.field_by_name_or_id(
        getattr(args, "field_name", None),
        getattr(args, "field_id", None),
    )


def cmd_get_field(client: JiraClient, args: argparse.Namespace) -> int:
    field = resolve_field(client, args)
    field_id = str(field["id"])
    issue = client.get_issue(args.issue, [field_id])

    emit({
        "issue": args.issue,
        "field": {
            "id": field_id,
            "name": field.get("name"),
            "schema": field.get("schema"),
        },
        "value": (issue.get("fields") or {}).get(field_id),
    })
    return 0


def cmd_set_field(client: JiraClient, args: argparse.Namespace) -> int:
    field = resolve_field(client, args)
    field_id = str(field["id"])
    new_value = client.resolve_field_value(args.issue, field_id, args.value)

    before_issue = client.get_issue(args.issue, [field_id])
    current = (before_issue.get("fields") or {}).get(field_id)

    payload = {
        "issue": args.issue,
        "field": {
            "id": field_id,
            "name": field.get("name"),
        },
        "before": current,
        "after": new_value,
    }

    if dry_run("set-field", payload, args.apply):
        return 0

    client.set_field(args.issue, field_id, new_value)
    emit({"status": "updated", **payload})
    return 0


def cmd_add_label(client: JiraClient, args: argparse.Namespace) -> int:
    issue = client.get_issue(args.issue, ["labels"])
    labels = (issue.get("fields") or {}).get("labels") or []

    if args.label in labels:
        emit({"status": "unchanged", "issue": args.issue, "label": args.label, "reason": "already present"})
        return 0

    payload = {"issue": args.issue, "label": args.label}
    if dry_run("add-label", payload, args.apply):
        return 0

    client.add_label(args.issue, args.label)
    emit({"status": "updated", **payload})
    return 0


def cmd_remove_label(client: JiraClient, args: argparse.Namespace) -> int:
    issue = client.get_issue(args.issue, ["labels"])
    labels = (issue.get("fields") or {}).get("labels") or []

    if args.label not in labels:
        emit({"status": "unchanged", "issue": args.issue, "label": args.label, "reason": "not present"})
        return 0

    payload = {"issue": args.issue, "label": args.label}
    if dry_run("remove-label", payload, args.apply):
        return 0

    client.remove_label(args.issue, args.label)
    emit({"status": "updated", **payload})
    return 0


def cmd_add_comment(client: JiraClient, args: argparse.Namespace) -> int:
    payload = {"issue": args.issue, "text": args.text}
    if dry_run("add-comment", payload, args.apply):
        return 0

    client.add_comment(args.issue, args.text)
    emit({"status": "updated", **payload})
    return 0


def cmd_transitions(client: JiraClient, args: argparse.Namespace) -> int:
    transitions = client.transitions(args.issue)
    emit({
        "issue": args.issue,
        "transitions": [
            {
                "id": t.get("id"),
                "name": t.get("name"),
                "to": (t.get("to") or {}).get("name") if isinstance(t.get("to"), dict) else t.get("to"),
            }
            for t in transitions
        ],
    })
    return 0


def cmd_transition(client: JiraClient, args: argparse.Namespace) -> int:
    transitions = client.transitions(args.issue)

    selected = None
    if args.transition_id:
        selected = next((t for t in transitions if str(t.get("id")) == args.transition_id), None)
    elif args.transition_name:
        selected = next(
            (
                t for t in transitions
                if str(t.get("name", "")).strip().lower() == args.transition_name.strip().lower()
            ),
            None,
        )

    if not selected:
        raise JiraError("Requested transition is not currently available for this issue.")

    payload = {
        "issue": args.issue,
        "transition": {
            "id": selected.get("id"),
            "name": selected.get("name"),
            "to": (selected.get("to") or {}).get("name") if isinstance(selected.get("to"), dict) else selected.get("to"),
        },
    }

    if dry_run("transition", payload, args.apply):
        return 0

    client.transition(args.issue, str(selected["id"]))
    emit({"status": "updated", **payload})
    return 0


def add_field_selector(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--field-name")
    group.add_argument("--field-id")


def add_apply(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Perform the mutation. Without this flag the command is dry-run only.",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Generic Jira tools for IntelliJ / GitHub Copilot.")
    p.add_argument("--base-url")
    p.add_argument("--api-version", choices=["auto", "2", "3"])
    p.add_argument("--auth-mode", choices=["auto", "bearer", "basic", "kerberos"])

    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Verify Jira authentication.")

    x = sub.add_parser("fields", help="List Jira fields.")
    x.add_argument("--name", help="Filter fields by name substring.")

    x = sub.add_parser("search", help="Run a JQL search.")
    x.add_argument("--jql", required=True)
    x.add_argument("--fields", nargs="+")
    x.add_argument("--max-issues", type=int)

    x = sub.add_parser("get-issue", help="Get a Jira issue.")
    x.add_argument("issue")
    x.add_argument("--fields", nargs="+")
    x.add_argument("--plain", action="store_true", help="Return a compact human-oriented JSON view.")

    x = sub.add_parser("get-description", help="Get only issue summary + description.")
    x.add_argument("issue")

    x = sub.add_parser("get-field", help="Get any Jira field by display name or field ID.")
    x.add_argument("issue")
    add_field_selector(x)

    x = sub.add_parser("set-field", help="Set any editable Jira field.")
    x.add_argument("issue")
    add_field_selector(x)
    x.add_argument("--value", required=True, help="Human value or JSON for complex fields.")
    add_apply(x)

    x = sub.add_parser("add-label", help="Add a label.")
    x.add_argument("issue")
    x.add_argument("--label", required=True)
    add_apply(x)

    x = sub.add_parser("remove-label", help="Remove a label.")
    x.add_argument("issue")
    x.add_argument("--label", required=True)
    add_apply(x)

    x = sub.add_parser("add-comment", help="Add a Jira comment.")
    x.add_argument("issue")
    x.add_argument("--text", required=True)
    add_apply(x)

    x = sub.add_parser("transitions", help="List currently available workflow transitions.")
    x.add_argument("issue")

    x = sub.add_parser("transition", help="Transition an issue by ID or name.")
    x.add_argument("issue")
    group = x.add_mutually_exclusive_group(required=True)
    group.add_argument("--transition-id")
    group.add_argument("--transition-name")
    add_apply(x)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        client = JiraClient(load_config(args))

        handlers = {
            "doctor": cmd_doctor,
            "fields": cmd_fields,
            "search": cmd_search,
            "get-issue": cmd_get_issue,
            "get-description": cmd_get_description,
            "get-field": cmd_get_field,
            "set-field": cmd_set_field,
            "add-label": cmd_add_label,
            "remove-label": cmd_remove_label,
            "add-comment": cmd_add_comment,
            "transitions": cmd_transitions,
            "transition": cmd_transition,
        }

        return handlers[args.command](client, args)
    except JiraError as exc:
        emit({"status": "error", "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
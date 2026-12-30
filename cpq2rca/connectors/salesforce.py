"""Live Salesforce connector (REST API).

Authentication options:
  * Salesforce CLI
  * Access token
  * Client credentials
  * Username/password

Read-only: describe and SOQL query calls (REST and Tooling API).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time

import requests

from .base import ApiLimitExceeded, Connector, ObjectNotFound

API_VERSION = "v62.0"
MAX_ATTEMPTS = 4
RETRY_STATUS = (429, 500, 502, 503, 504)


def _as_list(v) -> list:
    return [] if v is None else v if isinstance(v, list) else [v]


def _criteria(c) -> dict:
    if not isinstance(c, dict):
        return {}
    return {"items": [{"field": i.get("field"), "operation": i.get("operation"), "value": i.get("value")}
                      for i in _as_list(c.get("criteriaItems")) if isinstance(i, dict)],
            "formula": c.get("formula"), "boolean_filter": c.get("booleanFilter")}


def _actions(a) -> list[dict]:
    return [{"type": x.get("type"), "name": x.get("name")} for x in _as_list((a or {}).get("action"))
            if isinstance(x, dict)]


def approval_from_metadata(m: dict) -> dict:
    """The parts of ApprovalProcess metadata a migration needs, in plain structures."""
    steps = []
    for s in _as_list(m.get("approvalStep")):
        ap = (s.get("assignedApprover") or {}) if isinstance(s, dict) else {}
        steps.append({
            "name": s.get("name"), "label": s.get("label"), "criteria": _criteria(s.get("entryCriteria")),
            "approvers": [{"type": a.get("type"), "name": a.get("name")} for a in _as_list(ap.get("approver"))
                          if isinstance(a, dict)],
            "when_multiple": ap.get("whenMultipleApprovers"),
            "if_criteria_not_met": s.get("ifCriteriaNotMet"),
            "reject_behavior": (s.get("rejectBehavior") or {}).get("type") if isinstance(s.get("rejectBehavior"), dict)
            else None,
            "allow_delegate": s.get("allowDelegate") == "true"})
    nxt = m.get("nextAutomatedApprover") or {}
    return {"entry_criteria": _criteria(m.get("entryCriteria")), "steps": steps,
            "initial_submission_actions": _actions(m.get("initialSubmissionActions")),
            "final_approval_actions": _actions(m.get("finalApprovalActions")),
            "final_rejection_actions": _actions(m.get("finalRejectionActions")),
            "recall_actions": _actions(m.get("recallActions")),
            "allowed_submitters": [{"type": x.get("type"), "submitter": x.get("submitter")}
                                   for x in _as_list(m.get("allowedSubmitters")) if isinstance(x, dict)],
            "record_editability": m.get("recordEditability"),
            "next_automated_approver": {"user_field": nxt.get("userHierarchyField"),
                                        "use_owner_field": nxt.get("useApproverFieldOfRecordOwner") == "true"}
            if nxt else None,
            "label": m.get("label")}


class SfCliError(RuntimeError):
    """A Salesforce CLI command failed; the message is the CLI's own."""


class SalesforceConnector(Connector):

    def __init__(
        self,
        instance_url: str,
        access_token: str,
        api_version: str = API_VERSION,
        timeout: int = 120,
        token_refresher=None
    ):
        self.instance_url = instance_url.rstrip("/")
        self.api = f"{self.instance_url}/services/data/{api_version}"
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json"})
        self._set_token(access_token)
        self.timeout = timeout
        # Optional callable returning a fresh access token; used once when the
        # session expires (401) part-way through a long extract.
        self.token_refresher = token_refresher
        self._describe_cache: dict = {}

    def _set_token(self, access_token: str) -> None:
        self._token = access_token
        self.s.headers["Authorization"] = f"Bearer {access_token}"

    def session_for_browser(self) -> tuple[str, str]:
        """(instance URL, access token) for a frontdoor login to a Setup page that has no API.
        The token must never be printed or logged."""
        return self.instance_url, self._token

    # Authentication helpers

    @staticmethod
    def _run_sf(sf: str, args: list[str]) -> dict:
        """Run an sf CLI command with --json and return its "result".

        Raises SfCliError carrying the CLI's own message (not a bare
        CalledProcessError) so the user can see what went wrong.
        """
        proc = subprocess.run(
            [sf, *args, "--json"], capture_output=True, text=True, timeout=120
        )
        try:
            body = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            body = {}
        if proc.returncode != 0 or body.get("status", 0) != 0:
            msg = body.get("message") or proc.stderr.strip() or proc.stdout.strip()
            raise SfCliError(f"'sf {' '.join(args)}' failed: {msg or f'exit code {proc.returncode}'}")
        return body.get("result") or {}

    @staticmethod
    def _usable(token) -> bool:
        return bool(token) and not str(token).startswith("[REDACTED")

    @classmethod
    def _sf_cli_token(cls, sf: str, alias: str) -> str:
        """Get an access token from the Salesforce CLI.

        Tries the commands that work across CLI versions, in order:
          1. sf org auth show-access-token   (newer CLIs)
          2. sf org display --verbose        (older CLIs; token in result)
        """
        errors = []
        attempts = (
            ["org", "auth", "show-access-token", "--target-org", alias],
            ["org", "display", "--verbose", "--target-org", alias],
        )
        for args in attempts:
            try:
                token = cls._run_sf(sf, args).get("accessToken")
            except (SfCliError, subprocess.TimeoutExpired) as e:
                errors.append(str(e))
                continue
            if cls._usable(token):
                return token
            errors.append(f"'sf {' '.join(args)}' returned no usable access token")
        raise RuntimeError(
            f"Could not get an access token for org '{alias}' from the Salesforce CLI. "
            f"Check the alias with 'sf org list' and log in again with 'sf org login web -a {alias}'. "
            "Details: " + " | ".join(errors)
        )

    @classmethod
    def from_sf_cli(cls, alias: str) -> "SalesforceConnector":
        sf = shutil.which("sf")

        if not sf:
            raise RuntimeError(
                "Salesforce CLI ('sf') not found on PATH. Install it with "
                "'npm install --global @salesforce/cli'."
            )

        try:
            res = cls._run_sf(sf, ["org", "display", "--target-org", alias])
        except SfCliError as e:
            raise RuntimeError(
                f"Salesforce CLI does not know org '{alias}'. Check 'sf org list' "
                f"or log in with 'sf org login web -a {alias}'. Details: {e}"
            ) from e

        instance_url = res.get("instanceUrl")
        if not instance_url:
            raise RuntimeError(f"Salesforce CLI returned no instance URL for org '{alias}'")

        return cls(
            instance_url,
            cls._sf_cli_token(sf, alias),
            token_refresher=lambda: cls._sf_cli_token(sf, alias)
        )

    @classmethod
    def _token(cls, domain: str, data: dict) -> "SalesforceConnector":
        r = requests.post(
            f"https://{domain}/services/oauth2/token",
            data=data,
            timeout=60
        )
        r.raise_for_status()
        body = r.json()
        return cls(body["instance_url"], body["access_token"])

    @classmethod
    def client_credentials(cls, domain, client_id, client_secret):
        return cls._token(
            domain,
            {
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret
            }
        )

    @classmethod
    def password_flow(
        cls, domain, client_id, client_secret, username, password
    ):
        return cls._token(
            domain,
            {
                "grant_type": "password",
                "client_id": client_id,
                "client_secret": client_secret,
                "username": username,
                "password": password
            }
        )

    # API calls

    def _get(self, url: str, params=None) -> dict:
        refreshed = False
        attempt = 0
        while True:
            attempt += 1
            try:
                r = self.s.get(url, params=params, timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt < MAX_ATTEMPTS:
                    time.sleep(2 ** attempt * 5)
                    continue
                raise RuntimeError(
                    f"Salesforce API unreachable after {attempt} attempts: {e}"
                ) from e

            if r.status_code == 404:
                raise ObjectNotFound(url)

            if r.status_code == 401 and self.token_refresher and not refreshed:
                # Session expired mid-run: get a new token once and retry.
                self._set_token(self.token_refresher())
                refreshed = True
                continue

            if r.status_code == 403 and "REQUEST_LIMIT_EXCEEDED" in r.text:
                raise ApiLimitExceeded(
                    "Salesforce API request limit exceeded for this org. "
                    "Wait for the 24-hour limit to reset or ask the client to "
                    f"raise it, then re-run. Details: {r.text[:300]}"
                )

            if r.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                retry_after = r.headers.get("Retry-After", "")
                time.sleep(int(retry_after) if retry_after.isdigit() else 2 ** attempt * 5)
                continue

            if r.status_code >= 400:
                raise RuntimeError(
                    f"Salesforce API error {r.status_code}: {r.text[:500]}"
                )

            return r.json()

    # Writes (catalog load / rollback only; everything else is read-only)

    def _send(self, method: str, url: str, **kw):
        refreshed = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                r = self.s.request(method, url, timeout=self.timeout, **kw)
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt < MAX_ATTEMPTS:
                    time.sleep(2 ** attempt * 5)
                    continue
                raise RuntimeError(f"Salesforce API unreachable: {e}") from e
            if r.status_code == 401 and self.token_refresher and not refreshed:
                self._set_token(self.token_refresher())
                refreshed = True
                continue
            if r.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                time.sleep(2 ** attempt * 5)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Salesforce API error {r.status_code}: {r.text[:500]}")
            return r.json() if r.text else None
        raise RuntimeError("Salesforce API: too many retries")

    def create(self, sobject: str, records: list[dict]) -> list[dict]:
        """Insert records, 200 per call, not all-or-none. Returns [{id, success, errors}] in order."""
        out = []
        for i in range(0, len(records), 200):
            body = {"allOrNone": False,
                    "records": [{"attributes": {"type": sobject}, **r} for r in records[i:i + 200]]}
            out += self._send("POST", f"{self.api}/composite/sobjects", json=body)
        return out

    def update(self, sobject: str, records: list[dict]) -> list[dict]:
        out = []
        for i in range(0, len(records), 200):
            body = {"allOrNone": False,
                    "records": [{"attributes": {"type": sobject}, **r} for r in records[i:i + 200]]}
            out += self._send("PATCH", f"{self.api}/composite/sobjects", json=body)
        return out

    def set_constraint_status(self, expression_set_id: str, version_id: str, status: str) -> tuple[bool, str]:
        """Activate / deactivate a constraint model version through the resource Constraint Builder uses
        (it deploys the model to the solver; an IsActive update does not). It can answer 200 with
        success false."""
        try:
            r = self._send("PATCH", f"{self.api}/industries/constraints/{expression_set_id}/versions/{version_id}",
                           json={"status": status})
        except RuntimeError as e:
            return False, str(e)[:500]
        if isinstance(r, dict) and r.get("success") is False:
            return False, json.dumps(r)[:500]
        return True, ""

    def get_blob(self, path: str) -> str:
        """Content of a blob field: SOQL returns its link (/services/data/vXX/sobjects/OBJ/ID/FIELD), not the data."""
        if not path.startswith("/services/data/"):
            raise ValueError("not a Salesforce blob link")
        for _ in range(2):
            r = self.s.get(f"{self.instance_url}{path}", timeout=self.timeout)
            if r.status_code == 401 and self.token_refresher:
                self._set_token(self.token_refresher())
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Salesforce API error {r.status_code}: {r.text[:300]}")
            return r.content.decode("utf-8", "replace")
        raise RuntimeError("Salesforce API: login expired")

    def rest(self, method: str, path: str, body=None):
        """Call a REST resource under /services/data/vXX.X (e.g. connect/business-rules/expression-set/ID).
        Raises RuntimeError with Salesforce's message on 4xx/5xx."""
        return self._send(method, f"{self.api}/{path.lstrip('/')}", **({"json": body} if body is not None else {}))

    def latest_version(self) -> str:
        """The newest REST API version the org serves (GET /services/data lists them)."""
        if not getattr(self, "_latest", None):
            try:
                vs = self._send("GET", f"{self.instance_url}/services/data") or []
                self._latest = "v" + max((v["version"] for v in vs), key=lambda x: float(x))
            except (RuntimeError, ValueError, KeyError, TypeError):
                self._latest = self.api.rsplit("/", 1)[-1]
        return self._latest

    def rest_latest(self, method: str, path: str, body=None):
        """rest() on the org's newest API version (resources newer than the default version)."""
        return self._send(method, f"{self.instance_url}/services/data/{self.latest_version()}/{path.lstrip('/')}",
                          **({"json": body} if body is not None else {}))

    def rest_newest(self, method: str, path: str, body=None, versions=("v66.0", "v65.0", "v64.0", "v63.0")):
        """Like rest(), on the newest of these API versions the org serves (for resources newer than
        the default version). Returns (version used, response)."""
        last = None
        for v in versions:
            try:
                return v, self._send(method, f"{self.instance_url}/services/data/{v}/{path.lstrip('/')}",
                                     **({"json": body} if body is not None else {}))
            except RuntimeError as e:
                last = e
                if "404" not in str(e) and "NOT_FOUND" not in str(e):
                    raise
        raise last

    def invoke_action(self, name: str, inputs: dict) -> tuple[bool, str]:
        """Run a standard invocable action (e.g. refreshDecisionTable). Returns (ok, message)."""
        try:
            r = self._send("POST", f"{self.api}/actions/standard/{name}", json={"inputs": [inputs]})
        except RuntimeError as e:
            return False, str(e)[:500]
        r = (r or [{}])[0]
        if not r.get("isSuccess", True):
            return False, json.dumps(r.get("errors"))[:500]
        return True, ""

    def delete(self, ids: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(ids), 200):
            out += self._send("DELETE", f"{self.api}/composite/sobjects",
                              params={"ids": ",".join(ids[i:i + 200]), "allOrNone": "false"})
        return out

    def org_info(self) -> dict:
        try:
            q = self._get(
                f"{self.api}/query",
                {
                    "q": (
                        "SELECT Id, Name, OrganizationType, IsSandbox "
                        "FROM Organization"
                    )
                }
            )

            org = q["records"][0]
            pkgs = self._installed_packages()

            return {
                "org_id": org["Id"],
                "org_name": org["Name"],
                "edition": org.get("OrganizationType"),
                "is_sandbox": org.get("IsSandbox"),
                "instance_url": self.instance_url,
                "packages": pkgs,
                "currencies": self._currencies(),
                "source": "salesforce"
            }

        except Exception as e:
            return {
                "instance_url": self.instance_url,
                "source": "salesforce",
                "warning": str(e)
            }

    def _currencies(self) -> list[dict]:
        """Active currencies. CurrencyType only exists when multi-currency is
        enabled, so an empty list means a single-currency org."""
        try:
            q = self._get(
                f"{self.api}/query",
                {
                    "q": (
                        "SELECT IsoCode, IsCorporate, ConversionRate "
                        "FROM CurrencyType WHERE IsActive = true"
                    )
                }
            )
        except (ObjectNotFound, RuntimeError):
            return []
        return [
            {
                "iso_code": r["IsoCode"],
                "corporate": bool(r.get("IsCorporate")),
                "conversion_rate": r.get("ConversionRate")
            }
            for r in q.get("records", [])
        ]

    def _installed_packages(self) -> list[dict]:
        try:
            q = self._get(
                f"{self.api}/tooling/query",
                {
                    "q": (
                        "SELECT SubscriberPackage.NamespacePrefix, "
                        "SubscriberPackage.Name, "
                        "SubscriberPackageVersion.MajorVersion, "
                        "SubscriberPackageVersion.MinorVersion "
                        "FROM InstalledSubscriberPackage"
                    )
                }
            )

            out = []

            for r in q.get("records", []):
                sp = r.get("SubscriberPackage") or {}
                v = r.get("SubscriberPackageVersion") or {}

                out.append({
                    "namespace": sp.get("NamespacePrefix"),
                    "name": sp.get("Name"),
                    "version": (
                        f"{v.get('MajorVersion')}.{v.get('MinorVersion')}"
                    )
                })

            return out

        except Exception:
            return []

    def _describe(self, sobject: str, tooling: bool = False) -> dict:
        key = (sobject, tooling)
        if key not in self._describe_cache:
            base = f"{self.api}/tooling" if tooling else self.api
            self._describe_cache[key] = self._get(f"{base}/sobjects/{sobject}/describe")
        return self._describe_cache[key]

    def describe_fields(self, sobject: str) -> set[str]:
        return {f["name"] for f in self._describe(sobject)["fields"]}

    def describe(self, sobject: str) -> list[dict]:
        return [
            {
                "name": f["name"],
                "label": f.get("label"),
                "type": f.get("type"),
                "custom": bool(f.get("custom")),
                "formula": bool(f.get("calculated")),
                "reference_to": f.get("referenceTo") or [],
                "picklist_values": [v["value"] for v in f.get("picklistValues") or [] if v.get("active", True)],
                "required": bool(f.get("createable")) and not f.get("nillable", True)
                and not f.get("defaultedOnCreate") and f.get("type") != "boolean",
            }
            for f in self._describe(sobject)["fields"]
        ]

    def _query(self, soql: str, tooling: bool = False) -> list[dict]:
        base = f"{self.api}/tooling" if tooling else self.api
        page = self._get(f"{base}/query", {"q": soql})
        records = list(page["records"])
        while not page.get("done", True):
            page = self._get(self.instance_url + page["nextRecordsUrl"])
            records.extend(page["records"])
        for r in records:
            r.pop("attributes", None)
        return records

    def _select(self, sobject: str, wanted: list[str], tooling: bool = False) -> list[str]:
        """The wanted fields that exist in this org/API version (keeps queries valid)."""
        have = {f["name"] for f in self._describe(sobject, tooling)["fields"]}
        return [f for f in wanted if f in have]

    # ---------------------------------------------------------- automation

    def _entities(self, objects: list[str]) -> dict[str, dict]:
        """Map every way an object can be referenced (API name, DurableId and its
        15-character form) to {"name", "label"}."""
        out = {}
        for i in range(0, len(objects), 100):
            names = ", ".join(f"'{o}'" for o in objects[i:i + 100])
            for r in self._query(
                "SELECT DurableId, QualifiedApiName, Label FROM EntityDefinition "
                f"WHERE QualifiedApiName IN ({names})"
            ):
                info = {"name": r["QualifiedApiName"], "label": r.get("Label")}
                for k in (r["QualifiedApiName"], r.get("DurableId")):
                    if k:
                        out[k] = info
                        out[k[:15]] = info
        return out

    def automation(self, objects: list[str]) -> dict:
        result = {"apex_triggers": [], "validation_rules": [], "flows": [], "approval_processes": [], "errors": []}
        try:
            ents = self._entities(objects)
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"EntityDefinition: {e}")
            ents = {o: {"name": o, "label": o} for o in objects}
        by_label = {v["label"]: v for v in ents.values() if v.get("label")}

        def resolve(ref, label=None):
            if ref and (ref in ents or str(ref)[:15] in ents):
                return ents.get(ref) or ents[str(ref)[:15]]
            if label and label in by_label:
                return by_label[label]
            return None

        def run(kind, fn):
            try:
                fn()
            except ApiLimitExceeded:
                raise
            except Exception as e:  # noqa: BLE001 - keep the other inventories
                result["errors"].append(f"{kind}: {e.__class__.__name__}: {str(e)[:300]}")

        def triggers():
            cols = self._select("ApexTrigger", ["Id", "Name", "TableEnumOrId", "Status", "NamespacePrefix",
                                                "LengthWithoutComments", "ApiVersion", "UsageBeforeInsert",
                                                "UsageAfterInsert", "UsageBeforeUpdate", "UsageAfterUpdate",
                                                "UsageBeforeDelete", "UsageAfterDelete"], tooling=True)
            for r in self._query(f"SELECT {', '.join(cols)} FROM ApexTrigger", tooling=True):
                ent = resolve(r.get("TableEnumOrId"))
                if not ent or r.get("NamespacePrefix"):
                    continue  # not on a CPQ object, or part of a managed package
                events = [k[5:] for k, v in r.items() if k.startswith("Usage") and v]
                result["apex_triggers"].append({
                    "id": r["Id"], "name": r["Name"], "object": ent["name"],
                    "active": r.get("Status") == "Active", "lines": r.get("LengthWithoutComments"),
                    "api_version": r.get("ApiVersion"), "events": events})

        def validation_rules():
            cols = self._select("ValidationRule", ["Id", "ValidationName", "Active", "ErrorMessage",
                                                   "ErrorDisplayField", "EntityDefinitionId",
                                                   "NamespacePrefix", "Description"], tooling=True)
            for r in self._query(f"SELECT {', '.join(cols)} FROM ValidationRule", tooling=True):
                ent = resolve(r.get("EntityDefinitionId"))
                if not ent or r.get("NamespacePrefix"):
                    continue
                result["validation_rules"].append({
                    "id": r["Id"], "name": r["ValidationName"], "object": ent["name"],
                    "active": bool(r.get("Active")), "error_message": r.get("ErrorMessage"),
                    "error_field": r.get("ErrorDisplayField"), "description": r.get("Description")})

        def flows():
            cols = self._select("FlowDefinitionView", ["DurableId", "ApiName", "Label", "ProcessType",
                                                       "TriggerType", "TriggerObjectOrEventId",
                                                       "TriggerObjectOrEventLabel", "IsActive",
                                                       "NamespacePrefix", "Description"])
            for r in self._query(f"SELECT {', '.join(cols)} FROM FlowDefinitionView WHERE IsActive = true"):
                ent = resolve(r.get("TriggerObjectOrEventId"), r.get("TriggerObjectOrEventLabel"))
                if not ent or r.get("NamespacePrefix"):
                    continue  # only record-triggered flows / processes on CPQ objects
                result["flows"].append({
                    "id": r.get("DurableId") or r["ApiName"], "name": r.get("Label") or r["ApiName"],
                    "api_name": r["ApiName"], "object": ent["name"], "active": True,
                    "process_type": r.get("ProcessType"), "trigger_type": r.get("TriggerType"),
                    "description": r.get("Description")})

        def approvals():
            defs = self._query("SELECT Id, Name, DeveloperName, TableEnumOrId, State, Description, LockType "
                               "FROM ProcessDefinition WHERE Type = 'Approval'")
            found = []
            for d in defs:
                ent = resolve(d.get("TableEnumOrId"))
                if ent:
                    found.append((d, ent["name"]))
            meta = {}
            try:
                names = [f"{obj}.{d['DeveloperName']}" for d, obj in found]
                for i in range(0, len(names), 10):
                    meta.update(self.read_metadata("ApprovalProcess", names[i:i + 10]))
            except ApiLimitExceeded:
                raise
            except Exception as e:  # noqa: BLE001 - keep the list without details
                result["errors"].append(f"Approval process details (Metadata API): {e.__class__.__name__}: "
                                        f"{str(e)[:200]}")
            for d, obj in found:
                m = meta.get(f"{obj}.{d['DeveloperName']}")
                rec = {"id": d["Id"], "name": d.get("Name") or d["DeveloperName"], "api_name": d["DeveloperName"],
                       "object": obj, "active": d.get("State") == "Active", "description": d.get("Description"),
                       "record_lock": d.get("LockType"), "metadata": bool(m)}
                if m:
                    rec.update(approval_from_metadata(m))
                else:
                    rec["steps"] = [{"name": n.get("DeveloperName"), "label": n.get("Name")} for n in self._query(
                        f"SELECT Name, DeveloperName FROM ProcessNode WHERE ProcessDefinitionId = '{d['Id']}'")]
                result["approval_processes"].append(rec)

        run("Apex triggers", triggers)
        run("Validation rules", validation_rules)
        run("Flows", flows)
        run("Approval processes", approvals)
        return result

    def read_metadata(self, mtype: str, full_names: list[str]) -> dict[str, dict]:
        """Metadata API readMetadata (read-only), as {fullName: nested dict}. Repeated tags become lists."""
        import xml.etree.ElementTree as ET
        from xml.sax.saxutils import escape

        names = "".join(f"<met:fullNames>{escape(n)}</met:fullNames>" for n in full_names)
        body = ('<?xml version="1.0" encoding="utf-8"?><soapenv:Envelope '
                'xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
                'xmlns:met="http://soap.sforce.com/2006/04/metadata"><soapenv:Header><met:SessionHeader>'
                f'<met:sessionId>{escape(self._token)}</met:sessionId></met:SessionHeader></soapenv:Header>'
                f'<soapenv:Body><met:readMetadata><met:type>{escape(mtype)}</met:type>{names}</met:readMetadata>'
                '</soapenv:Body></soapenv:Envelope>')
        ver = self.api.rsplit("/v", 1)[-1]
        r = self.s.post(f"{self.instance_url}/services/Soap/m/{ver}", data=body.encode(), timeout=self.timeout,
                        headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""',
                                 "Accept": "text/xml"})
        root = ET.fromstring(r.content)

        def strip(tag):
            return tag.rsplit("}", 1)[-1]
        fault = next((e for e in root.iter() if strip(e.tag) == "faultstring"), None)
        if fault is not None:
            raise RuntimeError(fault.text or "Metadata API fault")

        def conv(e):
            kids = list(e)
            if not kids:
                return e.text
            out: dict = {}
            for k in kids:
                out.setdefault(strip(k.tag), []).append(conv(k))
            return {k: v[0] if len(v) == 1 else v for k, v in out.items()}
        res = {}
        for rec in (e for e in root.iter() if strip(e.tag) == "records"):
            d = conv(rec)
            if isinstance(d, dict) and d.get("fullName"):
                res[d["fullName"]] = d
        return res

    def query_all(
        self,
        sobject: str,
        fields: list[str],
        where: str = ""
    ) -> list[dict]:
        soql = f"SELECT {', '.join(fields)} FROM {sobject}"
        if where:
            soql += f" WHERE {where}"
        return self._query(soql + " ORDER BY Id")

    def count(self, sobject: str, where: str = "") -> int:
        soql = f"SELECT COUNT() FROM {sobject}"
        if where:
            soql += f" WHERE {where}"
        return self._get(f"{self.api}/query", {"q": soql})["totalSize"]

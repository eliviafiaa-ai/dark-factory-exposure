#!/usr/bin/env python3
"""Exposure Stage 1 HTTP API (Python standard library only)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


VERSION_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
DB_PATH = os.environ.get("DATA_FILE", "/data/exposure.json")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def fail(status: int, code: str, message: str):
    raise ApiError(status, code, message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def version(value):
    if not isinstance(value, str) or not VERSION_RE.fullmatch(value):
        fail(422, "validation_failed", "version must be MAJOR.MINOR.PATCH with canonical non-negative integers")
    return tuple(int(part) for part in value.split("."))


def valid_int(value, low, high):
    return type(value) is int and low <= value <= high


def fields(obj, required, optional=()):
    if not isinstance(obj, dict) or set(obj) - set(required) - set(optional) or set(required) - set(obj):
        fail(422, "validation_failed", "body has missing, unknown, or invalid fields")


def valid_string(value):
    return isinstance(value, str) and bool(value)


def parse_windows(value):
    if not isinstance(value, list) or not value or any(not valid_int(x, 0, 6) for x in value) or len(set(value)) != len(value):
        fail(422, "validation_failed", "windows must be a non-empty list of distinct integers from 0 to 6")
    return value


def range_contains(rng, ver):
    introduced = None if rng["introduced"] is None else (version(rng["introduced"]) if isinstance(rng["introduced"], str) else tuple(rng["introduced"]))
    fixed = None if rng["fixed"] is None else (version(rng["fixed"]) if isinstance(rng["fixed"], str) else tuple(rng["fixed"]))
    return (introduced is None or ver >= introduced) and (fixed is None or ver < fixed)


def new_state():
    return {"teams": {}, "deployments": {}, "tokens": {}, "used_tokens": [], "feed_token": None,
            "scanner_token": None, "ops_token": None, "releases": {}, "advisories": {},
            "scans": {}, "changes": {}, "exposures": {}, "exposure_history": [], "plans": {},
            "release_events": [], "token_events": [], "highest_day": 0, "idempotency": {}}


class Store:
    """One serialized state transition per request, atomically replaced on disk."""
    def __init__(self):
        self.lock = threading.RLock()
        self.pending_idempotency = None
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        self.mac_key = self.load_mac_key()
        try:
            with open(DB_PATH, "r", encoding="utf-8") as f:
                self.s = json.load(f)
            self.validate_state(self.s)
        except FileNotFoundError:
            self.s = new_state()
            self.persist()

    def load_mac_key(self):
        """Keep the export signing key beside durable state, never in exports."""
        key_path = DB_PATH + ".key"
        try:
            with open(key_path, "rb") as f:
                key = f.read()
            if len(key) != 32:
                raise RuntimeError("invalid state signing key")
            return key
        except FileNotFoundError:
            key = secrets.token_bytes(32)
            try:
                fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                with open(key_path, "rb") as f:
                    key = f.read()
                if len(key) != 32:
                    raise RuntimeError("invalid state signing key")
                return key
            with os.fdopen(fd, "wb") as f:
                f.write(key)
                f.flush()
                os.fsync(f.fileno())
            return key

    def sign_export(self, payload):
        return hmac.new(self.mac_key, canonical(payload).encode(), hashlib.sha256).hexdigest()

    def persist(self):
        raw = canonical(self.s).encode()
        tmp = DB_PATH + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, DB_PATH)
        try:
            fd = os.open(os.path.dirname(DB_PATH) or ".", os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
        except (AttributeError, OSError):
            pass

    @staticmethod
    def validate_state(s):
        if not isinstance(s, dict) or set(s) != set(new_state()):
            raise ValueError("invalid persisted state")
        maps = ("teams", "deployments", "tokens", "releases", "advisories", "scans", "changes", "exposures", "plans", "idempotency")
        if any(not isinstance(s[k], dict) for k in maps):
            raise ValueError("invalid state maps")
        lists = ("used_tokens", "exposure_history", "release_events", "token_events")
        if any(not isinstance(s[k], list) for k in lists) or type(s["highest_day"]) is not int or s["highest_day"] < 0:
            raise ValueError("invalid state lists or day")
        for tid, team in s["teams"].items():
            if not isinstance(tid, str) or not ID_RE.fullmatch(tid) or not isinstance(team, dict) or set(team) != {"token"} or not valid_string(team["token"]):
                raise ValueError("invalid team")
        for role in ("feed", "scanner", "ops"):
            token = s[role + "_token"]
            if token is not None and not valid_string(token):
                raise ValueError("invalid role token")
        if any(not valid_string(t) for t in s["used_tokens"]) or len(set(s["used_tokens"])) != len(s["used_tokens"]):
            raise ValueError("invalid token history")
        for did, dep in s["deployments"].items():
            required = {"deployment_id", "team_id", "criticality", "windows", "packages", "last_scan_day"}
            if not isinstance(dep, dict) or set(dep) != required or dep["deployment_id"] != did or dep["team_id"] not in s["teams"]:
                raise ValueError("invalid deployment")
            if not valid_int(dep["criticality"], 1, 5) or not isinstance(dep["packages"], dict):
                raise ValueError("invalid deployment values")
            parse_windows(dep["windows"])
            if dep["last_scan_day"] is not None and (type(dep["last_scan_day"]) is not int or dep["last_scan_day"] < 0):
                raise ValueError("invalid scan day")
            for package, ver in dep["packages"].items():
                if not isinstance(package, str) or not NAME_RE.fullmatch(package) or not isinstance(ver, list) or len(ver) != 3 or any(type(x) is not int or x < 0 or x > 999999999 for x in ver):
                    raise ValueError("invalid running package")
        for package, versions in s["releases"].items():
            if not isinstance(package, str) or not NAME_RE.fullmatch(package) or not isinstance(versions, list):
                raise ValueError("invalid releases")
            for ver in versions: version(ver)
        for item in s["release_events"]:
            if not isinstance(item, dict) or set(item) != {"package", "version", "day"} or item["version"] not in s["releases"].get(item["package"], []):
                raise ValueError("invalid release event")
            version(item["version"])
            if type(item["day"]) is not int or item["day"] < 0 or item["day"] > s["highest_day"]:
                raise ValueError("invalid release event day")
        for item in s["token_events"]:
            if not isinstance(item, dict) or set(item) != {"token", "caller", "day"} or not valid_string(item["token"]) or item["token"] not in s["used_tokens"]:
                raise ValueError("invalid token event")
            if not isinstance(item["caller"], str) or type(item["day"]) is not int or item["day"] < 0 or item["day"] > s["highest_day"]:
                raise ValueError("invalid token event details")
        for aid, advisory in s["advisories"].items():
            required = {"advisory_id", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"}
            if not isinstance(advisory, dict) or set(advisory) != required or advisory["advisory_id"] != aid or not isinstance(aid, str) or not ID_RE.fullmatch(aid):
                raise ValueError("invalid advisory")
            if not isinstance(advisory["package"], str) or not NAME_RE.fullmatch(advisory["package"]) or not isinstance(advisory["ranges"], list) or not 1 <= len(advisory["ranges"]) <= 10:
                raise ValueError("invalid advisory values")
            if not valid_int(advisory["severity"], 0, 100) or not valid_int(advisory["likelihood"], 0, 1000):
                raise ValueError("invalid advisory risk")
            for r in advisory["ranges"]:
                fields(r, ["introduced", "fixed"])
                iv = None if r["introduced"] is None else version(r["introduced"])
                fv = None if r["fixed"] is None else version(r["fixed"])
                if iv is not None and fv is not None and iv >= fv: raise ValueError("invalid range")
        for day, plan in s["plans"].items():
            if not isinstance(plan, dict) or str(plan.get("day")) != day or not valid_int(plan.get("slots"), 0, 1000) or not isinstance(plan.get("upgrades"), list):
                raise ValueError("invalid plan")

    def snapshot(self):
        return json.loads(canonical(self.s))

    def restore(self, s):
        self.validate_state(s)
        old = self.s
        self.s = s
        try: self.persist()
        except Exception:
            self.s = old
            raise

    def caller(self, token):
        s = self.s
        if token == s["feed_token"] and token is not None: return "feed"
        if token == s["scanner_token"] and token is not None: return "scanner"
        if token == s["ops_token"] and token is not None: return "ops"
        for tid, t in s["teams"].items():
            if t["token"] == token: return "team:" + tid
        return None

    def windows(self, did, day):
        d = self.s["deployments"][did]
        for change in self.s["changes"].get(did, []):
            if change["day"] <= day:
                d = {**d, **{k: v for k, v in change.items() if k != "day"}}
        return d

    def runs(self, did):
        return self.s["deployments"][did].get("packages", {})

    def exposed(self, did, adv, day=None):
        a = self.s["advisories"][adv]
        v = self.runs(did).get(a["package"])
        if v is None: return None
        vt = tuple(v)
        if any(range_contains(r, vt) for r in a["ranges"]): return v
        return None

    def sync_exposures(self, day):
        """Apply exposure open/close transitions for all affected current pairs."""
        s = self.s
        pairs = [(did, aid) for did in s["deployments"] for aid in s["advisories"]]
        for did, aid in pairs:
            key = did + "\0" + aid
            current = self.exposed(did, aid, day)
            active = s["exposures"].get(key)
            if current is None:
                if active:
                    active["closed_day"] = day
                    s["exposure_history"].append(active)
                s["exposures"].pop(key, None)
            elif active is None:
                a = s["advisories"][aid]
                extra = 7 if a["severity"] >= 90 else 30 if a["severity"] >= 70 else 90 if a["severity"] >= 40 else 180
                s["exposures"][key] = {"deployment_id": did, "advisory_id": aid, "package": a["package"],
                    "version": current, "opened_day": day, "fix_by": day + extra}
            else:
                active["version"] = current

    def exposure_rows(self, day):
        rows = []
        for x in self.s["exposures"].values():
            a = self.s["advisories"][x["advisory_id"]]
            rows.append({**x, "version":".".join(map(str,x["version"])), "exploited": a["exploited_day"] is not None,
                         "overdue": day > x["fix_by"]})
        return sorted(rows, key=lambda x: (x["deployment_id"], x["advisory_id"]))

    def exposure_weight(self, x, day):
        d = self.windows(x["deployment_id"], day)
        a = self.s["advisories"][x["advisory_id"]]
        return d["criticality"] * a["severity"] * (10 if a["exploited_day"] is not None and a["exploited_day"] <= day else 1) * (5 if day > x["fix_by"] else 1)

    def plan(self, day, slots):
        rows = self.exposure_rows(day)
        rows = [x for x in rows if day % 7 in self.windows(x["deployment_id"], day)["windows"]]
        rows.sort(key=lambda x: (-self.exposure_weight(x, day), x["deployment_id"], x["advisory_id"]))
        upgrades, used = [], set()
        for x in rows:
            key = (x["deployment_id"], x["package"])
            if key in used or len(upgrades) >= slots: continue
            current = version(x["version"])
            adv = self.s["advisories"][x["advisory_id"]]
            releases = sorted((version(v) for v in self.s["releases"].get(x["package"], [])))
            target = next((v for v in releases if v > current and not any(range_contains(r, v) for r in adv["ranges"])), None)
            if target is None: continue
            used.add(key)
            upgrades.append({"deployment_id": x["deployment_id"], "package": x["package"], "version": ".".join(map(str, target))})
        # Fill remaining slots with any eligible newer release. Rule 4 allows a
        # short plan only when no valid exposure-closing upgrade remains.
        if len(upgrades) < slots:
            for did in sorted(self.s["deployments"]):
                dep = self.windows(did, day)
                if day % 7 not in dep["windows"]:
                    continue
                for package, running in sorted(self.runs(did).items()):
                    key = (did, package)
                    if key in used:
                        continue
                    newer = [version(v) for v in self.s["releases"].get(package, []) if version(v) > tuple(running)]
                    if newer:
                        target = min(newer)
                        used.add(key)
                        upgrades.append({"deployment_id": did, "package": package, "version": ".".join(map(str, target))})
                        if len(upgrades) >= slots:
                            break
                if len(upgrades) >= slots:
                    break
        return {"day": day, "slots": slots, "upgrades": upgrades}


STORE = Store()


def response(status, obj=None):
    return status, obj


def err(error):
    return error.status, {"error": {"code": error.code, "message": error.message}}


def handle(method, path, query, headers, body):
    """Called while STORE.lock is held; returns (status, JSON value or None)."""
    s = STORE.s
    if path == "/health" and method == "GET": return response(200, {"status": "ok"})
    if path == "/_test/reset" and method == "POST":
        fields(body, ["teams", "deployments", "feed_token", "scanner_token", "ops_token"])
        if not isinstance(body["teams"], list) or not isinstance(body["deployments"], list): fail(422,"validation_failed","teams and deployments must be lists")
        st = new_state()
        tokens = [body[x] for x in ("feed_token", "scanner_token", "ops_token")]
        if any(not valid_string(t) for t in tokens) or len(set(tokens)) != 3: fail(422,"validation_failed","tokens must be unique non-empty strings")
        for t in body["teams"]:
            fields(t,["team_id","token"])
            if not isinstance(t["team_id"],str) or not ID_RE.fullmatch(t["team_id"]) or not valid_string(t["token"]): fail(422,"validation_failed","invalid team")
            if t["team_id"] in st["teams"]: fail(422,"validation_failed","duplicate team id")
            if t["token"] in tokens: fail(422,"validation_failed","tokens must be unique")
            tokens.append(t["token"]); st["teams"][t["team_id"]]={"token":t["token"]}
        for d in body["deployments"]:
            fields(d,["deployment_id","team_id","criticality","windows"])
            if not isinstance(d["deployment_id"],str) or not ID_RE.fullmatch(d["deployment_id"]) or not isinstance(d["team_id"],str) or not ID_RE.fullmatch(d["team_id"]) or not valid_int(d["criticality"],1,5): fail(422,"validation_failed","invalid deployment")
            parse_windows(d["windows"])
            if d["deployment_id"] in st["deployments"] or d["team_id"] not in st["teams"]: fail(422,"validation_failed","duplicate deployment or unknown team")
            st["deployments"][d["deployment_id"]]={"deployment_id":d["deployment_id"],"team_id":d["team_id"],"criticality":d["criticality"],"windows":d["windows"],"packages":{},"last_scan_day":None}
        st["feed_token"],st["scanner_token"],st["ops_token"]=tokens[:3]
        st["used_tokens"]=list(tokens)
        st["token_events"]=[{"token":body["feed_token"],"caller":"feed","day":0},
                            {"token":body["scanner_token"],"caller":"scanner","day":0},
                            {"token":body["ops_token"],"caller":"ops","day":0}]
        st["token_events"].extend({"token":t["token"],"caller":"team:"+t["team_id"],"day":0} for t in body["teams"])
        STORE.restore(st)
        return response(204)
    if path == "/_test/export" and method == "GET":
        st=STORE.snapshot(); payload={"format":"exposure-stage-1-v1","state":st}
        return response(200,{**payload,"sha256":hashlib.sha256(canonical(payload).encode()).hexdigest(),"signature":STORE.sign_export(payload)})
    if path == "/_test/import" and method == "POST":
        fields(body,["format","state","sha256","signature"])
        payload={"format":body["format"],"state":body["state"]}
        expected_hash=hashlib.sha256(canonical(payload).encode()).hexdigest()
        expected_signature=STORE.sign_export(payload)
        if body["format"]!="exposure-stage-1-v1" or not isinstance(body["sha256"],str) or not hmac.compare_digest(expected_hash,body["sha256"]): fail(422,"validation_failed","invalid export document")
        if not isinstance(body["signature"],str) or not hmac.compare_digest(expected_signature,body["signature"]): fail(422,"validation_failed","export signature is invalid")
        try: STORE.validate_state(body["state"])
        except Exception: fail(422,"validation_failed","invalid export state")
        STORE.restore(body["state"])
        return response(204)

    # Authenticate and authorize before path ids, body, idempotency, time, and business state.
    token_header=headers.get("Authorization","")
    token=token_header[7:] if token_header.startswith("Bearer ") else None
    caller=STORE.caller(token)
    if caller is None: fail(401,"unauthenticated","missing or unknown bearer token")

    required=None
    if method=="POST" and path=="/releases": required="feed"
    elif method=="POST" and path=="/advisories": required="feed"
    elif method=="POST" and re.fullmatch(r"/advisories/[^/]+/exploited",path): required="feed"
    elif method=="GET" and re.fullmatch(r"/advisories/[^/]+",path): required="ops"
    elif method=="POST" and re.fullmatch(r"/deployments/[^/]+/scans",path): required="scanner"
    elif method=="POST" and re.fullmatch(r"/deployments/[^/]+/changes",path): required="ops"
    elif method=="GET" and re.fullmatch(r"/deployments/[^/]+",path): required="deployment_read"
    elif method=="GET" and path=="/exposures": required="exposure_read"
    elif method=="GET" and path=="/summary": required="ops"
    elif method=="POST" and path=="/plans": required="ops"
    elif method=="POST" and path=="/tokens": required="ops"
    else: fail(404,"not_found","unknown endpoint")
    allowed=(caller==required or (required=="deployment_read" and (caller=="ops" or caller.startswith("team:"))) or (required=="exposure_read" and (caller=="ops" or caller.startswith("team:"))))
    if not allowed: fail(403,"forbidden","caller is not allowed to make this call")

    # Path ids are resolved before body parsing.
    aid=None; did=None
    m=re.fullmatch(r"/advisories/([^/]+)(?:/exploited)?",path)
    if m and (path.startswith("/advisories/") and path!="/advisories"):
        aid=m.group(1)
        if not ID_RE.fullmatch(aid) or (method=="GET" or path.endswith("/exploited")) and aid not in s["advisories"]: fail(404,"not_found","advisory not found")
    m=re.fullmatch(r"/deployments/([^/]+)(?:/(?:scans|changes))?",path)
    if m and path.startswith("/deployments/"):
        did=m.group(1)
        if not ID_RE.fullmatch(did) or did not in s["deployments"]: fail(404,"not_found","deployment not found")
        if caller.startswith("team:") and s["deployments"][did]["team_id"]!=caller[5:]: fail(404,"not_found","deployment not found")

    if method=="GET" and did is not None and path=="/deployments/"+did:
        d=s["deployments"][did]
        return response(200,{"deployment":{**STORE.windows(did,s["highest_day"]),"packages":[{"package":p,"version":".".join(map(str,v))} for p,v in sorted(d["packages"].items())]}})
    if method=="GET" and aid is not None: return response(200,{"advisory":s["advisories"][aid]})
    if method=="GET" and path=="/summary":
        day=s["highest_day"]; xs=STORE.exposure_rows(day)
        return response(200,{"day":day,"open_exposures":len(xs),"overdue":sum(x["overdue"] for x in xs),"exploited_open":sum(x["exploited"] for x in xs),"risk":sum(STORE.exposure_weight(x,day) for x in xs)})
    if method=="GET" and path=="/exposures":
        if set(query)-{"deployment_id","limit","after"}: fail(422,"validation_failed","unknown query parameter")
        dep=query.get("deployment_id",[None])[0]
        if dep is not None:
            if dep not in s["deployments"] or caller.startswith("team:") and s["deployments"][dep]["team_id"]!=caller[5:]: fail(404,"not_found","deployment not found")
        try: limit=int(query.get("limit",["100"])[0])
        except Exception: fail(422,"validation_failed","invalid limit")
        if not valid_int(limit,1,500): fail(422,"validation_failed","limit must be 1 to 500")
        after=query.get("after",[None])[0]
        if after is not None and (after.count("/")!=1 or not all(ID_RE.fullmatch(x) for x in after.split("/"))): fail(422,"validation_failed","after must contain two ids joined by /")
        rows=STORE.exposure_rows(s["highest_day"])
        if caller.startswith("team:"): rows=[x for x in rows if s["deployments"][x["deployment_id"]]["team_id"]==caller[5:]]
        if dep is not None: rows=[x for x in rows if x["deployment_id"]==dep]
        if after: rows=[x for x in rows if (x["deployment_id"],x["advisory_id"])>tuple(after.split("/"))]
        more=len(rows)>limit
        return response(200,{"exposures":rows[:limit],"has_more":more})

    # Validate the complete body before examining the retry key.
    if path=="/releases":
        fields(body,["package","version","day"])
        if not isinstance(body["package"],str) or not NAME_RE.fullmatch(body["package"]): fail(422,"validation_failed","invalid package name")
        v=version(body["version"])
    elif path=="/advisories":
        fields(body,["advisory_id","package","ranges","severity","likelihood","day"])
        if not isinstance(body["advisory_id"],str) or not ID_RE.fullmatch(body["advisory_id"]) or not isinstance(body["package"],str) or not NAME_RE.fullmatch(body["package"]): fail(422,"validation_failed","invalid advisory id or package")
        if not isinstance(body["ranges"],list) or not 1<=len(body["ranges"])<=10: fail(422,"validation_failed","ranges must have 1 to 10 entries")
        for r in body["ranges"]:
            fields(r,["introduced","fixed"])
            iv=None if r["introduced"] is None else version(r["introduced"])
            fv=None if r["fixed"] is None else version(r["fixed"])
            if iv is not None and fv is not None and iv>=fv: fail(422,"validation_failed","introduced must be older than fixed")
        if not valid_int(body["severity"],0,100) or not valid_int(body["likelihood"],0,1000): fail(422,"validation_failed","invalid severity or likelihood")
    elif path.endswith("/exploited"):
        fields(body,["day"])
    elif path.endswith("/scans"):
        fields(body,["day","packages"])
        if not isinstance(body["packages"],list): fail(422,"validation_failed","packages must be a list")
        seen=set()
        for x in body["packages"]:
            fields(x,["package","version"])
            if not isinstance(x["package"],str) or not NAME_RE.fullmatch(x["package"]): fail(422,"validation_failed","invalid package")
            version(x["version"])
            if x["package"] in seen: fail(422,"validation_failed","duplicate package")
            seen.add(x["package"])
    elif path.endswith("/changes"):
        fields(body,["day"], ["criticality","windows"])
        if not ("criticality" in body or "windows" in body): fail(422,"validation_failed","change needs criticality or windows")
        if "criticality" in body and not valid_int(body["criticality"],1,5): fail(422,"validation_failed","invalid criticality")
        if "windows" in body: parse_windows(body["windows"])
    elif path=="/plans":
        fields(body,["day","slots"])
        if not valid_int(body["slots"],0,1000): fail(422,"validation_failed","slots must be 0 to 1000")
    elif path=="/tokens":
        if not isinstance(body,dict) or set(body) not in ({"role","token","day"},{"feed","token","day"},{"scanner","token","day"},{"team_id","token","day"}): fail(422,"validation_failed","invalid token body")
        if not valid_string(body["token"]): fail(422,"validation_failed","token must be a non-empty string")
        if "team_id" in body and (not isinstance(body["team_id"],str) or not ID_RE.fullmatch(body["team_id"])): fail(422,"validation_failed","invalid team id")
        if "role" in body and body["role"] not in ("feed","scanner"): fail(422,"validation_failed","role must be feed or scanner")
        if "feed" in body and body["feed"] is not True: fail(422,"validation_failed","feed must be true")
        if "scanner" in body and body["scanner"] is not True: fail(422,"validation_failed","scanner must be true")
    else: fail(404,"not_found","unknown endpoint")

    day=body.get("day")
    if type(day) is not int or day < 0: fail(422,"validation_failed","day must be a non-negative integer")
    key=headers.get("Idempotency-Key")
    if not isinstance(key,str) or not 1<=len(key)<=200: fail(422,"validation_failed","Idempotency-Key must be 1 to 200 characters")
    caller_key=caller
    idem_key=caller_key+"\0"+key
    body_fingerprint=canonical(body)
    old=s["idempotency"].get(idem_key)
    if old:
        if old["path"]!=path or old["body"]!=body_fingerprint: fail(409,"idempotency_key_reuse","key was already used for a different request")
        return response(old["status"],old["response"])
    STORE.pending_idempotency={"key":idem_key,"path":path,"body":body_fingerprint}
    if day<s["highest_day"]: fail(409,"stale_time","day is lower than the highest accepted day")

    # Business state and mutation.
    if path=="/releases":
        if body["version"] in s["releases"].get(body["package"],[]): fail(409,"already_released","package version is already released")
        s["releases"].setdefault(body["package"],[]).append(body["version"])
        s["releases"][body["package"]].sort(key=version)
        s["release_events"].append({"package":body["package"],"version":body["version"],"day":day})
        result=response(201,{"release":{"package":body["package"],"version":body["version"],"day":day}})
    elif path=="/advisories":
        aid=body["advisory_id"]
        if aid in s["advisories"]: fail(409,"already_exists","advisory already exists")
        ranges=[dict(r) for r in body["ranges"]]
        a={"advisory_id":aid,"package":body["package"],"ranges":ranges,"severity":body["severity"],"likelihood":body["likelihood"],"published_day":day,"exploited_day":None}
        s["advisories"][aid]=a; STORE.sync_exposures(day)
        result=response(201,{"advisory":a})
    elif path.endswith("/exploited"):
        a=s["advisories"][aid]
        if a["exploited_day"] is not None: fail(409,"already_exploited","advisory already flagged exploited")
        a["exploited_day"]=day
        result=response(200,{"advisory":a})
    elif path.endswith("/scans"):
        d=s["deployments"][did]
        for x in body["packages"]:
            if x["version"] not in s["releases"].get(x["package"],[]): fail(409,"unknown_release","package version has not been released")
        d["packages"]={x["package"]:[int(y) for y in x["version"].split(".")] for x in body["packages"]}
        d["last_scan_day"]=day; STORE.sync_exposures(day)
        s["scans"].setdefault(did,[]).append({"day":day,"packages":{p:list(v) for p,v in d["packages"].items()}})
        result=response(200,{"deployment":{**STORE.windows(did,day),"packages":[{"package":p,"version":".".join(map(str,v))} for p,v in sorted(d["packages"].items())]}})
    elif path.endswith("/changes"):
        s["changes"].setdefault(did,[]).append({"day":day,**{k:body[k] for k in ("criticality","windows") if k in body}})
        s["changes"][did].sort(key=lambda x:x["day"])
        result=response(200,{"deployment":{**STORE.windows(did,day),"packages":[{"package":p,"version":".".join(map(str,v))} for p,v in sorted(STORE.runs(did).items())]}})
    elif path=="/plans":
        if str(day) in s["plans"]: fail(409,"already_planned","a plan already exists for this day")
        p=STORE.plan(day,body["slots"]); s["plans"][str(day)]=p; result=response(201,{"plan":p})
    elif path=="/tokens":
        new=body["token"]
        if new in s["used_tokens"]: fail(409,"token_taken","token has already been held")
        if "team_id" in body:
            tid=body["team_id"]
            if tid not in s["teams"]: fail(404,"not_found","team not found")
            s["teams"][tid]["token"]=new
            out={"team_id":tid,"day":day}
        else:
            role=body.get("role") or ("feed" if "feed" in body else "scanner")
            s[role+"_token"]=new; out={"role":role,"day":day}
        s["used_tokens"].append(new); result=response(200,{"token":out})
        s["token_events"].append({"token":new,"caller":("team:"+body["team_id"] if "team_id" in body else role),"day":day})

    s["highest_day"]=max(s["highest_day"],day)
    s["idempotency"][idem_key]={"path":path,"body":body_fingerprint,"status":result[0],"response":result[1]}
    STORE.persist()
    STORE.pending_idempotency=None
    return result


class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self, fmt, *args): pass
    def _write(self,status,obj):
        raw=b"" if obj is None else json.dumps(obj,separators=(",",":"),ensure_ascii=False).encode()
        self.send_response(status)
        if obj is not None:
            self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(raw)))
        self.end_headers()
        if raw: self.wfile.write(raw)
    def _handle(self):
        try:
            parsed=urlsplit(self.path)
            length=int(self.headers.get("Content-Length","0"))
            if length>8_000_000: fail(422,"validation_failed","body too large")
            raw=self.rfile.read(length) if length else b"{}"
            try: body=json.loads(raw.decode("utf-8"))
            except Exception: body={"__malformed_json__":True}
            with STORE.lock:
                try: status,obj=handle(self.command,parsed.path,parse_qs(parsed.query,keep_blank_values=True),self.headers,body)
                except ApiError as e:
                    status,obj=err(e)
                    pending=STORE.pending_idempotency
                    if pending is not None:
                        STORE.s["idempotency"][pending["key"]]={**pending,"status":status,"response":obj}
                        STORE.pending_idempotency=None
                        STORE.persist()
                self._write(status,obj)
        except Exception:
            self._write(500,{"error":{"code":"internal_error","message":"internal server error"}})
    do_GET=_handle
    do_POST=_handle


if __name__=="__main__":
    port=int(os.environ.get("PORT","8080"))
    server=ThreadingHTTPServer(("0.0.0.0",port),Handler)
    server.daemon_threads=True
    server.serve_forever()

#!/usr/bin/env python3
"""Exposure Stage 4 HTTP API (Python standard library only)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import deque
from functools import cmp_to_key, total_ordering
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


VERSION_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")
NUM = r"(?:0|[1-9][0-9]{0,8})"
WREN_RE = re.compile(r"^" + NUM + r"\." + NUM + r"\." + NUM + r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$")
HERON_RE = re.compile(r"^(?:" + NUM + r"!)?" + NUM + r"(?:\." + NUM + r"){0,4}(?:(?:a|b|rc)" + NUM + r"|\.post" + NUM + r"|\.dev" + NUM + r")?$")
CRANE_RE = re.compile(r"^(?:" + NUM + r":)?[0-9A-Za-z.+~]+(?:-[0-9A-Za-z.+~]+)?$")
ECOSYSTEMS = {"plain", "wren", "heron", "crane"}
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


def _number(text):
    if len(text) > 9 or (len(text) > 1 and text[0] == "0"):
        fail(422, "validation_failed", "invalid version number")
    return int(text)


def _crane_parts(text):
    """Return numeric epoch and upstream/revision strings after syntax checks."""
    if not isinstance(text, str) or len(text) > 64 or not CRANE_RE.fullmatch(text):
        fail(422, "validation_failed", "invalid crane version")
    epoch, rest = (text.split(":", 1) if ":" in text else ("0", text))
    upstream, revision = (rest.rsplit("-", 1) if "-" in rest else (rest, "0"))
    if not upstream or not upstream[0].isdigit() or any(len(run) > 9 for part in (upstream,revision) for run in re.findall(r"[0-9]+",part)):
        fail(422, "validation_failed", "invalid crane version")
    return int(epoch), upstream, revision


def _crane_text_cmp(a, b):
    def runs(text):
        out=[]; pos=0
        while pos < len(text):
            m=re.match(r"([^0-9]*)([0-9]*)", text[pos:])
            if not m or not (m.group(1) or m.group(2)): break
            out.append((m.group(1),m.group(2))); pos += len(m.group(0))
        return out
    aa,bb=runs(a),runs(b)
    n=max(len(aa),len(bb))
    for i in range(n):
        at,an=aa[i] if i<len(aa) else ("","")
        bt,bn=bb[i] if i<len(bb) else ("","")
        j=0
        while j<max(len(at),len(bt)):
            ca=at[j] if j<len(at) else None; cb=bt[j] if j<len(bt) else None
            def weight(ch):
                if ch is None:return 0
                if ch=="~":return -1
                if ch==".":return 1000000
                if ch=="+":return 1000001
                return 1+ord(ch)
            if weight(ca)!=weight(cb):return -1 if weight(ca)<weight(cb) else 1
            j+=1
        na,nb=int(an or "0"),int(bn or "0")
        if na!=nb:return -1 if na<nb else 1
    return 0


@total_ordering
class Version:
    def __init__(self, ecosystem, text):
        if not isinstance(text, str) or len(text)>64:
            fail(422,"validation_failed","version must be text no longer than 64 characters")
        self.ecosystem,self.text=ecosystem,text
        if ecosystem=="plain":
            if not VERSION_RE.fullmatch(text):fail(422,"validation_failed","invalid plain version")
            self.key=tuple(int(x) for x in text.split("."))
        elif ecosystem=="wren":
            m=WREN_RE.fullmatch(text)
            if not m:fail(422,"validation_failed","invalid wren version")
            core=tuple(int(x) for x in text.split("+",1)[0].split("-",1)[0].split("."))
            pre=m.group(1)
            if pre is None:self.key=(core,(2,))
            else:
                items=[]
                for part in pre.split("."):
                    if part.isdigit():items.append((1,_number(part)))
                    else:items.append((0,part))
                self.key=(core,(1,*items))
        elif ecosystem=="heron":
            if not HERON_RE.fullmatch(text):fail(422,"validation_failed","invalid heron version")
            epoch=0;rest=text
            if "!" in rest:ep,rest=rest.split("!",1);epoch=int(ep)
            m=re.fullmatch(r"([0-9]+(?:\.[0-9]+){0,4})(?:(a|b|rc|\.post|\.dev)([0-9]+))?",rest)
            if not m:fail(422,"validation_failed","invalid heron version")
            rel=[int(x) for x in m.group(1).split(".")]+[0]*5
            suffix=m.group(2);rank={".dev":0,"a":1,"b":2,"rc":3,None:4,".post":5}[suffix]
            self.key=(epoch,tuple(rel[:5]),rank,int(m.group(3) or "0"))
        elif ecosystem=="crane":
            self.key=_crane_parts(text)
        else:fail(422,"validation_failed","unknown ecosystem")

    def __eq__(self,other):
        return isinstance(other,Version) and self.ecosystem==other.ecosystem and compare_versions(self,other)==0
    def __lt__(self,other):
        if not isinstance(other,Version) or self.ecosystem!=other.ecosystem:raise TypeError("cannot compare versions across ecosystems")
        return compare_versions(self,other)<0
    def __repr__(self):return f"Version({self.ecosystem!r}, {self.text!r})"


def compare_versions(a,b):
    if a.ecosystem!="crane":return (a.key>b.key)-(a.key<b.key)
    ae,au,ar=a.key;be,bu,br=b.key
    if ae!=be:return (ae>be)-(ae<be)
    c=_crane_text_cmp(au,bu)
    return c or _crane_text_cmp(ar,br)


_VERSION_CACHE={}
def version(value, ecosystem="plain"):
    key=(ecosystem,value) if isinstance(value,str) else None
    if key is not None and key in _VERSION_CACHE:return _VERSION_CACHE[key]
    v=Version(ecosystem,value)
    if key is not None:
        if len(_VERSION_CACHE)>20000:_VERSION_CACHE.clear()
        _VERSION_CACHE[key]=v
    return v


def package_key(ecosystem, package):
    return ecosystem+":"+package


def split_package_key(key):
    ecosystem,package=key.split(":",1)
    return ecosystem,package


def parse_ecosystem(value):
    if not isinstance(value,str) or value not in ECOSYSTEMS:fail(422,"validation_failed","ecosystem must be plain, wren, heron, or crane")
    return value


def package_records(packages):
    rows=[]
    for key,ver in packages.items():
        eco,pkg=split_package_key(key)
        rows.append({"ecosystem":eco,"package":pkg,"version":ver})
    return sorted(rows,key=lambda x:(x["ecosystem"],x["package"]))


def requested_as_of(query,state):
    values=query.get("as_of")
    if values is None:return state["highest_day"]
    raw=values[0]
    try:
        if not re.fullmatch(r"[0-9]+",raw):raise ValueError()
        day=int(raw)
    except Exception:fail(422,"validation_failed","as_of must be a day between the available history floor and highest day")
    if day<state["as_of_floor"] or day>state["highest_day"]:fail(422,"validation_failed","as_of is outside the available history")
    return day


def requested_known(query,state,as_of):
    values=query.get("known")
    if values is None:return None
    raw=values[0]
    try:
        if not re.fullmatch(r"[0-9]+",raw):raise ValueError()
        day=int(raw)
    except Exception:fail(422,"validation_failed","known must be a day between as_of and the highest accepted day")
    if day<as_of or day<state["known_floor"] or day>state["highest_day"]:fail(422,"validation_failed","known must be a day between as_of and the highest accepted day")
    return day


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


_RANGE_CACHE={}
def range_contains(rng, ver):
    eco = ver.ecosystem
    key=(eco,rng["introduced"],rng["fixed"],ver.text)
    hit=_RANGE_CACHE.get(key)
    if hit is not None:return hit
    introduced = None if rng["introduced"] is None else version(rng["introduced"],eco)
    fixed = None if rng["fixed"] is None else version(rng["fixed"],eco)
    out=(introduced is None or ver >= introduced) and (fixed is None or ver < fixed)
    if len(_RANGE_CACHE)>50000:_RANGE_CACHE.clear()
    _RANGE_CACHE[key]=out
    return out


def new_state():
    return {"teams": {}, "deployments": {}, "tokens": {}, "used_tokens": [], "feed_token": None,
            "scanner_token": None, "ops_token": None, "releases": {}, "advisories": {},
            "scans": {}, "changes": {}, "exposures": {}, "exposure_history": [], "plans": {},
            "release_events": [], "token_events": [], "yanks": [], "freezes": [],
            "highest_day": 0, "as_of_floor": 0, "known_floor": 0, "scan_floor": 0, "idempotency": {}, "event_log": [], "acceptances": []}


def migrate_stage1_state(old):
    """Promote a valid Stage 1 state to Stage 2; old completed responses stay byte-for-byte data-equivalent."""
    s=json.loads(canonical(old))
    if ("yanks" in s and "freezes" in s and all("ecosystem" in a for a in s.get("advisories",{}).values())
            and all(":" in k for k in s.get("releases",{}))
            and all(":" in k for d in s.get("deployments",{}).values() for k in d.get("packages",{}))):
        return s
    s.setdefault("yanks",[]);s.setdefault("freezes",[])
    s["releases"]={package_key("plain",name):list(versions) for name,versions in s.get("releases",{}).items()}
    for advisory in s.get("advisories",{}).values():advisory["ecosystem"]="plain"
    for dep in s.get("deployments",{}).values():
        dep["packages"]={package_key("plain",name):(".".join(map(str,v)) if isinstance(v,list) else v) for name,v in dep.get("packages",{}).items()}
    for logs in s.get("scans",{}).values():
        for scan in logs:
            scan["packages"]={package_key("plain",name):(".".join(map(str,v)) if isinstance(v,list) else v) for name,v in scan.get("packages",{}).items()}
    for exposure in list(s.get("exposures",{}).values())+list(s.get("exposure_history",[])):
        exposure["ecosystem"]="plain"
        if isinstance(exposure.get("version"),list):exposure["version"]=".".join(map(str,exposure["version"]))
    for event in s.get("release_events",[]):event["ecosystem"]="plain"
    for plan in s.get("plans",{}).values():
        for upgrade in plan.get("upgrades",[]):upgrade["ecosystem"]="plain"
    return s


def migrate_stage2_state(old):
    """Add Stage 3 history/dependency fields to a Stage 2 export."""
    s=json.loads(canonical(old))
    s.setdefault("as_of_floor",s.get("highest_day",0))
    for record in s.get("idempotency",{}).values():
        record.setdefault("response_raw",legacy_response_raw(record,stage=2))
    for event in s.get("release_events",[]):event.setdefault("requires",[])
    for exposure in list(s.get("exposures",{}).values())+list(s.get("exposure_history",[])):
        exposure.setdefault("version_history",[{"day":exposure.get("opened_day",s.get("highest_day",0)),"version":exposure["version"]}])
    return s


def migrate_stage3_state(old):
    """Add Stage 4 event ordering to the latest Stage 3 state."""
    s=json.loads(canonical(old))
    s["event_log"]=[];s["acceptances"]=[];s["known_floor"]=s.get("highest_day",0);s["scan_floor"]=s.get("highest_day",0)
    baseline=[]
    for did,scans in s.get("scans",{}).items():
        for i,item in enumerate(scans):
            baseline.append((item["day"],i,{"_item":item,"path":f"/deployments/{did}/scans","day":item["day"],"body":{"day":item["day"],"packages":package_records(item["packages"])}}))
    for did,changes in s.get("changes",{}).items():
        for i,item in enumerate(changes):
            body={k:v for k,v in item.items() if k!="day"}
            baseline.append((item["day"],100000+i,{"_item":item,"path":f"/deployments/{did}/changes","day":item["day"],"body":{"day":item["day"],**body}}))
    for aid,adv in s.get("advisories",{}).items():
        adv.setdefault("amended_day",None);adv.setdefault("withdrawn_day",None)
        body={k:adv[k] for k in ("advisory_id","ecosystem","package","ranges","severity","likelihood","published_day") if k in adv}
        baseline.append((adv["published_day"],200000,{"path":"/advisories","day":adv["published_day"],"body":{**body,"day":adv["published_day"]}}))
        if adv.get("exploited_day") is not None:
            baseline.append((adv["exploited_day"],200001,{"path":f"/advisories/{aid}/exploited","day":adv["exploited_day"],"body":{"day":adv["exploited_day"]}}))
    baseline.sort(key=lambda x:(x[0],x[1]))
    for _,__,event in baseline:
        event["seq"]=len(s["event_log"])+1
        item=event.pop("_item",None)
        if item is not None:item["seq"]=event["seq"]
        s["event_log"].append(event)
    return s


def legacy_response_raw(record,stage):
    """Rebuild the original compact JSON encoding for pre-Stage-3 cache entries."""
    path=record.get("path",""); value=record.get("response")
    if not isinstance(value,dict):return json.dumps(value,separators=(",",":"),ensure_ascii=False)
    if "error" in value:
        error=value["error"]
        value={"error":{"code":error["code"],"message":error["message"]}}
    elif path=="/releases":
        fields=("ecosystem","package","version","day","requires") if stage>=3 else ("ecosystem","package","version","day") if stage>=2 else ("package","version","day")
        release=dict(value["release"])
        if "requires" in release:
            release["requires"]=[{"package":req["package"],"range":{k:req["range"][k] for k in ("introduced","fixed") if k in req["range"]}} for req in release["requires"]]
        value={"release":{k:release[k] for k in fields if k in release}}
    elif path=="/advisories" or path.endswith("/exploited"):
        fields=("advisory_id","ecosystem","package","ranges","severity","likelihood","published_day","exploited_day") if stage>=2 else ("advisory_id","package","ranges","severity","likelihood","published_day","exploited_day")
        adv=value["advisory"]
        if "ranges" in adv:adv["ranges"]=[{k:r[k] for k in ("introduced","fixed") if k in r} for r in adv["ranges"]]
        value={"advisory":{k:adv[k] for k in fields if k in adv}}
    elif re.fullmatch(r"/deployments/[^/]+/(?:scans|changes)",path):
        dep=value["deployment"]
        fields=("deployment_id","team_id","criticality","windows","packages","last_scan_day")
        packages=[]
        for item in dep["packages"]:
            pfields=("ecosystem","package","version") if stage>=2 else ("package","version")
            packages.append({k:item[k] for k in pfields if k in item})
        ordered={}
        for key in fields:
            if key in dep:ordered[key]=packages if key=="packages" else dep[key]
        value={"deployment":ordered}
    elif path=="/plans":
        plan=value["plan"]; upgrades=[]
        for item in plan["upgrades"]:
            ufields=("deployment_id","ecosystem","package","version") if stage>=2 else ("deployment_id","package","version")
            upgrades.append({k:item[k] for k in ufields if k in item})
        value={"plan":{"day":plan["day"],"slots":plan["slots"],"upgrades":upgrades}}
    elif path=="/tokens":
        token=value["token"]
        value={"token":{k:token[k] for k in (("team_id","day") if "team_id" in token else ("role","day")) if k in token}}
    elif path=="/yanks":
        value={"yank":{k:value["yank"][k] for k in ("ecosystem","package","version","day")}}
    elif path=="/freezes":
        value={"freeze":{k:value["freeze"][k] for k in ("deployment_id","from","until","day")}}
    return json.dumps(value,separators=(",",":"),ensure_ascii=False)


class Store:
    """One serialized state transition per request, atomically replaced on disk."""
    def __init__(self):
        self.lock = threading.RLock()
        self.pending_idempotency = None
        self.replay_raw = None
        self.event_recorded = False
        self.last_event_seq = None
        self._req_cache = {}
        self._avail_cache = {}
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        try:
            with open(DB_PATH, "r", encoding="utf-8") as f:
                self.s = json.load(f)
            self.validate_state(self.s)
        except FileNotFoundError:
            self.s = new_state()
            self.persist()

    def persist(self):
        raw = json.dumps(self.s,separators=(",",":"),ensure_ascii=False).encode()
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
        lists = ("used_tokens", "exposure_history", "release_events", "token_events", "yanks", "freezes", "event_log", "acceptances")
        if any(not isinstance(s[k], list) for k in lists) or type(s["highest_day"]) is not int or s["highest_day"] < 0 or type(s["as_of_floor"]) is not int or not 0 <= s["as_of_floor"] <= s["highest_day"] or type(s["known_floor"]) is not int or not 0<=s["known_floor"]<=s["highest_day"] or type(s["scan_floor"]) is not int or not 0<=s["scan_floor"]<=s["highest_day"]:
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
                try: eco,name=split_package_key(package); parse_ecosystem(eco)
                except Exception: raise ValueError("invalid running package")
                if not isinstance(name, str) or not NAME_RE.fullmatch(name) or not isinstance(ver,str):
                    raise ValueError("invalid running package")
                version(ver,eco)
        for package, versions in s["releases"].items():
            try: eco,name=split_package_key(package); parse_ecosystem(eco)
            except Exception: raise ValueError("invalid release package")
            if not isinstance(name, str) or not NAME_RE.fullmatch(name) or not isinstance(versions, list):
                raise ValueError("invalid releases")
            for ver in versions: version(ver,eco)
        for item in s["release_events"]:
            if not isinstance(item, dict) or set(item) != {"ecosystem", "package", "version", "day", "requires"}:
                raise ValueError("invalid release event")
            eco=parse_ecosystem(item["ecosystem"]);version(item["version"],eco)
            if item["version"] not in s["releases"].get(package_key(eco,item["package"]), []):raise ValueError("invalid release event")
            if type(item["day"]) is not int or item["day"] < 0 or item["day"] > s["highest_day"]:
                raise ValueError("invalid release event day")
            if not isinstance(item["requires"],list) or len(item["requires"])>10:raise ValueError("invalid release requirements")
            seen=set()
            for req in item["requires"]:
                if not isinstance(req,dict) or set(req)!={"package","range"} or not isinstance(req["package"],str) or not NAME_RE.fullmatch(req["package"]) or req["package"]==item["package"] or req["package"] in seen:raise ValueError("invalid release requirement")
                seen.add(req["package"]);fields(req["range"],["introduced","fixed"])
                iv=None if req["range"]["introduced"] is None else version(req["range"]["introduced"],eco)
                fv=None if req["range"]["fixed"] is None else version(req["range"]["fixed"],eco)
                if iv is not None and fv is not None and iv>=fv:raise ValueError("invalid requirement range")
        for item in s["token_events"]:
            if not isinstance(item, dict) or set(item) != {"token", "caller", "day"} or not valid_string(item["token"]) or item["token"] not in s["used_tokens"]:
                raise ValueError("invalid token event")
            if not isinstance(item["caller"], str) or type(item["day"]) is not int or item["day"] < 0 or item["day"] > s["highest_day"]:
                raise ValueError("invalid token event details")
        for aid, advisory in s["advisories"].items():
            required = {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day", "amended_day", "withdrawn_day"}
            if not isinstance(advisory, dict) or set(advisory) != required or advisory["advisory_id"] != aid or not isinstance(aid, str) or not ID_RE.fullmatch(aid):
                raise ValueError("invalid advisory")
            eco=parse_ecosystem(advisory["ecosystem"])
            if not isinstance(advisory["package"], str) or not NAME_RE.fullmatch(advisory["package"]) or not isinstance(advisory["ranges"], list) or not 1 <= len(advisory["ranges"]) <= 10:
                raise ValueError("invalid advisory values")
            if not valid_int(advisory["severity"], 0, 100) or not valid_int(advisory["likelihood"], 0, 1000):
                raise ValueError("invalid advisory risk")
            for r in advisory["ranges"]:
                fields(r, ["introduced", "fixed"])
                iv = None if r["introduced"] is None else version(r["introduced"],eco)
                fv = None if r["fixed"] is None else version(r["fixed"],eco)
                if iv is not None and fv is not None and iv >= fv: raise ValueError("invalid range")
            for field in ("published_day","amended_day","withdrawn_day","exploited_day"):
                val=advisory[field]
                if val is not None and not valid_int(val,0,s["highest_day"]):raise ValueError("invalid advisory day")
        for day, plan in s["plans"].items():
            if not isinstance(plan, dict) or str(plan.get("day")) != day or not valid_int(plan.get("slots"), 0, 1000) or not isinstance(plan.get("upgrades"), list):
                raise ValueError("invalid plan")
            for up in plan["upgrades"]:
                if not isinstance(up,dict) or set(up)!={"deployment_id","ecosystem","package","version"} or up["deployment_id"] not in s["deployments"] or not NAME_RE.fullmatch(up["package"]):raise ValueError("invalid upgrade")
                version(up["version"],parse_ecosystem(up["ecosystem"]))
        for yank in s["yanks"]:
            if not isinstance(yank,dict) or set(yank)!={"ecosystem","package","version","day"}:raise ValueError("invalid yank")
            eco=parse_ecosystem(yank["ecosystem"]);version(yank["version"],eco)
            if not NAME_RE.fullmatch(yank["package"]) or not valid_int(yank["day"],0,s["highest_day"]):raise ValueError("invalid yank values")
        for freeze in s["freezes"]:
            if not isinstance(freeze,dict) or set(freeze)!={"deployment_id","from","until","day"} or freeze["deployment_id"] not in s["deployments"]:raise ValueError("invalid freeze")
            if any(type(freeze[k]) is not int or freeze[k]<0 for k in ("from","until","day")) or freeze["from"]<freeze["day"] or freeze["until"]<freeze["from"] or freeze["day"]>s["highest_day"]:raise ValueError("invalid freeze values")
        for exposure in list(s["exposures"].values())+list(s["exposure_history"]):
            if not isinstance(exposure,dict) or not {"deployment_id","advisory_id","ecosystem","package","version","version_history","opened_day","fix_by"}<=set(exposure):raise ValueError("invalid exposure")
            if exposure["deployment_id"] not in s["deployments"] or exposure["advisory_id"] not in s["advisories"] or not NAME_RE.fullmatch(exposure["package"]):raise ValueError("invalid exposure references")
            eco=parse_ecosystem(exposure["ecosystem"]);version(exposure["version"],eco)
            if type(exposure["opened_day"]) is not int or exposure["opened_day"]<0 or type(exposure["fix_by"]) is not int or exposure["fix_by"]<exposure["opened_day"]:raise ValueError("invalid exposure days")
            if not isinstance(exposure["version_history"],list) or not exposure["version_history"]:raise ValueError("invalid exposure version history")
            for event in exposure["version_history"]:
                if not isinstance(event,dict) or set(event)!={"day","version"} or type(event["day"]) is not int or not exposure["opened_day"]<=event["day"]<=s["highest_day"]:raise ValueError("invalid exposure version event")
                version(event["version"],eco)
            closed=exposure.get("closed_day")
            if closed is not None and (type(closed) is not int or closed<exposure["opened_day"] or closed>s["highest_day"]):raise ValueError("invalid exposure close day")

        for did,logs in s["scans"].items():
            if did not in s["deployments"] or not isinstance(logs,list):raise ValueError("invalid scans")
            for item in logs:
                if not isinstance(item,dict) or not {"day","packages"}<=set(item)<={"day","packages","seq"} or type(item["day"]) is not int or not 0<=item["day"]<=s["highest_day"] or not isinstance(item["packages"],dict):raise ValueError("invalid scan")
                if "seq" in item and (type(item["seq"]) is not int or item["seq"]<1):raise ValueError("invalid scan seq")
                for package,ver in item["packages"].items():
                    eco,name=split_package_key(package);parse_ecosystem(eco)
                    if not NAME_RE.fullmatch(name):raise ValueError("invalid scan package")
                    version(ver,eco)
        for did,logs in s["changes"].items():
            if did not in s["deployments"] or not isinstance(logs,list):raise ValueError("invalid changes")
            for item in logs:
                if not isinstance(item,dict) or not {"day"}<=set(item)<={"day","criticality","windows","seq"} or type(item["day"]) is not int or not 0<=item["day"]<=s["highest_day"]:raise ValueError("invalid change")
                if "criticality" in item and not valid_int(item["criticality"],1,5):raise ValueError("invalid change criticality")
                if "windows" in item:parse_windows(item["windows"])
                if "seq" in item and (type(item["seq"]) is not int or item["seq"]<1):raise ValueError("invalid change seq")
        for item in s["acceptances"]:
            if not isinstance(item,dict) or not {"deployment_id","advisory_id","from","until"}<=set(item)<={"deployment_id","advisory_id","from","until","seq"}:raise ValueError("invalid acceptance")
            if item["deployment_id"] not in s["deployments"] or item["advisory_id"] not in s["advisories"]:raise ValueError("invalid acceptance refs")
            if any(type(item[k]) is not int or item[k]<0 for k in ("from","until")) or item["until"]<item["from"] or item["from"]>s["highest_day"]:raise ValueError("invalid acceptance days")
            if "seq" in item and (type(item["seq"]) is not int or item["seq"]<1):raise ValueError("invalid acceptance seq")
        for i,event in enumerate(s["event_log"]):
            if not isinstance(event,dict) or set(event)!={"seq","day","path","body"} or event["seq"]!=i+1 or type(event["day"]) is not int or not 0<=event["day"]<=s["highest_day"] or not isinstance(event["path"],str) or not isinstance(event["body"],dict):raise ValueError("invalid event log")

    def snapshot(self):
        return json.loads(canonical(self.s))

    def restore(self, s):
        self.validate_state(s)
        self._req_cache = {};self._avail_cache = {}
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

    def windows(self, did, day, known_seq=None):
        d = self.s["deployments"][did]
        changes=list(enumerate(self.s["changes"].get(did, [])))
        for i,change in changes:
            seq=change.get("seq",i+1)
            if change["day"] <= day and (known_seq is None or seq<known_seq):
                d = {**d, **{k: v for k, v in change.items() if k not in ("day","seq")}}
        return d

    def runs(self, did):
        return self.scan_at(did,self.s["highest_day"])[0]

    def scan_at(self,did,day,known_seq=None):
        all_scans=self.s["scans"].get(did,[])
        scans=[(i,x) for i,x in enumerate(all_scans) if x["day"]<=day and (known_seq is None or x.get("seq",i+1)<known_seq)]
        if not scans:return {},None
        _,latest=max(scans,key=lambda ix:(ix[1]["day"],ix[1].get("seq",ix[0]+1)))
        return latest["packages"],latest["day"]

    def deployment_at(self,did,day,known_seq=None):
        d=self.windows(did,day,known_seq)
        packages,last_scan=self.scan_at(did,day,known_seq)
        return {**d,"packages":package_records(packages),"last_scan_day":last_scan}

    def record_event(self,day,path,body):
        event={"seq":len(self.s["event_log"])+1,"day":day,"path":path,"body":json.loads(canonical(body))}
        self.s["event_log"].append(event)
        self.event_recorded=True;self.last_event_seq=event["seq"]
        return event["seq"]

    def known_cutoff(self,known):
        later=[event["seq"] for event in self.s["event_log"] if event["day"]>known]
        return min(later) if later else None

    def requires_for(self,ecosystem,package,ver):
        key=(ecosystem,package,ver)
        if key in self._req_cache:return self._req_cache[key]
        target=version(ver,ecosystem);found=[]
        for event in reversed(self.s["release_events"]):
            if event["ecosystem"]==ecosystem and event["package"]==package and compare_versions(version(event["version"],ecosystem),target)==0:
                found=event["requires"];break
        self._req_cache[key]=found
        return found

    def dependency_via(self,did,ecosystem,package,day,known_seq=None):
        running=self.scan_at(did,day,known_seq)[0]
        if not running:return []
        edges={key:[] for key in running}; incoming=set()
        for source,source_version in running.items():
            eco,source_name=split_package_key(source)
            for req in self.requires_for(eco,source_name,source_version):
                target=package_key(eco,req["package"])
                if target in running:
                    edges[source].append(target);incoming.add(target)
        roots=sorted((key for key in running if key not in incoming),key=lambda x:split_package_key(x))
        reached=[]
        for root in roots:
            todo=[root];visited=set()
            while todo:
                node=todo.pop()
                if node in visited:continue
                visited.add(node);todo.extend(edges.get(node,[]))
            if package_key(ecosystem,package) in visited:
                reached.append(split_package_key(root)[1])
        # The API names entries by package name; preserve ecosystem/package order and omit repeats.
        return list(dict.fromkeys(reached))

    def advisory_at(self,aid,day,known_seq=None):
        state=None; events=[]
        for event in self.s["event_log"]:
            if known_seq is not None and event["seq"]>=known_seq:continue
            path=event["path"];body=event["body"]
            if path=="/advisories" and body.get("advisory_id")==aid:
                moment=body["day"]
                if moment<=day:events.append((moment,event["seq"],"publish",body))
            elif path.startswith(f"/advisories/{aid}/"):
                if path.endswith("/exploited"):
                    moment=body.get("since",body["day"])
                    if moment<=day:events.append((moment,event["seq"],"exploited",body))
                elif path.endswith("/amendments"):
                    if body["day"]<=day:events.append((body["day"],event["seq"],"amendment",body))
                elif path.endswith("/withdrawal"):
                    if body["day"]<=day:events.append((body["day"],event["seq"],"withdrawal",body))
        for moment,seq,kind,body in sorted(events,key=lambda x:(x[0],x[1])):
            if kind=="publish":
                state={"advisory_id":aid,"ecosystem":body.get("ecosystem","plain"),"package":body["package"],"ranges":body["ranges"],"severity":body["severity"],"likelihood":body["likelihood"],"published_day":body["day"],"exploited_day":None,"amended_day":None,"withdrawn_day":None}
            elif state is not None and kind=="amendment":
                if "ranges" in body:state["ranges"]=body["ranges"]
                if "severity" in body:state["severity"]=body["severity"]
                state["amended_day"]=body["day"]
            elif state is not None and kind=="withdrawal":state["withdrawn_day"]=body["day"]
            elif state is not None and kind=="exploited":state["exploited_day"]=body.get("since",body["day"])
        return state

    @staticmethod
    def _exposure_from_events(did,aid,scan_events,adv_events,day):
        """scan_events/adv_events: (moment,seq,kind,body) lists; kind scan/publish/amendments/withdrawal/exploited."""
        events=[];i=j=0
        while i<len(scan_events) or j<len(adv_events):
            if j>=len(adv_events) or (i<len(scan_events) and (scan_events[i][0],scan_events[i][1])<=(adv_events[j][0],adv_events[j][1])):
                e=scan_events[i];i+=1
            else:
                e=adv_events[j];j+=1
            if e[0]>day:break
            events.append(e)
        running={};adv=None;opened=None;current_version=None
        for moment,seq,kind,body in events:
            if kind=="scan":
                running=body
            elif kind=="publish":
                adv={"advisory_id":aid,"ecosystem":body.get("ecosystem","plain"),"package":body["package"],"ranges":body["ranges"],"severity":body["severity"],"likelihood":body["likelihood"],"published_day":body["day"],"exploited_day":None,"amended_day":None,"withdrawn_day":None}
            elif adv is not None and kind=="amendments":
                if "ranges" in body:adv["ranges"]=body["ranges"]
                if "severity" in body:adv["severity"]=body["severity"]
                adv["amended_day"]=body["day"]
            elif adv is not None and kind=="withdrawal":adv["withdrawn_day"]=body["day"]
            elif adv is not None and kind=="exploited":adv["exploited_day"]=body.get("since",body["day"])
            current_version=None
            if adv is not None and adv["withdrawn_day"] is None:
                current_version=running.get(package_key(adv["ecosystem"],adv["package"]))
                if current_version is not None and not any(range_contains(r,version(current_version,adv["ecosystem"])) for r in adv["ranges"]):current_version=None
            if current_version is None:opened=None
            elif opened is None:opened=moment
        if adv is None or current_version is None or opened is None:return None
        return {"deployment_id":did,"advisory_id":aid,"ecosystem":adv["ecosystem"],"package":adv["package"],"version":current_version,"opened_day":opened},adv

    def _grouped_events(self,known_seq=None):
        scans={};advs={};ever={}
        for event in self.s["event_log"]:
            if known_seq is not None and event["seq"]>=known_seq:continue
            body=event["body"];path=event["path"];seq=event["seq"]
            if path.startswith("/deployments/") and path.endswith("/scans"):
                did=path.split("/")[2]
                packages={package_key(x.get("ecosystem","plain"),x["package"]):x["version"] for x in body["packages"]}
                scans.setdefault(did,[]).append((body["day"],seq,"scan",packages))
                ever.setdefault(did,set()).update(packages)
            elif path=="/advisories":
                advs.setdefault(body.get("advisory_id"),[]).append((body["day"],seq,"publish",body))
            elif path.startswith("/advisories/"):
                aid=path.split("/")[2];kind=path.rsplit("/",1)[-1]
                if kind in ("amendments","withdrawal","exploited"):
                    moment=body.get("since",body["day"]) if kind=="exploited" else body["day"]
                    advs.setdefault(aid,[]).append((moment,seq,kind,body))
        for lst in scans.values():lst.sort(key=lambda x:(x[0],x[1]))
        for lst in advs.values():lst.sort(key=lambda x:(x[0],x[1]))
        return scans,advs,ever

    def exposure_at(self,did,aid,day,known_seq=None):
        scans,advs,_=self._grouped_events(known_seq)
        return self._exposure_from_events(did,aid,scans.get(did,[]),advs.get(aid,[]),day)

    def exposed(self,did,aid,day=None):
        day=self.s["highest_day"] if day is None else day
        found=self.exposure_at(did,aid,day)
        return found[0]["version"] if found is not None else None

    def sync_exposures(self, day):
        """No-op: Stage 4 exposure rows are derived from the event log on read.

        The legacy exposures/exposure_history tables are kept only so state
        documents stay shape-compatible; maintaining them here was both
        O(deployments x advisories x events) per scan/amendment and wrong
        for late scans (a close dated before the legacy opened_day made the
        service's own export fail validation on re-import)."""
        return None

    def exposure_rows(self, day, known_seq=None):
        scans,advs,ever=self._grouped_events(known_seq)
        by_package={}
        for aid,a in self.s["advisories"].items():
            by_package.setdefault(package_key(a["ecosystem"],a["package"]),[]).append(aid)
        accepted_by={}
        for item in self.s["acceptances"]:
            if known_seq is None or item.get("seq",0)<known_seq:
                accepted_by.setdefault((item["deployment_id"],item["advisory_id"]),[]).append(item)
        via_cache={};rows=[]
        for did in self.s["deployments"]:
            dep_at=self.windows(did,day,known_seq)
            candidate_aids=set()
            for pkg in ever.get(did,()):candidate_aids.update(by_package.get(pkg,()))
            for aid in candidate_aids:
                found=self._exposure_from_events(did,aid,scans.get(did,[]),advs.get(aid,[]),day)
                if found is None:continue
                x,a=found;extra=7 if a["severity"]>=90 else 30 if a["severity"]>=70 else 90 if a["severity"]>=40 else 180
                x["fix_by"]=x["opened_day"]+extra
                vkey=(did,x["ecosystem"],x["package"])
                if vkey not in via_cache:via_cache[vkey]=self.dependency_via(did,x["ecosystem"],x["package"],day,known_seq)
                x["via"]=via_cache[vkey]
                x["exploited"]=a["exploited_day"] is not None and a["exploited_day"]<=day
                accepted=[item["until"] for item in accepted_by.get((did,aid),[]) if item["from"]<=day<=item["until"]]
                x["accepted_until"]=max(accepted) if accepted else None
                x["overdue"]=x["accepted_until"] is None and day>x["fix_by"]
                x["_severity"]=a["severity"];x["_exploited_day"]=a["exploited_day"];x["_criticality"]=dep_at["criticality"];x["_windows"]=dep_at["windows"]
                rows.append(x)
        return sorted(rows,key=lambda x:(x["deployment_id"],x["advisory_id"]))

    def exposure_weight(self, x, day, known_seq=None):
        if "_criticality" in x:
            if x.get("accepted_until") is not None:return 0
            return x["_criticality"] * x["_severity"] * (10 if x["_exploited_day"] is not None and x["_exploited_day"] <= day else 1) * (5 if day > x["fix_by"] else 1)
        d = self.windows(x["deployment_id"], day,known_seq)
        if x.get("accepted_until") is not None:return 0
        if "_severity" in x:
            severity,exploited_day=x["_severity"],x["_exploited_day"]
        else:
            a=self.advisory_at(x["advisory_id"],day,known_seq) or self.s["advisories"][x["advisory_id"]]
            severity,exploited_day=a["severity"],a["exploited_day"]
        return d["criticality"] * severity * (10 if exploited_day is not None and exploited_day <= day else 1) * (5 if day > x["fix_by"] else 1)

    def plan(self, day, slots):
        rows = self.exposure_rows(day)
        rows = [x for x in rows if x["accepted_until"] is None and day % 7 in x.get("_windows",self.windows(x["deployment_id"], day)["windows"]) and not self.is_frozen(x["deployment_id"],day)]
        rows.sort(key=lambda x: (-self.exposure_weight(x, day), x["deployment_id"], x["advisory_id"]))
        upgrades=[]
        while True:
            if self.slots_used(upgrades)>=slots:
                groups={(u["ecosystem"],u["package"]) for u in upgrades if u["ecosystem"]!="plain"}
                if not any(x["ecosystem"]!="plain" and (x["ecosystem"],x["package"]) in groups for x in rows):break
            added=False
            # First pass: add one oldest feasible upgrade, then restart the risk-ranked walk.
            for exposure in rows:
                candidate=self.single_exposure_upgrade(exposure,day,slots,upgrades)
                if candidate is not None:
                    upgrades.append(candidate);added=True;break
            if added:continue
            # No single upgrade works. Try the first exposure that can be fixed by a
            # dependency-compatible set, minimizing the number of added upgrades.
            for exposure in rows:
                bundle=self.exposure_bundle(exposure,day,slots,upgrades)
                if bundle:
                    upgrades.extend(bundle);added=True;break
            if not added:break
        return {"day": day, "slots": slots, "upgrades": upgrades}

    def available_releases(self,ecosystem,package,current):
        key=(ecosystem,package,current.text,len(self.s["release_events"]),len(self.s["yanks"]))
        if key in self._avail_cache:return self._avail_cache[key]
        vals=[v for v in self.s["releases"].get(package_key(ecosystem,package),[]) if version(v,ecosystem)>current and not self.is_yanked(ecosystem,package,v)]
        vals=sorted(vals,key=cmp_to_key(lambda a,b:compare_versions(version(a,ecosystem),version(b,ecosystem))))
        self._avail_cache[key]=vals
        return vals

    def slots_used(self,upgrades):
        plain=0;groups=[]
        for up in upgrades:
            eco,pkg,ver=up["ecosystem"],up["package"],up["version"]
            if eco=="plain":plain+=1
            elif not any(ge==eco and gp==pkg and compare_versions(version(gv,eco),version(ver,eco))==0 for ge,gp,gv in groups):groups.append((eco,pkg,ver))
        return plain+len(groups)

    def closes(self,exposure,upgrade_map):
        key=package_key(exposure["ecosystem"],exposure["package"])
        target=upgrade_map.get(key)
        if target is None:return False
        adv=self.s["advisories"][exposure["advisory_id"]]
        return not any(range_contains(r,version(target,exposure["ecosystem"])) for r in adv["ranges"])

    def dependency_valid(self,did,upgrades):
        running=self.runs(did);changed={package_key(x["ecosystem"],x["package"]):x["version"] for x in upgrades if x["deployment_id"]==did}
        if any(key not in running for key in changed):return False
        after={**running,**changed}
        for source,source_version in after.items():
            eco,pkg=split_package_key(source)
            for req in self.requires_for(eco,pkg,source_version):
                target=package_key(eco,req["package"])
                if source in changed or target in changed:
                    target_version=after.get(target)
                    if target_version is None or not range_contains(req["range"],version(target_version,eco)):return False
        return True

    def single_exposure_upgrade(self,exposure,day,slots,planned):
        did,eco,pkg=exposure["deployment_id"],exposure["ecosystem"],exposure["package"]
        key=package_key(eco,pkg)
        existing={package_key(u["ecosystem"],u["package"]):u["version"] for u in planned if u["deployment_id"]==did}
        if self.closes(exposure,existing) or key in existing:return None
        current=version(self.runs(did)[key],eco)
        adv=self.s["advisories"][exposure["advisory_id"]]
        for target in self.available_releases(eco,pkg,current):
            if any(range_contains(r,version(target,eco)) for r in adv["ranges"]):continue
            up={"deployment_id":did,"ecosystem":eco,"package":pkg,"version":target}
            combined=planned+[up]
            if self.slots_used(combined)<=slots and self.dependency_valid(did,combined):return up
        return None

    def dependency_component(self,did,target_key):
        running=self.runs(did);graph={key:set() for key in running}
        for source,current_text in running.items():
            eco,pkg=split_package_key(source)
            candidates=[current_text]+self.available_releases(eco,pkg,version(current_text,eco))
            for text in candidates:
                for req in self.requires_for(eco,pkg,text):
                    other=package_key(eco,req["package"])
                    if other in running:graph[source].add(other);graph[other].add(source)
        reached={target_key};todo=[target_key]
        while todo:
            node=todo.pop()
            for other in graph.get(node,()):
                if other not in reached:reached.add(other);todo.append(other)
        return sorted(reached,key=split_package_key)

    def exposure_bundle(self,exposure,day,slots,planned):
        did,eco,pkg=exposure["deployment_id"],exposure["ecosystem"],exposure["package"]
        target_key=package_key(eco,pkg)
        base={package_key(u["ecosystem"],u["package"]):u["version"] for u in planned if u["deployment_id"]==did}
        if self.closes(exposure,base) or target_key in base:return None
        adv=self.s["advisories"][exposure["advisory_id"]]
        current=version(self.runs(did)[target_key],eco)
        targets=[v for v in self.available_releases(eco,pkg,current) if not any(range_contains(r,version(v,eco)) for r in adv["ranges"])]
        if not targets:return None
        component=self.dependency_component(did,target_key)
        options=[]
        for key in component:
            if key==target_key or key in base:continue
            e,name=split_package_key(key);running=version(self.runs(did)[key],e)
            vals=self.available_releases(e,name,running)
            if vals:options.append((key,e,name,vals))
        queue=deque()
        for target in targets:
            first={"deployment_id":did,"ecosystem":eco,"package":pkg,"version":target}
            if self.slots_used(planned+[first])<=slots:queue.append(([first],0))
        while queue:
            selected,next_index=queue.popleft()
            combined=planned+selected
            if self.dependency_valid(did,combined):return selected
            for i in range(next_index,len(options)):
                key,e,name,vals=options[i]
                for release in vals:
                    up={"deployment_id":did,"ecosystem":e,"package":name,"version":release}
                    candidate=selected+[up]
                    if self.slots_used(planned+candidate)<=slots:queue.append((candidate,i+1))
        return None

    def is_yanked(self,ecosystem,package,ver):
        target=version(ver,ecosystem)
        return any(y["ecosystem"]==ecosystem and y["package"]==package and compare_versions(version(y["version"],ecosystem),target)==0 for y in self.s["yanks"])

    def is_frozen(self,did,day):
        return any(f["deployment_id"]==did and f["from"]<=day<=f["until"] for f in self.s["freezes"])


STORE = Store()


DASHBOARD_HTML = r'''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Exposure dashboard</title><style>
body{font:16px system-ui,sans-serif;margin:2rem auto;max-width:70rem;padding:0 1rem;color:#17212b}label{display:block;margin:.7rem 0}input,select,button{font:inherit;padding:.45rem .65rem}button{cursor:pointer}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(10rem,1fr));gap:.7rem}.metric,.row{border:1px solid #ccd5dc;border-radius:.45rem;padding:.7rem}.row{display:grid;grid-template-columns:1fr 1fr 1fr 1fr;gap:.6rem;margin:.4rem 0}#dashboard-error{color:#a20b20;margin:.8rem 0}
</style></head><body>
<h1>Exposure dashboard</h1><label>Operations token <input id="dashboard-token" data-testid="dashboard-token" type="password" autocomplete="off"></label>
<button id="dashboard-open" data-testid="dashboard-open" type="button">Open dashboard</button> <button id="dashboard-refresh" data-testid="dashboard-refresh" type="button">Refresh</button>
<p id="dashboard-error" data-testid="dashboard-error" hidden></p>
<main id="dashboard-results" hidden>
<section class="grid" aria-label="Fleet summary">
<div class="metric">Day <strong data-testid="summary-day"></strong></div>
<div class="metric">Open exposures <strong data-testid="summary-open-exposures"></strong></div>
<div class="metric">Overdue <strong data-testid="summary-overdue"></strong></div>
<div class="metric">Exploited open <strong data-testid="summary-exploited-open"></strong></div>
<div class="metric">Risk <strong data-testid="summary-risk"></strong></div></section>
<h2>Exposures</h2><label>Filter ecosystem <select id="exposures-ecosystem" data-testid="exposures-ecosystem">
<option value="">All ecosystems</option><option value="plain">plain</option><option value="wren">wren</option><option value="heron">heron</option><option value="crane">crane</option>
</select></label><div id="exposures" data-testid="exposures"></div></main>
<script>
(()=>{const token=document.getElementById('dashboard-token'),open=document.getElementById('dashboard-open'),refresh=document.getElementById('dashboard-refresh'),error=document.getElementById('dashboard-error'),results=document.getElementById('dashboard-results'),ecos=document.getElementById('exposures-ecosystem'),list=document.getElementById('exposures');
async function get(path){const r=await fetch(path,{headers:{Authorization:'Bearer '+token.value}});if(!r.ok)throw Error(r.status===401||r.status===403?'The operations token is invalid.':'Could not read the fleet.');return r.json()}
async function load(){error.hidden=true;results.hidden=true;try{const s=await get('/summary'),q=new URLSearchParams({limit:'50'});if(ecos.value)q.set('ecosystem',ecos.value);const e=await get('/exposures?'+q.toString());for(const k of ['day','open_exposures','overdue','exploited_open','risk'])document.querySelector('[data-testid="summary-'+k.replaceAll('_','-')+'"]').textContent=String(s[k]);list.replaceChildren();for(const x of e.exposures){const id=x.deployment_id+'/'+x.advisory_id,row=document.createElement('div');row.className='row';row.setAttribute('data-testid','exposure-'+id);const cells=[['package',x.ecosystem+' '+x.package],['version',x.version],['due',String(x.fix_by)],['state',x.exploited?'exploited':x.overdue?'overdue':'open']];for(const [suffix,value] of cells){const el=document.createElement('span');el.setAttribute('data-testid','exposure-'+id+'-'+suffix);el.textContent=value;row.appendChild(el)}list.appendChild(row)}results.hidden=false}catch(e){results.hidden=true;error.textContent=e.message;error.hidden=false}}
open.addEventListener('click',load);refresh.addEventListener('click',load);ecos.addEventListener('change',()=>{if(!results.hidden)load()});})();
</script></body></html>'''


def response(status, obj=None):
    return status, obj


def err(error):
    return error.status, {"error": {"code": error.code, "message": error.message}}


def handle(method, path, query, headers, body):
    """Called while STORE.lock is held; returns (status, JSON value or None)."""
    STORE.replay_raw=None
    STORE.event_recorded=False;STORE.last_event_seq=None
    s = STORE.s
    if path == "/health" and method == "GET": return response(200, {"status": "ok"})
    if path == "/dashboard" and method == "GET": return response(200, DASHBOARD_HTML)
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
        st=STORE.snapshot(); payload={"format":"exposure-stage-4-v1","state":st}
        return response(200,{**payload,"sha256":hashlib.sha256(canonical(payload).encode()).hexdigest()})
    if path == "/_test/import" and method == "POST":
        fields(body,["format","state","sha256"])
        payload={"format":body["format"],"state":body["state"]}
        if body["format"] not in ("exposure-stage-1-v1","exposure-stage-2-v1","exposure-stage-3-v1","exposure-stage-4-v1") or not isinstance(body["sha256"],str) or hashlib.sha256(canonical(payload).encode()).hexdigest()!=body["sha256"]: fail(422,"validation_failed","invalid export document")
        try:
            if body["format"]=="exposure-stage-1-v1":imported=migrate_stage3_state(migrate_stage2_state(migrate_stage1_state(body["state"])))
            elif body["format"]=="exposure-stage-2-v1":imported=migrate_stage3_state(migrate_stage2_state(body["state"]))
            elif body["format"]=="exposure-stage-3-v1":
                stage3=json.loads(canonical(body["state"]))
                for record in stage3.get("idempotency",{}).values():record.setdefault("response_raw",legacy_response_raw(record,stage=3))
                imported=migrate_stage3_state(stage3)
            else:imported=body["state"]
            STORE.validate_state(imported)
        except Exception: fail(422,"validation_failed","invalid export state")
        STORE.restore(imported)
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
    elif method=="POST" and re.fullmatch(r"/advisories/[^/]+/(?:amendments|withdrawal)",path): required="feed"
    elif method=="GET" and re.fullmatch(r"/advisories/[^/]+",path): required="ops"
    elif method=="POST" and re.fullmatch(r"/deployments/[^/]+/scans",path): required="scanner"
    elif method=="POST" and re.fullmatch(r"/deployments/[^/]+/changes",path): required="ops"
    elif method=="GET" and re.fullmatch(r"/deployments/[^/]+",path): required="deployment_read"
    elif method=="GET" and path=="/exposures": required="exposure_read"
    elif method=="GET" and path=="/summary": required="ops"
    elif method=="POST" and path=="/plans": required="ops"
    elif method=="POST" and path=="/tokens": required="ops"
    elif method=="POST" and path=="/yanks": required="feed"
    elif method=="POST" and path=="/freezes": required="freeze"
    elif method=="POST" and path=="/acceptances": required="acceptance"
    else: fail(404,"not_found","unknown endpoint")
    allowed=(caller==required or (required in ("deployment_read","exposure_read") and (caller=="ops" or caller.startswith("team:"))) or (required in ("freeze","acceptance") and (caller=="ops" or caller.startswith("team:"))))
    if not allowed: fail(403,"forbidden","caller is not allowed to make this call")

    # Path ids are resolved before body parsing.
    aid=None; did=None
    m=re.fullmatch(r"/advisories/([^/]+)(?:/(?:exploited|amendments|withdrawal))?",path)
    if m and (path.startswith("/advisories/") and path!="/advisories"):
        aid=m.group(1)
        if not ID_RE.fullmatch(aid) or (method=="GET" or any(path.endswith(suffix) for suffix in ("/exploited","/amendments","/withdrawal"))) and aid not in s["advisories"]: fail(404,"not_found","advisory not found")
    m=re.fullmatch(r"/deployments/([^/]+)(?:/(?:scans|changes))?",path)
    if m and path.startswith("/deployments/"):
        did=m.group(1)
        if not ID_RE.fullmatch(did) or did not in s["deployments"]: fail(404,"not_found","deployment not found")
        if caller.startswith("team:") and s["deployments"][did]["team_id"]!=caller[5:]: fail(404,"not_found","deployment not found")

    if method=="GET" and did is not None and path=="/deployments/"+did:
        if set(query)-{"as_of"}:fail(422,"validation_failed","unknown query parameter")
        as_of=requested_as_of(query,s)
        return response(200,{"deployment":STORE.deployment_at(did,as_of)})
    if method=="GET" and aid is not None:
        a=STORE.advisory_at(aid,s["highest_day"]) or s["advisories"][aid]
        return response(200,{"advisory":a})
    if method=="GET" and path=="/summary":
        if set(query)-{"as_of","known"}:fail(422,"validation_failed","unknown query parameter")
        day=requested_as_of(query,s)
        if "known" in query and "as_of" not in query:fail(422,"validation_failed","known requires as_of")
        known=requested_known(query,s,day) if "known" in query else None
        cutoff=STORE.known_cutoff(known) if known is not None else None
        xs=STORE.exposure_rows(day,cutoff)
        return response(200,{"day":day,"open_exposures":len(xs),"overdue":sum(x["overdue"] for x in xs),"exploited_open":sum(x["exploited"] for x in xs),"risk":sum(STORE.exposure_weight(x,day,cutoff) for x in xs)})
    if method=="GET" and path=="/exposures":
        if set(query)-{"deployment_id","limit","after","ecosystem","as_of","known"}: fail(422,"validation_failed","unknown query parameter")
        eco=query.get("ecosystem",[None])[0]
        if eco not in (None,""):parse_ecosystem(eco)
        dep=query.get("deployment_id",[None])[0]
        if dep is not None:
            if dep not in s["deployments"] or caller.startswith("team:") and s["deployments"][dep]["team_id"]!=caller[5:]: fail(404,"not_found","deployment not found")
        try: limit=int(query.get("limit",["100"])[0])
        except Exception: fail(422,"validation_failed","invalid limit")
        if not valid_int(limit,1,500): fail(422,"validation_failed","limit must be 1 to 500")
        after=query.get("after",[None])[0]
        if after is not None and (after.count("/")!=1 or not all(ID_RE.fullmatch(x) for x in after.split("/"))): fail(422,"validation_failed","after must contain two ids joined by /")
        as_of=requested_as_of(query,s)
        if "known" in query and "as_of" not in query:fail(422,"validation_failed","known requires as_of")
        known=requested_known(query,s,as_of) if "known" in query else None
        cutoff=STORE.known_cutoff(known) if known is not None else None
        rows=STORE.exposure_rows(as_of,cutoff)
        if caller.startswith("team:"): rows=[x for x in rows if s["deployments"][x["deployment_id"]]["team_id"]==caller[5:]]
        if dep is not None: rows=[x for x in rows if x["deployment_id"]==dep]
        if eco: rows=[x for x in rows if x["ecosystem"]==eco]
        if after: rows=[x for x in rows if (x["deployment_id"],x["advisory_id"])>tuple(after.split("/"))]
        more=len(rows)>limit
        return response(200,{"exposures":[{k:v for k,v in x.items() if not k.startswith("_")} for x in rows[:limit]],"has_more":more})

    # Validate the complete body before examining the retry key.
    if path=="/releases":
        fields(body,["package","version","day"],["ecosystem","requires"])
        if not isinstance(body["package"],str) or not NAME_RE.fullmatch(body["package"]): fail(422,"validation_failed","invalid package name")
        eco=parse_ecosystem(body.get("ecosystem","plain"));v=version(body["version"],eco)
        requires=body.get("requires",[])
        if not isinstance(requires,list) or len(requires)>10:fail(422,"validation_failed","requires must be a list of at most 10 entries")
        req_seen=set()
        for req in requires:
            fields(req,["package","range"])
            if not isinstance(req["package"],str) or not NAME_RE.fullmatch(req["package"]) or req["package"]==body["package"] or req["package"] in req_seen:fail(422,"validation_failed","invalid or duplicate required package")
            req_seen.add(req["package"]);fields(req["range"],["introduced","fixed"])
            iv=None if req["range"]["introduced"] is None else version(req["range"]["introduced"],eco)
            fv=None if req["range"]["fixed"] is None else version(req["range"]["fixed"],eco)
            if iv is not None and fv is not None and iv>=fv:fail(422,"validation_failed","introduced must be older than fixed")
    elif path=="/advisories":
        fields(body,["advisory_id","package","ranges","severity","likelihood","day"],["ecosystem"])
        if not isinstance(body["advisory_id"],str) or not ID_RE.fullmatch(body["advisory_id"]) or not isinstance(body["package"],str) or not NAME_RE.fullmatch(body["package"]): fail(422,"validation_failed","invalid advisory id or package")
        eco=parse_ecosystem(body.get("ecosystem","plain"))
        if not isinstance(body["ranges"],list) or not 1<=len(body["ranges"])<=10: fail(422,"validation_failed","ranges must have 1 to 10 entries")
        for r in body["ranges"]:
            fields(r,["introduced","fixed"])
            iv=None if r["introduced"] is None else version(r["introduced"],eco)
            fv=None if r["fixed"] is None else version(r["fixed"],eco)
            if iv is not None and fv is not None and iv>=fv: fail(422,"validation_failed","introduced must be older than fixed")
        if not valid_int(body["severity"],0,100) or not valid_int(body["likelihood"],0,1000): fail(422,"validation_failed","invalid severity or likelihood")
    elif path.endswith("/exploited"):
        fields(body,["day"],["since"])
        if "since" in body and (type(body["since"]) is not int or body["since"]<0):fail(422,"validation_failed","since must be from 0 through day")
    elif path.endswith("/amendments"):
        fields(body,["day"],["ranges","severity"])
        if not ("ranges" in body or "severity" in body):fail(422,"validation_failed","amendment needs ranges or severity")
        eco=s["advisories"][aid]["ecosystem"]
        if "ranges" in body:
            if not isinstance(body["ranges"],list) or not 1<=len(body["ranges"])<=10:fail(422,"validation_failed","ranges must have 1 to 10 entries")
            for r in body["ranges"]:
                fields(r,["introduced","fixed"])
                iv=None if r["introduced"] is None else version(r["introduced"],eco)
                fv=None if r["fixed"] is None else version(r["fixed"],eco)
                if iv is not None and fv is not None and iv>=fv:fail(422,"validation_failed","introduced must be older than fixed")
        if "severity" in body and not valid_int(body["severity"],0,100):fail(422,"validation_failed","invalid severity")
    elif path.endswith("/withdrawal"):
        fields(body,["day"])
    elif path.endswith("/scans"):
        fields(body,["day","packages"])
        if not isinstance(body["packages"],list): fail(422,"validation_failed","packages must be a list")
        seen=set()
        for x in body["packages"]:
            fields(x,["package","version"],["ecosystem"])
            if not isinstance(x["package"],str) or not NAME_RE.fullmatch(x["package"]): fail(422,"validation_failed","invalid package")
            eco=parse_ecosystem(x.get("ecosystem","plain"));version(x["version"],eco)
            pkey=package_key(eco,x["package"])
            if pkey in seen: fail(422,"validation_failed","duplicate package")
            seen.add(pkey)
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
    elif path=="/yanks":
        fields(body,["package","version","day"],["ecosystem"])
        if not isinstance(body["package"],str) or not NAME_RE.fullmatch(body["package"]):fail(422,"validation_failed","invalid package")
        eco=parse_ecosystem(body.get("ecosystem","plain"));version(body["version"],eco)
    elif path=="/freezes":
        fields(body,["deployment_id","from","until","day"])
        if not isinstance(body["deployment_id"],str) or not ID_RE.fullmatch(body["deployment_id"]):fail(422,"validation_failed","invalid deployment id")
        if any(type(body[k]) is not int or body[k]<0 for k in ("from","until","day")):fail(422,"validation_failed","freeze days must be non-negative integers")
        if body["from"]<body["day"] or body["until"]<body["from"]:fail(422,"validation_failed","invalid freeze interval")
    elif path=="/acceptances":
        fields(body,["deployment_id","advisory_id","until","day"])
        if not isinstance(body["deployment_id"],str) or not ID_RE.fullmatch(body["deployment_id"]) or not isinstance(body["advisory_id"],str) or not ID_RE.fullmatch(body["advisory_id"]):fail(422,"validation_failed","invalid deployment or advisory id")
        if type(body["until"]) is not int or body["until"]<0:fail(422,"validation_failed","until must be at least day")
    else: fail(404,"not_found","unknown endpoint")

    day=body.get("day")
    if type(day) is not int or day < 0: fail(422,"validation_failed","day must be a non-negative integer")
    if path.endswith("/exploited") and "since" in body and body["since"]>day:fail(422,"validation_failed","since must be from 0 through day")
    if path=="/acceptances" and body["until"]<day:fail(422,"validation_failed","until must be at least day")
    key=headers.get("Idempotency-Key")
    if not isinstance(key,str) or not 1<=len(key)<=200: fail(422,"validation_failed","Idempotency-Key must be 1 to 200 characters")
    caller_key=caller
    idem_key=caller_key+"\0"+key
    body_fingerprint=canonical(body)
    old=s["idempotency"].get(idem_key)
    if old:
        if old["path"]!=path or old["body"]!=body_fingerprint: fail(409,"idempotency_key_reuse","key was already used for a different request")
        if isinstance(old.get("response_raw"),str):STORE.replay_raw=old["response_raw"].encode("utf-8")
        return response(old["status"],old["response"])
    STORE.pending_idempotency={"key":idem_key,"path":path,"body":body_fingerprint}
    if path.endswith("/scans"):
        if day<max(s["highest_day"]-14,s["scan_floor"]):fail(409,"stale_time","scan is more than 14 days behind the highest accepted day")
    elif day<s["highest_day"]: fail(409,"stale_time","day is lower than the highest accepted day")

    # Business state and mutation.
    if path=="/releases":
        eco=body.get("ecosystem","plain");rkey=package_key(eco,body["package"])
        if any(version(body["version"],eco)==version(old,eco) for old in s["releases"].get(rkey,[])): fail(409,"already_released","package version is already released")
        s["releases"].setdefault(rkey,[]).append(body["version"])
        s["releases"][rkey].sort(key=cmp_to_key(lambda a,b:compare_versions(version(a,eco),version(b,eco))))
        reqs=[{"package":r["package"],"range":dict(r["range"])} for r in body.get("requires",[])]
        s["release_events"].append({"ecosystem":eco,"package":body["package"],"version":body["version"],"day":day,"requires":reqs})
        result=response(201,{"release":{"ecosystem":eco,"package":body["package"],"version":body["version"],"day":day,"requires":reqs}})
    elif path=="/advisories":
        aid=body["advisory_id"]
        if aid in s["advisories"]: fail(409,"already_exists","advisory already exists")
        eco=body.get("ecosystem","plain")
        ranges=[dict(r) for r in body["ranges"]]
        a={"advisory_id":aid,"ecosystem":eco,"package":body["package"],"ranges":ranges,"severity":body["severity"],"likelihood":body["likelihood"],"published_day":day,"exploited_day":None,"amended_day":None,"withdrawn_day":None}
        s["advisories"][aid]=a; STORE.sync_exposures(day)
        result=response(201,{"advisory":a})
    elif path.endswith("/exploited"):
        a=s["advisories"][aid]
        if a["withdrawn_day"] is not None:fail(409,"withdrawn","advisory was withdrawn")
        if a["exploited_day"] is not None: fail(409,"already_exploited","advisory already flagged exploited")
        since=body.get("since",day)
        if since<a["published_day"]:fail(409,"before_publication","exploit day is before advisory publication")
        a["exploited_day"]=since
        result=response(200,{"advisory":a})
    elif path.endswith("/amendments"):
        a=s["advisories"][aid]
        if a["withdrawn_day"] is not None:fail(409,"withdrawn","advisory was withdrawn")
        if "ranges" in body:a["ranges"]=[dict(r) for r in body["ranges"]]
        if "severity" in body:a["severity"]=body["severity"]
        a["amended_day"]=day;STORE.sync_exposures(day)
        result=response(200,{"advisory":a})
    elif path.endswith("/withdrawal"):
        a=s["advisories"][aid]
        if a["withdrawn_day"] is not None:fail(409,"withdrawn","advisory was withdrawn")
        a["withdrawn_day"]=day;STORE.sync_exposures(day)
        result=response(200,{"advisory":a})
    elif path.endswith("/scans"):
        d=s["deployments"][did]
        for x in body["packages"]:
            eco=x.get("ecosystem","plain");rkey=package_key(eco,x["package"])
            if not any(version(x["version"],eco)==version(rel,eco) for rel in s["releases"].get(rkey,[])): fail(409,"unknown_release","package version has not been released")
        packages={package_key(x.get("ecosystem","plain"),x["package"]):x["version"] for x in body["packages"]}
        seq=STORE.record_event(day,path,body)
        s["scans"].setdefault(did,[]).append({"day":day,"packages":packages,"seq":seq})
        d["packages"],d["last_scan_day"]=STORE.scan_at(did,max(day,s["highest_day"]))
        STORE.sync_exposures(day)
        result=response(200,{"deployment":STORE.deployment_at(did,max(day,s["highest_day"]))})
    elif path.endswith("/changes"):
        s["changes"].setdefault(did,[]).append({"day":day,**{k:body[k] for k in ("criticality","windows") if k in body}})
        s["changes"][did].sort(key=lambda x:x["day"])
        result=response(200,{"deployment":STORE.deployment_at(did,max(day,s["highest_day"]))})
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
    elif path=="/yanks":
        eco=body.get("ecosystem","plain");pkg=body["package"];rkey=package_key(eco,pkg)
        release=next((v for v in s["releases"].get(rkey,[]) if version(v,eco)==version(body["version"],eco)),None)
        if release is None:fail(409,"unknown_release","package version has not been released")
        if STORE.is_yanked(eco,pkg,release):fail(409,"already_yanked","release already yanked")
        y={"ecosystem":eco,"package":pkg,"version":release,"day":day};s["yanks"].append(y)
        result=response(200,{"yank":y})
    elif path=="/freezes":
        did=body["deployment_id"]
        if did not in s["deployments"]:fail(404,"not_found","deployment not found")
        if caller.startswith("team:") and s["deployments"][did]["team_id"]!=caller[5:]:fail(404,"not_found","deployment not found")
        freeze={"deployment_id":did,"from":body["from"],"until":body["until"],"day":day};s["freezes"].append(freeze)
        result=response(201,{"freeze":freeze})
    elif path=="/acceptances":
        did,aid=body["deployment_id"],body["advisory_id"]
        if did not in s["deployments"]:fail(404,"not_found","deployment not found")
        if caller.startswith("team:") and s["deployments"][did]["team_id"]!=caller[5:]:fail(404,"not_found","deployment not found")
        if aid not in s["advisories"] or STORE.exposure_at(did,aid,day) is None:fail(409,"not_exposed","deployment is not exposed to advisory")
        acceptance={"deployment_id":did,"advisory_id":aid,"from":day,"until":body["until"]}
        s["acceptances"].append(acceptance);result=response(201,{"acceptance":dict(acceptance)})

    s["highest_day"]=max(s["highest_day"],day)
    seq=STORE.last_event_seq if STORE.event_recorded else STORE.record_event(day,path,body)
    if path.endswith("/scans"):s["scans"][did][-1]["seq"]=seq
    if path.endswith("/changes"):s["changes"][did][-1]["seq"]=seq
    if path=="/acceptances":s["acceptances"][-1]["seq"]=seq
    s["idempotency"][idem_key]={"path":path,"body":body_fingerprint,"status":result[0],"response":result[1],"response_raw":json.dumps(result[1],separators=(",",":"),ensure_ascii=False)}
    STORE.persist()
    STORE.pending_idempotency=None
    return result


class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self, fmt, *args): pass
    def _write(self,status,obj,raw_override=None):
        is_html=isinstance(obj,str) and obj.startswith("<!doctype html>")
        raw=b"" if obj is None else (obj.encode() if is_html else raw_override if raw_override is not None else json.dumps(obj,separators=(",",":"),ensure_ascii=False).encode())
        self.send_response(status)
        if obj is not None:
            self.send_header("Content-Type","text/html; charset=utf-8" if is_html else "application/json; charset=utf-8")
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
                        STORE.s["idempotency"][pending["key"]]={**pending,"status":status,"response":obj,"response_raw":json.dumps(obj,separators=(",",":"),ensure_ascii=False)}
                        STORE.pending_idempotency=None
                        STORE.persist()
                self._write(status,obj,STORE.replay_raw)
        except Exception:
            self._write(500,{"error":{"code":"internal_error","message":"internal server error"}})
    do_GET=_handle
    do_POST=_handle


if __name__=="__main__":
    port=int(os.environ.get("PORT","8080"))
    server=ThreadingHTTPServer(("0.0.0.0",port),Handler)
    server.daemon_threads=True
    server.serve_forever()
